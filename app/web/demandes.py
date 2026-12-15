"""Demandes d'accès, invitations et récupération (LAC-IAM-01, interface web).

Parcours publics (sans session) : demande DEMO, vérification e-mail,
invitation/activation, mot de passe oublié, réinitialisation. Administration
ADMIN : liste/filtrage, validation/refus motivés. Journalisation (audit) et
notifications via l'outbox (aucun envoi réel en simulation).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.audit import log_action
from app.core.config import settings
from app.core.password_policy import validate_new_password
from app.core.rate_limit import (
    REQUEST_IP_LIMIT,
    REQUEST_WINDOW_SECONDS,
    check_and_record,
    get_client_ip,
    request_ip_key,
)
from app.core.security import hash_password
from app.db.session import get_db
from app.models import (
    DEMANDE_EN_ATTENTE,
    DEMANDE_KIND_FORMATION,
    DEMANDE_KIND_LIVE,
    DEMANDE_KIND_PROSPECT,
    DEMANDE_STATUT_LABELS,
    AccountRequest,
    Company,
    PasswordResetToken,
    Role,
    User,
)
from app.services import account_requests as parcours
from app.services import mail_content
from app.services.account_requests import AccountFlowError
from app.services.mailer import flush_outbox, queue_email, valid_email
from app.services.sessions import revoke_all_user_sessions
from app.web.deps import (
    NotAuthorized,
    csrf_public_valide,
    csrf_token_public,
    exiger_action,
    get_web_company,
    get_web_user,
    render,
    require_role,
)

router = APIRouter(tags=["demandes"])
logger = logging.getLogger("lacompta.accounts")

MOTIFS = ("decouverte", "formation", "evaluation", "partenariat", "autre")
MOTIF_LABELS = {
    "decouverte": "Découverte du produit",
    "formation": "Formation / prise en main",
    "evaluation": "Évaluation avant décision",
    "partenariat": "Partenariat (cabinet, intégrateur)",
    "autre": "Autre motif",
}
KIND_LABELS = {
    DEMANDE_KIND_PROSPECT: "DEMO prospect (lecture seule)",
    DEMANDE_KIND_FORMATION: "DEMO formation",
    DEMANDE_KIND_LIVE: "Compte client",
    "professional": "Invitation professionnelle privée",
}


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _rediriger(path: str, msg: str = "", level: str = "success") -> RedirectResponse:
    from urllib.parse import urlencode

    cible = path
    if msg:
        separateur = "&" if "?" in path else "?"
        cible = f"{path}{separateur}{urlencode({'msg': msg, 'level': level})}"
    return RedirectResponse(cible, status_code=303)


def _anti_abus(db: Session, request: Request) -> str | None:
    """Limite les dépôts publics par IP (sans CAPTCHA externe)."""
    ip = get_client_ip(request)
    autorise, delai = check_and_record(db, request_ip_key(ip), REQUEST_IP_LIMIT, REQUEST_WINDOW_SECONDS)
    if not autorise:
        logger.warning("comptes.anti-abus ip=%s", ip)
        return f"Trop de demandes : réessayez dans {delai // 60 + 1} minute(s)."
    return None


def _chasse_postale(db: Session) -> None:
    """Tentative d'envoi immédiate (meilleur effort ; cron en backstop)."""
    try:
        flush_outbox(db, limit=5)
    except Exception as exc:  # noqa: BLE001 - la file persiste, le cron reprend
        logger.warning("comptes.flush différé : %s", type(exc).__name__)


def _kinds_publics() -> list[str]:
    """Parcours d'inscription réellement ouverts (IAM-R07).

    - DEMO prospect : toujours ouvert (dossier DEMO dédié, lecture seule) ;
    - DEMO formation : UNIQUEMENT si `PUBLIC_FORMATION_ENABLED` est vrai — ce
      parcours partage un dossier fictif avec d'autres stagiaires et n'est donc
      pas exposé par défaut ;
    - client (LIVE) : gouverné par `LIVE_SIGNUP_ENABLED`.
    """
    kinds = [DEMANDE_KIND_PROSPECT]
    if settings.public_formation_enabled:
        kinds.append(DEMANDE_KIND_FORMATION)
    if settings.live_signup_enabled:
        kinds.append(DEMANDE_KIND_LIVE)
    return kinds


