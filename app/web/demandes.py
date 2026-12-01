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
    kinds = [DEMANDE_KIND_PROSPECT, DEMANDE_KIND_FORMATION]
    if settings.live_signup_enabled:
        kinds.append(DEMANDE_KIND_LIVE)
    return kinds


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
    if kind == DEMANDE_KIND_LIVE and not settings.live_signup_enabled:
        reponse = render(request, "erreur.html", title="Indisponible", code=404,
                         message="Les demandes de comptes clients sont fermées.")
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
def verifier_email(request: Request, token: str = "", db: Session = Depends(get_db)):
    try:
        demande = parcours.verifier_email(db, token)
    except AccountFlowError as exc:
        reponse = render(request, "erreur.html", title="Lien invalide", code=400,
                         message=str(exc))
        reponse.status_code = 400
        return reponse
    objet, texte, html = mail_content.demande_confirmee(demande.first_name)
    queue_email(db, to_email=demande.email, subject=objet, body_text=texte,
                body_html=html, kind="demande_confirmee",
                dedupe_key=f"conf-demande-{demande.id}")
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
    log_action(db, action="ACCOUNT_ACTIVATED", entity="User", entity_id=user.id,
               user_id=user.id, ip_address=get_client_ip(request),
               payload={"via_demande": demande.id, "kind": demande.kind})
    db.commit()
    logger.info("comptes.activation user_id=%s demande=%s", user.id, demande.id)
    return _rediriger("/connexion", "Compte activé : connectez-vous.", "success")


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
        _anti_abus(db, request)
        adresse = email.strip().lower()
        user = db.execute(select(User).where(User.email == adresse)).scalar_one_or_none()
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
    user = db.get(User, ligne.user_id)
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


def _jeton_reset_valide(db: Session, token: str):
    from app.services.account_requests import token_hash

    if not token:
        return None
    ligne = db.execute(
        select(PasswordResetToken).where(
            PasswordResetToken.token_hash == token_hash(token)
        )
    ).scalar_one_or_none()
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


@router.get("/admin/demandes", response_class=HTMLResponse)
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
    dossiers = list(db.execute(select(Company).order_by(Company.name)).scalars())
    roles = list(db.execute(select(Role).order_by(Role.code)).scalars())
    return render(
        request, "admin_demandes.html", user=user, company=company,
        title="Demandes d'accès", active="utilisateurs", demandes=demandes,
        dossiers=dossiers, roles=roles, statut=statut, kind=kind,
        recherche=recherche,
    )


@router.post("/admin/demandes/{demande_id}/valider")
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


@router.post("/admin/demandes/{demande_id}/refuser")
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