def _notifier_admin(db: Session, demande: AccountRequest, statut: str) -> None:
    """Notification administrative OPT-IN (IAM-R01).

    Émise seulement si `ADMIN_NOTIFICATION_EMAIL` est configuré : sans
    destinataire aucun message n'est mis en file (aucune adresse par défaut
    codée en dur, l'ouverture publique reste donc bloquée par le validateur de
    configuration). Contenu minimal : référence, parcours, statut et lien vers
    l'administration authentifiée — aucune donnée personnelle du demandeur.
    """
    destinataire = (settings.admin_notification_email or "").strip()
    if not settings.admin_notification_active or not destinataire:
        return
    if not valid_email(destinataire):
        # Une adresse mal formée ne doit jamais faire échouer une demande
        # publique : on n'émet rien (fail-safe) et on trace pour l'exploitant.
        logger.warning("comptes.notif-admin.adresse-invalide")
        return
    objet, texte, html = mail_content.notification_administrative(
        f"demande #{demande.id}",
        KIND_LABELS.get(demande.kind, demande.kind),
        "Compte activé" if statut == "compte_active" else DEMANDE_STATUT_LABELS.get(statut, statut),
    )
    queue_email(
        db,
        to_email=destinataire,
        subject=objet,
        body_text=texte,
        body_html=html,
        kind="admin_notification",
        dedupe_key=f"admin-notif-{demande.id}-{statut}",
    )


# ---------------------------------------------------------------------------
# Dépôt public d'une demande (DEMO ; LIVE si activé)
# ---------------------------------------------------------------------------
@router.get("/demande-acces", response_class=HTMLResponse)
def page_demande(request: Request, kind: str = DEMANDE_KIND_PROSPECT):
    if kind not in _kinds_publics():
        kind = DEMANDE_KIND_PROSPECT
    return render(request, "demande_acces.html", title="Demander un accès DEMO",
                  kind=kind, kinds=_kinds_publics(), motifs=MOTIF_LABELS)


@router.post("/demande-acces", response_class=HTMLResponse)
def deposer_demande(
    request: Request,
    kind: str = Form(DEMANDE_KIND_PROSPECT),
    first_name: str = Form(...),
    last_name: str = Form(...),
    company_name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(""),
    motif_cle: str = Form("decouverte"),
    motif_detail: str = Form(""),
    consentement: str | None = Form(None),
    site_web: str = Form(""),  # honeypot anti-robot (doit rester vide)
    db: Session = Depends(get_db),
):
    if site_web.strip():
        logger.warning("comptes.honeypot ip=%s", get_client_ip(request))
        return render(request, "demande_recue.html", title="Demande reçue")
    # IAM-R07 : tout parcours fermé (formation par défaut, client si désactivé)
    # ou inconnu est refusé AVANT toute écriture. Le formulaire est un simple
    # confort : l'autorisation est vérifiée ici, côté serveur.
    if kind not in _kinds_publics():
        reponse = render(request, "erreur.html", title="Indisponible", code=404,
                         message="Ce parcours d'inscription est fermé.")
        reponse.status_code = 404
        return reponse
    refus_abus = _anti_abus(db, request)
    if refus_abus:
        reponse = render(request, "demande_acces.html", title="Demander un accès DEMO",
                         msg=refus_abus, level="error", kind=kind,
                         kinds=_kinds_publics(), motifs=MOTIF_LABELS)
        reponse.status_code = 429
        return reponse
    erreurs: list[str] = []
    if len(first_name.strip()) < 2 or len(last_name.strip()) < 2:
        erreurs.append("Nom et prénom obligatoires.")
    if len(company_name.strip()) < 2:
        erreurs.append("Société obligatoire.")
    if not valid_email(email):
        erreurs.append("Adresse e-mail professionnelle invalide.")
    if phone.strip() and not all(c.isdigit() or c in "+ .-()/" for c in phone.strip()):
        erreurs.append("Téléphone invalide.")
    if motif_cle not in MOTIFS:
        erreurs.append("Motif inconnu.")
    if consentement != "on":
        erreurs.append("Le consentement au traitement est obligatoire.")
    if erreurs:
        return render(request, "demande_acces.html", title="Demander un accès DEMO",
                      msg=" ".join(erreurs), level="error", kind=kind,
                      kinds=_kinds_publics(), motifs=MOTIF_LABELS,
                      first_name=first_name, last_name=last_name,
                      company_name=company_name, email=email, phone=phone)
    motif = f"{MOTIF_LABELS[motif_cle]} — {motif_detail.strip()[:400]}".strip(" —")
    try:
        demande, jeton = parcours.deposer_demande(
            db, kind=kind, first_name=first_name, last_name=last_name,
            company_name=company_name, email=email, phone=phone or None, motif=motif,
        )
    except AccountFlowError as exc:
        return render(request, "demande_acces.html", title="Demander un accès DEMO",
                      msg=str(exc), level="error", kind=kind,
                      kinds=_kinds_publics(), motifs=MOTIF_LABELS)
    objet, texte, html = mail_content.verification_email(first_name.strip(), jeton)
    queue_email(db, to_email=email, subject=objet, body_text=texte, body_html=html,
                kind="verification", dedupe_key=f"verif-demande-{demande.id}")
    log_action(db, action="ACCOUNT_REQUESTED", entity="AccountRequest",
               entity_id=demande.id, ip_address=get_client_ip(request),
               payload={"kind": kind})
    db.commit()
    _chasse_postale(db)
    logger.info("comptes.demande id=%s kind=%s", demande.id, kind)
    return render(request, "demande_recue.html", title="Demande reçue")


@router.get("/verifier-email", response_class=HTMLResponse)
def page_verifier_email(request: Request, token: str = "", db: Session = Depends(get_db)):
    """Affiche la confirmation SANS aucun effet (IAM-R06).

    Ce GET est la cible du lien reçu par e-mail : les pré-lectures des
    messageries et des antivirus le visitent automatiquement. Il ne consomme
    donc ni le jeton, ni ne change le statut, ni n'envoie d'e-mail. La
    confirmation exige un POST porteur de la preuve CSRF liée au jeton.
    """
    demande = parcours.demande_par_jeton_verification(db, token)
    etat = parcours.etat_verification(demande)
    if etat in ("invalide", "indisponible"):
        reponse = render(request, "erreur.html", title="Lien invalide", code=400,
                         message="Lien de vérification invalide ou déjà utilisé.")
        reponse.status_code = 400
        return reponse
    if etat == "deja_verifiee":
        return render(request, "demande_recue.html", title="E-mail vérifié", verifiee=True)
    if etat == "expire":
        reponse = render(request, "erreur.html", title="Lien expiré", code=400,
                         message="Lien expiré : déposez une nouvelle demande.")
        reponse.status_code = 400
        return reponse
    return render(request, "verifier_email.html", title="Confirmer mon e-mail",
                  token=token, csrf_public=csrf_token_public(token),
                  prenom=(demande.first_name if demande else ""))


@router.post("/verifier-email", response_class=HTMLResponse)
def confirmer_email(
    request: Request,
    token: str = Form(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    """Consomme le jeton (usage unique) après preuve CSRF liée au lien."""
    if not csrf_public_valide(token, csrf_token):
        logger.warning("comptes.verification.csrf ip=%s", get_client_ip(request))
        reponse = render(request, "erreur.html", title="Lien invalide", code=400,
                         message="Formulaire expiré : rouvrez le lien reçu par e-mail.")
        reponse.status_code = 400
        return reponse
    try:
        demande, effectue = parcours.verifier_email_avec_effet(db, token)
    except AccountFlowError as exc:
        reponse = render(request, "erreur.html", title="Lien invalide", code=400,
                         message=str(exc))
        reponse.status_code = 400
        return reponse
    if not effectue and demande.status == "expiree":
        log_action(db, action="ACCOUNT_REQUEST_DUPLICATE", entity="AccountRequest",
                   entity_id=demande.id, ip_address=get_client_ip(request))
        db.commit()
        return render(request, "demande_recue.html", title="Demande déjà traitée", redondante=True)
    if not effectue:
        # Rejeu : aucun effet, donc aucun e-mail (ni demandeur, ni admin).
        return render(request, "demande_recue.html", title="E-mail vérifié", verifiee=True)
    objet, texte, html = mail_content.demande_confirmee(demande.first_name)
    queue_email(db, to_email=demande.email, subject=objet, body_text=texte,
                body_html=html, kind="demande_confirmee",
                dedupe_key=f"conf-demande-{demande.id}")
    _notifier_admin(db, demande, demande.status)  # IAM-R01 : opt-in, sans PII
    log_action(db, action="ACCOUNT_EMAIL_VERIFIED", entity="AccountRequest",
               entity_id=demande.id, ip_address=get_client_ip(request))
    db.commit()
    _chasse_postale(db)
    return render(request, "demande_recue.html", title="E-mail vérifié", verifiee=True)


# ---------------------------------------------------------------------------
# Invitation et activation
# ---------------------------------------------------------------------------
@router.get("/invitation", response_class=HTMLResponse)
def page_invitation(request: Request, token: str = "", db: Session = Depends(get_db)):
    from app.services.account_requests import token_hash

    demande = db.execute(
        select(AccountRequest).where(
            AccountRequest.invitation_token_hash == token_hash(token)
        )
    ).scalar_one_or_none()
    if demande is None:
        reponse = render(request, "erreur.html", title="Invitation invalide", code=400,
                         message="Invitation invalide ou déjà utilisée.")
        reponse.status_code = 400
        return reponse
    return render(request, "invitation.html", title="Activer mon compte",
                  token=token, prenom=demande.first_name)


@router.post("/invitation", response_class=HTMLResponse)
def accepter_invitation(
    request: Request,
    token: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    site_web: str = Form(""),
    db: Session = Depends(get_db),
):
    if site_web.strip():
        return render(request, "erreur.html", title="Invitation invalide", code=400,
                      message="Invitation invalide.")
    if password != password_confirm:
        return render(request, "invitation.html", title="Activer mon compte",
                      token=token, msg="Les mots de passe ne correspondent pas.",
                      level="error")
    rejets = validate_new_password(password)
    if rejets:
        return render(request, "invitation.html", title="Activer mon compte",
                      token=token, msg=" ".join(rejets), level="error")
    try:
        demande, user = parcours.accepter_invitation(
            db, token, password_hash=hash_password(password)
        )
    except AccountFlowError as exc:
        reponse = render(request, "erreur.html", title="Invitation invalide", code=400,
                         message=str(exc))
        reponse.status_code = 400
        return reponse
    # IAM-R05 : confirmation d'activation, dans la MÊME transaction que la
    # création du compte (aucune file d'attente si l'activation a échoué).
    from app.models.training import TrainingInvitation, TrainingSpace
    invitation = db.get(TrainingInvitation, demande.id)
    if invitation is not None:
        espace = db.get(TrainingSpace, invitation.space_id)
        role_label = "Formateur" if invitation.kind == 'trainer' else "Stagiaire"
        valid_until = espace.ends_at.strftime("%d/%m/%Y")
    elif demande.kind == "professional":
        from app.models.workspace import ProfessionalInvitation
        from app.models.user import ROLE_LABELS
        pro = db.get(ProfessionalInvitation, demande.id)
        role_label = "Responsable d’organisation" if pro.org_admin else ROLE_LABELS[pro.role_code]
        valid_until = "sans expiration automatique (droits révocables)"
    else:
        role_label = ", ".join(sorted(role.code for role in user.roles)) or "LECTEUR"
        valid_until = user.expires_at.strftime("%d/%m/%Y") if user.expires_at else "sans expiration"
    objet, texte, html = mail_content.activation_confirmee(
        (user.full_name or demande.first_name or "").split(" ")[0], role_label, valid_until,
    )
    queue_email(db, to_email=user.email, subject=objet, body_text=texte,
                body_html=html, kind="activation",
                dedupe_key=f"activation-user-{user.id}")
    _notifier_admin(db, demande, "compte_active")
    log_action(db, action="ACCOUNT_ACTIVATED", entity="User", entity_id=user.id,
               user_id=user.id, ip_address=get_client_ip(request),
               payload={"via_demande": demande.id, "kind": demande.kind})
    db.commit()
    _chasse_postale(db)
    logger.info("comptes.activation user_id=%s demande=%s", user.id, demande.id)
    return _rediriger("/connexion?activation=true", "Compte activé : connectez-vous.", "success")


# ---------------------------------------------------------------------------
# Mot de passe oublié et réinitialisation (30 min, usage unique)
# ---------------------------------------------------------------------------
@router.get("/mot-de-passe-oublie", response_class=HTMLResponse)
def page_oublie(request: Request):
    return render(request, "mot_de_passe_oublie.html", title="Mot de passe oublié")


@router.post("/mot-de-passe-oublie", response_class=HTMLResponse)
def demander_reinitialisation(
    request: Request,
    email: str = Form(...),
    site_web: str = Form(""),
    db: Session = Depends(get_db),
):
    # Réponse UNIFORME (non-énumération), honeypot silencieux.
    if not site_web.strip():
        # IAM-R02 : la limite anti-abus est désormais RESPECTÉE. En cas de
        # dépassement, aucun jeton n'est créé et aucun e-mail n'est mis en file
        # (l'ancien code calculait le refus puis l'ignorait : rebond d'e-mails
        # et consommation de ressources non bornés). La réponse reste
        # strictement identique : ni oracle d'énumération, ni indice de limite.
        if _anti_abus(db, request):
            logger.warning("comptes.reset.anti_abus ip=%s", get_client_ip(request))
            return render(request, "mot_de_passe_envoye.html", title="E-mail envoyé")
        adresse = email.strip().lower()
        user = db.execute(parcours._avec_verrou(select(User).where(User.email == adresse), db)).scalar_one_or_none()
        if user is not None and user.is_active:
            # Invalidation des jetons précédents, puis émission unique.
            db.query(PasswordResetToken).filter(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.used_at.is_(None),
            ).delete()
            jeton = parcours.new_token()
            db.add(PasswordResetToken(
                user_id=user.id,
                token_hash=parcours.token_hash(jeton),
                expires_at=_utcnow() + timedelta(minutes=settings.password_reset_minutes),
            ))
            objet, texte, html = mail_content.reinitialisation(
                user.full_name.split(" ")[0], jeton
            )
            queue_email(db, to_email=user.email, subject=objet, body_text=texte,
                        body_html=html, kind="reset",
                        dedupe_key=f"reset-{user.id}-{jeton[:12]}")
            log_action(db, action="PASSWORD_RESET_REQUESTED", entity="User",
                       entity_id=user.id, user_id=user.id,
                       ip_address=get_client_ip(request))
            db.commit()
            _chasse_postale(db)
    return render(request, "mot_de_passe_envoye.html", title="E-mail envoyé")


@router.get("/reinitialiser", response_class=HTMLResponse)
def page_reinitialiser(request: Request, token: str = "", db: Session = Depends(get_db)):
    ligne = _jeton_reset_valide(db, token)
    if ligne is None:
        reponse = render(request, "erreur.html", title="Lien invalide", code=400,
                         message="Lien invalide ou expiré.")
        reponse.status_code = 400
        return reponse
    return render(request, "reinitialiser.html", title="Nouveau mot de passe", token=token)


@router.post("/reinitialiser", response_class=HTMLResponse)
def reinitialiser(
    request: Request,
    token: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    site_web: str = Form(""),
    db: Session = Depends(get_db),
):
    if site_web.strip():
        reponse = render(request, "erreur.html", title="Lien invalide", code=400,
                         message="Lien invalide ou expiré.")
        reponse.status_code = 400
        return reponse
    ligne = _jeton_reset_valide(db, token)
    if ligne is None:
        reponse = render(request, "erreur.html", title="Lien invalide", code=400,
                         message="Lien invalide ou expiré.")
        reponse.status_code = 400
        return reponse
    if password != password_confirm:
        return render(request, "reinitialiser.html", title="Nouveau mot de passe",
                      token=token, msg="Les mots de passe ne correspondent pas.",
                      level="error")
    user = db.execute(parcours._avec_verrou(select(User).where(User.id == ligne.user_id), db)).scalar_one_or_none()
    ligne = _jeton_reset_valide(db, token, verrou=True)
    if ligne is None or user is None or not user.is_active:
        reponse = render(request, "erreur.html", title="Lien invalide", code=400,
                         message="Lien invalide ou expire.")
        reponse.status_code = 400
        return reponse
    rejets = validate_new_password(password, email=user.email if user else None)
    if rejets:
        return render(request, "reinitialiser.html", title="Nouveau mot de passe",
                      token=token, msg=" ".join(rejets), level="error")
    ligne.used_at = _utcnow()
    user.password_hash = hash_password(password)
    user.password_changed_at = _utcnow()
    revoquees = revoke_all_user_sessions(db, user.id, "password_reset")
    objet, texte, html = mail_content.changement_sensible(
        user.full_name.split(" ")[0],
        "Votre mot de passe vient d'être réinitialisé et vos sessions ont été fermées.",
    )
    queue_email(db, to_email=user.email, subject=objet, body_text=texte,
                body_html=html, kind="sensible")
    log_action(db, action="PASSWORD_RESET_COMPLETED", entity="User", entity_id=user.id,
               user_id=user.id, ip_address=get_client_ip(request),
               payload={"sessions_revoquees": revoquees})
    db.commit()
    _chasse_postale(db)
    logger.info("comptes.reset user_id=%s", user.id)
    return _rediriger("/connexion", "Mot de passe mis à jour : connectez-vous.", "success")


def _jeton_reset_valide(db: Session, token: str, *, verrou: bool = False):
    from app.services.account_requests import token_hash

    if not token:
        return None
    requete = select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash(token))
    if verrou:
        requete = parcours._avec_verrou(requete, db)
    ligne = db.execute(requete).scalar_one_or_none()
    if ligne is None or ligne.used_at is not None:
        return None
    if _utcnow() > ligne.expires_at.replace(tzinfo=None):
        return None
    return ligne


# ---------------------------------------------------------------------------
# Administration des demandes (ADMIN)
# ---------------------------------------------------------------------------
def _exiger_admin(user: User) -> None:
    require_role(user, "ADMIN")


@router.get("/admin/demandes", response_class=HTMLResponse, dependencies=[Depends(exiger_action("admin"))])
def page_demandes(
    request: Request,
    statut: str = Query(""),
    kind: str = Query(""),
    recherche: str = Query(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
):
    _exiger_admin(user)
    requete = select(AccountRequest).order_by(AccountRequest.id.desc())
    if statut:
        requete = requete.where(AccountRequest.status == statut)
    if kind:
        requete = requete.where(AccountRequest.kind == kind)
    if recherche.strip():
        motif = f"%{recherche.strip().lower()}%"
        requete = requete.where(
            func.lower(AccountRequest.email).like(motif)
            | func.lower(AccountRequest.company_name).like(motif)
            | func.lower(AccountRequest.last_name).like(motif)
        )
    demandes = list(db.execute(requete.limit(200)).scalars())
    from app.models.workspace import Organization
    from app.models.training import TrainingSpace
    dossiers = list(db.execute(select(Company).join(Organization).where(Organization.kind == "legacy", Organization.is_active.is_(True), Company.is_active.is_(True), ~Company.id.in_(select(TrainingSpace.company_id))).order_by(Company.name)).scalars())
    # IAM-R07 : si une liste blanche publique est configurée, l'écran ne propose
    # que les dossiers autorisés. Le contrôle d'autorité reste dans le service
    # (`valider_demande`), donc un formulaire forgé est refusé de la même façon.
    autorises = settings.public_company_allowlist
    if autorises is not None:
        dossiers = [c for c in dossiers if c.id in autorises]
    roles = list(db.execute(select(Role).order_by(Role.code)).scalars())
    return render(
        request, "admin_demandes.html", user=user, company=company,
        title="Demandes d'accès", active="utilisateurs", demandes=demandes,
        dossiers=dossiers, roles=roles, statut=statut, kind=kind,
        recherche=recherche, dossiers_autorises=autorises is not None,
        kind_labels=KIND_LABELS, statut_labels=DEMANDE_STATUT_LABELS,
    )


@router.post("/admin/demandes/{demande_id}/valider", dependencies=[Depends(exiger_action("admin"))])
def valider_demande_route(
    request: Request,
    demande_id: int,
    roles: list[str] = Form(default=[]),
    dossiers: list[str] = Form(default=[]),
    db: Session = Depends(get_db),
    user: User = Depends(get_web_user),
):
    _exiger_admin(user)
    demande = db.get(AccountRequest, demande_id)
    if demande is None:
        return _rediriger("/admin/demandes", "Demande introuvable.", "error")
    try:
        jeton = parcours.valider_demande(
            db, demande, roles=list(roles or []),
            company_ids=[int(c) for c in (dossiers or [])], admin_id=user.id,
        )
    except (AccountFlowError, ValueError) as exc:
        return _rediriger("/admin/demandes", f"Refus : {exc}", "error")
    objet, texte, html = mail_content.invitation(
        demande.first_name, jeton, ", ".join(sorted(set(roles or [])))
    )
    queue_email(db, to_email=demande.email, subject=objet, body_text=texte,
                body_html=html, kind="invitation",
                dedupe_key=f"invit-demande-{demande.id}")
    log_action(db, action="ACCOUNT_INVITED", entity="AccountRequest",
               entity_id=demande.id, user_id=user.id,
               ip_address=get_client_ip(request))
    db.commit()
    _chasse_postale(db)
    return _rediriger("/admin/demandes", f"Invitation envoyée à {demande.email}.", "success")


@router.post("/admin/demandes/{demande_id}/refuser", dependencies=[Depends(exiger_action("admin"))])
def refuser_demande_route(
    request: Request,
    demande_id: int,
    motif: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_web_user),
):
    _exiger_admin(user)
    demande = db.get(AccountRequest, demande_id)
    if demande is None:
        return _rediriger("/admin/demandes", "Demande introuvable.", "error")
    try:
        parcours.refuser_demande(db, demande, motif=motif, admin_id=user.id)
    except AccountFlowError as exc:
        return _rediriger("/admin/demandes", f"Refus : {exc}", "error")
    objet, texte, html = mail_content.demande_refusee(demande.first_name, demande.motif_refus or "")
    queue_email(db, to_email=demande.email, subject=objet, body_text=texte,
                body_html=html, kind="refus", dedupe_key=f"refus-demande-{demande.id}")
    log_action(db, action="ACCOUNT_REFUSED", entity="AccountRequest",
               entity_id=demande.id, user_id=user.id,
               ip_address=get_client_ip(request))
    db.commit()
    _chasse_postale(db)
    return _rediriger("/admin/demandes", "Demande refusée (motif notifié).", "info")
