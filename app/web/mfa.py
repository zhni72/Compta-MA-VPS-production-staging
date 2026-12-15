"""MFA TOTP et sessions personnelles (LAC-IAM-01, interface web française).

Parcours :
  - `/mfa/enroler` : QR + secret + confirmation du premier code (privilégiés
    redirigés ici tant que non enrôlés ; autres rôles : enrôlement volontaire) ;
  - `/mfa/verifier` : second facteur après mot de passe (cookie d'attente 5 min) ;
  - `/mfa/desactiver` : retrait du facteur (ré-authentification exigée) ;
  - `/sessions` : consultation et révocation des sessions actives.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import log_action
from app.core.config import settings
from app.core.rate_limit import (
    TOTP_ACCOUNT_LIMIT,
    TOTP_WINDOW_SECONDS,
    check_and_record,
    get_client_ip,
    is_blocked,
    reset_key,
    totp_account_key,
)
from app.core.security import verify_password
from app.db.session import get_db
from app.models import Company, RecoveryCode, User, UserTotp
from app.services import totp as totp_service
from app.services.mfa_recovery import (
    MfaRecoveryError,
    authorization_expired,
    consume_authorization,
    enrollment_secret,
    pending_authorization,
)
from app.services.sessions import (
    create_session,
    create_session_after_mfa,
    list_active_sessions,
    revoke_all_user_sessions,
    revoke_session,
    validate_mfa_pending,
)
from app.services.sessions import SessionRefused
from app.web.deps import (
    MFA_PENDING_COOKIE,
    SESSION_COOKIE,
    clear_mfa_pending_cookie,
    get_enrollment_user,
    get_personal_company,
    safe_internal_destination,
    get_web_user,
    login_user,
    render,
)

router = APIRouter(tags=["mfa"])
logger = logging.getLogger("lacompta.auth")


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _rediriger(path: str, msg: str = "", level: str = "success") -> RedirectResponse:
    from app.web.notifications import notice_redirect
    return notice_redirect(path, msg, level)


def _destination_sure(next: str | None) -> str:
    return safe_internal_destination(next)


def _sans_cache(reponse: HTMLResponse) -> HTMLResponse:
    """Empeche toute mise en cache d'une reponse portant des secrets.

    Un code de secours ne doit jamais rester dans l'historique/cache du
    navigateur ni dans un intermediaire (LAC-IAM-HOTFIX-01).
    """
    reponse.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    reponse.headers["Pragma"] = "no-cache"
    return reponse


# ---------------------------------------------------------------------------
# Enrôlement TOTP
# ---------------------------------------------------------------------------
@router.get("/mfa/enroler", response_class=HTMLResponse)
def page_enrolement(
    request: Request,
    user: User = Depends(get_enrollment_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    company = None  # identity-only: do not resolve any dossier before MFA
    enrolement = db.get(UserTotp, user.id)
    if enrolement is not None and enrolement.enabled:
        return render(
            request, "mfa_statut.html", user=user, company=company,
            title="Double authentification", active="",
            confirme_le=enrolement.confirmed_at,
        )
    # LAC-IAM-02 §S04 : après une réinitialisation administrative, aucun QR code
    # n'est délivré avant la saisie du code d'autorisation (usage unique).
    autorisation = pending_authorization(db, user.id)
    if autorisation is not None:
        return _sans_cache(render(
            request, "mfa_autorisation.html", user=user, company=company,
            title="Ré-enrôlement autorisé", active="", personal_menu_available=False,
            expire_le=autorisation["expires_at"],
            minutes_restantes=max(1, autorisation["expires_in_seconds"] // 60),
        ))
    # Autorisation échue : fail-closed. Sans cette garde, attendre l'expiration
    # suffirait à retrouver un QR code avec le seul mot de passe — exactement le
    # défaut que le lot corrige. Seule une nouvelle réinitialisation admin rouvre
    # l'enrôlement.
    if authorization_expired(db, user.id):
        logger.warning(
            "mfa.enroler autorisation expirée user_id=%s (aucun QR délivré)", user.id
        )
        return _sans_cache(render(
            request, "mfa_autorisation.html", user=user, company=company,
            title="Autorisation expirée", active="", expiree=True, personal_menu_available=False,
            expire_le=None, minutes_restantes=0,
        ))
    # Secret d'enrôlement : réutilisé s'il existe (QR stable), sinon créé.
    secret = enrollment_secret(db, user.id)
    if secret is None:
        secret = totp_service.generate_secret()
        blob = totp_service.encrypt_secret(secret)
        if enrolement is None:
            enrolement = UserTotp(
                user_id=user.id,
                secret_encrypted=blob,
                enabled=False,
                enrolled_at=_utcnow(),
                last_counter=-1,
            )
            db.add(enrolement)
        else:
            # Autorisation expirée / secret illisible : état propre et nouveau QR.
            enrolement.secret_encrypted = blob
            enrolement.enabled = False
            enrolement.confirmed_at = None
            enrolement.last_counter = -1
        db.commit()
        db.refresh(enrolement)
    import base64 as _b64

    secret_b32 = _b64.b32encode(secret).decode("ascii")
    url = totp_service.otpauth_url(user.email, secret_b32)
    qr_b64 = base64.b64encode(totp_service.qr_png_bytes(url)).decode("ascii")
    return _sans_cache(render(
        request, "mfa_enroler.html", user=user, company=company,
        title="Activer la double authentification", active="", personal_menu_available=False,
        qr_data_uri=f"data:image/png;base64,{qr_b64}", secret_manuel=secret_b32,
    ))


@router.post("/mfa/enroler/autoriser")
def autoriser_reenrolement(
    request: Request,
    code: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_enrollment_user),
) -> RedirectResponse:
    """Consomme l'autorisation de ré-enrôlement (LAC-IAM-02 §S04).

    Le code est transmis **hors bande** par l'administrateur (jamais par
    e-mail), valable une seule fois et pendant `MFA_REENROLL_MINUTES`. Une
    fois accepté, un secret TOTP neuf est installé et le QR code devient
    consultable : la personne peut alors enrôler son authentificateur.
    """
    ip = get_client_ip(request)
    cle = totp_account_key(user.id)
    autorise, delai = check_and_record(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if not autorise:
        logger.warning("mfa.enroler.autoriser rate-limit user_id=%s ip=%s", user.id, ip)
        reponse = _rediriger(
            "/mfa/enroler", "Trop d'essais : réessayez plus tard.", "error"
        )
        reponse.headers["Retry-After"] = str(delai)
        return reponse
    try:
        consume_authorization(db, user, code)
    except MfaRecoveryError as exc:
        logger.warning(
            "mfa.enroler.autoriser refusé user_id=%s ip=%s", user.id, ip
        )
        return _rediriger("/mfa/enroler", str(exc), "error")
    reset_key(db, cle)
    log_action(
        db, action="MFA_REENROLL_AUTHORIZED", entity="User", entity_id=user.id,
        user_id=user.id, ip_address=ip,
    )
    db.commit()
    logger.info("mfa.enroler.autoriser succès user_id=%s ip=%s", user.id, ip)
    return _rediriger(
        "/mfa/enroler",
        "Autorisation acceptée : scannez le nouveau QR code, puis confirmez.",
    )


@router.post("/mfa/enroler/confirmer")
def confirmer_enrolement(
    request: Request,
    code: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_enrollment_user),
) -> RedirectResponse:
    """Confirme le premier code TOTP et fait tourner la session (S01 + S02).

    Deux corrections LAC-IAM-02 :

    - **S01** : la session de transition (`mfa_passed=False`) est révoquée et
      remplacée par une session `mfa_passed=True`. Auparavant elle survivait à
      l'enrôlement : `/` la refusait (`MfaRequired`, sous-classe de
      `SessionRefused`) pendant que `/connexion` la croyait valide → boucle 303.
    - **S02** : aucun code de secours permanent n'est généré ni accepté.
      Le ré-enrôlement après perte du facteur reste administré.
    """
    enrolement = db.get(UserTotp, user.id)
    if enrolement is None:
        return _rediriger("/mfa/enroler", "Recommencez l'enrôlement.", "error")
    if enrolement.enabled:
        return _rediriger("/mfa/enroler", "Second facteur déjà actif.", "info")
    if pending_authorization(db, user.id) is not None:
        return _rediriger(
            "/mfa/enroler",
            "Saisissez d'abord le code d'autorisation fourni par l'administrateur.",
            "error",
        )
    if authorization_expired(db, user.id):
        return _rediriger(
            "/mfa/enroler",
            "Autorisation de ré-enrôlement expirée : demandez une nouvelle "
            "réinitialisation à votre administrateur.",
            "error",
        )
    ip = get_client_ip(request)
    cle = totp_account_key(user.id)
    autorise, delai = check_and_record(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if not autorise:
        logger.warning("mfa.enroler rate-limit user_id=%s ip=%s", user.id, ip)
        reponse = _rediriger("/mfa/enroler", "Trop d'essais : réessayez plus tard.", "error")
        reponse.headers["Retry-After"] = str(delai)
        return reponse
    try:
        secret = totp_service.decrypt_secret(enrolement.secret_encrypted)
    except ValueError:
        logger.error("mfa.enroler secret illisible user_id=%s", user.id)
        return _rediriger("/mfa/enroler", "Secret illisible : contactez l'administrateur.", "error")
    consomme = totp_service.verify_code(secret, code, last_counter=enrolement.last_counter)
    if consomme is None:
        logger.warning("mfa.enroler code invalide user_id=%s ip=%s", user.id, ip)
        return _rediriger("/mfa/enroler", "Code invalide : vérifiez l'heure de votre téléphone.", "error")
    reset_key(db, cle)
    enrolement.enabled = True
    enrolement.confirmed_at = _utcnow()
    enrolement.last_counter = consomme
    # Aucun code de secours permanent : récupération administrée uniquement.
    # Les codes existants sont conservés : ils ne sont remplacés que par un
    # renouvellement explicite (mot de passe + TOTP) ou une révocation.
    log_action(db, action="MFA_ENROLLED", entity="User", entity_id=user.id,
               user_id=user.id, payload={"codes_secours_generes": 0}, ip_address=ip)
    db.commit()
    # S01 : rotation atomique de la session (transition -> session validée MFA).
    jeton, revoquees = create_session_after_mfa(
        db, user, ip=ip, user_agent=request.headers.get("user-agent", ""),
        reason="mfa_enrollment_completed",
    )
    logger.info(
        "mfa.enroler succès user_id=%s ip=%s sessions_rotation=%s",
        user.id, ip, revoquees,
    )
    reponse = _rediriger(
        "/",
        "Votre double authentification a été activée avec succès.",
    )
    clear_mfa_pending_cookie(reponse)
    login_user(reponse, jeton)
    return reponse


# ---------------------------------------------------------------------------
# Vérification du second facteur (connexion)
# ---------------------------------------------------------------------------
def _utilisateur_attente(request: Request, db: Session) -> User | None:
    jeton = request.cookies.get(MFA_PENDING_COOKIE)
    if not jeton:
        return None
    try:
        user_id = validate_mfa_pending(jeton)
    except SessionRefused:
        return None
    user = db.get(User, user_id)
    if user is None:
        return None
    from app.services.sessions import check_account_usable
    try:
        check_account_usable(user)
    except SessionRefused:
        return None
    return user


@router.get("/mfa/verifier", response_class=HTMLResponse)
def page_verifier(request: Request, next: str = "/", db: Session = Depends(get_db)):
    user = _utilisateur_attente(request, db)
    if user is None:
        return _rediriger("/connexion", "Session d'authentification expirée.", "error")
    return render(request, "mfa_verifier.html", title="Vérification MFA", next_url=next)


@router.post("/mfa/verifier")
def verifier(
    request: Request,
    code: str = Form(...),
    next: str = Form("/"),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    user = _utilisateur_attente(request, db)
    if user is None:
        return _rediriger("/connexion", "Session d'authentification expirée.", "error")
    ip = get_client_ip(request)
    cle = totp_account_key(user.id)
    bloque, delai = is_blocked(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if bloque:
        logger.warning("mfa.verifier rate-limit user_id=%s ip=%s", user.id, ip)
        reponse = render(request, "mfa_verifier.html", title="Vérification MFA",
                         msg="Trop d'essais : réessayez plus tard.", level="error",
                         next_url=next)
        reponse.status_code = 429
        reponse.headers["Retry-After"] = str(delai)
        return reponse
    enrolement = db.get(UserTotp, user.id)
    ok = False
    if enrolement is not None and enrolement.enabled:
        try:
            secret = totp_service.decrypt_secret(enrolement.secret_encrypted)
        except ValueError:
            secret = None
        if secret is not None:
            consomme = totp_service.verify_code(
                secret, code, last_counter=enrolement.last_counter
            )
            if consomme is not None:
                enrolement.last_counter = consomme
                ok = True
    if not ok:
        check_and_record(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
        logger.warning("mfa.verifier échec user_id=%s ip=%s", user.id, ip)
        return render(request, "mfa_verifier.html", title="Vérification MFA",
                      msg="Code invalide.", level="error", next_url=next)
    reset_key(db, cle)
    destination = _destination_sure(next)
    jeton = create_session(
        db, user, ip=ip, user_agent=request.headers.get("user-agent", ""),
        mfa_passed=True,
    )
    log_action(db, action="MFA_VERIFIED", entity="User", entity_id=user.id,
               user_id=user.id, ip_address=ip)
    db.commit()
    logger.info("mfa.verifier succès user_id=%s ip=%s", user.id, ip)
    reponse = _rediriger(destination, f"Bienvenue {user.full_name}.")
    clear_mfa_pending_cookie(reponse)
    login_user(reponse, jeton)
    return reponse






# ---------------------------------------------------------------------------
# Désactivation (ré-authentification exigée) et sessions personnelles
# ---------------------------------------------------------------------------
@router.post("/mfa/desactiver")
def desactiver(
    request: Request,
    password: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_web_user),
) -> RedirectResponse:
    from app.services.sessions import professional_mfa_required
    if settings.mfa_required_all or professional_mfa_required(user):
        from app.web.deps import NotAuthorized
        raise NotAuthorized()
    # Ré-authentification : le mot de passe courant est re-demandé (NIST).
    if not verify_password(password, user.password_hash):
        logger.warning("mfa.desactiver ré-auth refusée user_id=%s", user.id)
        return _rediriger("/mfa/enroler", "Mot de passe incorrect.", "error")
    enrolement = db.get(UserTotp, user.id)
    if enrolement is not None:
        db.delete(enrolement)
    db.query(RecoveryCode).filter(RecoveryCode.user_id == user.id).delete()
    courant = request.cookies.get(SESSION_COOKIE)
    jti_courant = None
    if courant:
        from app.core.security import decode_token_unverified

        payload = decode_token_unverified(courant) or {}
        jti_courant = payload.get("jti")
    revoquees = revoke_all_user_sessions(
        db, user.id, "mfa_disabled", except_jti=str(jti_courant) if jti_courant else None
    )
    log_action(db, action="MFA_DISABLED", entity="User", entity_id=user.id,
               user_id=user.id, payload={"sessions_revoquees": revoquees},
               ip_address=get_client_ip(request))
    db.commit()
    logger.info("mfa.desactiver succès user_id=%s", user.id)
    return _rediriger("/mfa/enroler", "Second facteur désactivé.", "info")


@router.get("/assistance", response_class=HTMLResponse)
def page_assistance(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Aide publique ou personnelle, sans renouveler ni modifier la session."""
    from app.services.mailer import valid_email
    from urllib.parse import quote

    from app.core.security import decode_token
    from app.services.sessions import validate_session
    from jwt import PyJWTError

    user = None
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        try:
            user, _ = validate_session(db, decode_token(token), touch_activity=False)
        except (PyJWTError, SessionRefused):
            pass
    email = (settings.support_email or "").strip()
    return _sans_cache(render(
        request, "assistance_authentifiee.html" if user else "assistance.html",
        user=user, title="Assistance", active="assistance",
        support_email=email if valid_email(email) else None,
        support_mailto="mailto:" + quote(email, safe="@.+-_") if valid_email(email) else None,
    ))


@router.get("/mon-compte", response_class=HTMLResponse)
def page_mon_compte(
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_personal_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Profil personnel : uniquement l'identité de la session authentifiée."""
    facteur = db.get(UserTotp, user.id)
    return _sans_cache(render(
        request, "mon_compte.html", user=user, company=company,
        title="Mon profil", active="", mfa_active=bool(facteur and facteur.enabled),
    ))


@router.get("/sessions", response_class=HTMLResponse)
def page_sessions(
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_personal_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    sessions = list_active_sessions(db, user.id)
    courant = None
    jeton = request.cookies.get(SESSION_COOKIE)
    if jeton:
        from app.core.security import decode_token_unverified

        courant = (decode_token_unverified(jeton) or {}).get("jti")
    return _sans_cache(render(
        request, "sessions.html", user=user, company=company,
        title="Mes sessions", active="", sessions=sessions, courant=courant,
    ))


@router.post("/sessions/{jti}/revoquer")
def revoquer_session(
    request: Request,
    jti: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_web_user),
) -> RedirectResponse:
    from app.models import UserSession

    ligne = db.get(UserSession, jti)
    if ligne is None or ligne.user_id != user.id:
        return _rediriger("/sessions", "Session introuvable.", "error")
    revoke_session(db, jti, "revoked_by_user")
    log_action(db, action="SESSION_REVOKED", entity="UserSession", entity_id=jti,
               user_id=user.id, ip_address=get_client_ip(request))
    db.commit()
    return _rediriger("/sessions", "Session révoquée.", "info")


@router.get("/mfa/qr.png")
def qr_enrolement(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_enrollment_user),
) -> Response:
    """QR d'enrôlement en PNG (alternative à l'image inline)."""
    enrolement = db.get(UserTotp, user.id)
    if enrolement is None or enrolement.enabled:
        return Response("Introuvable", status_code=404)
    if pending_authorization(db, user.id) is not None:
        # Aucun secret n'existe encore : le QR n'est délivré qu'après autorisation.
        return Response("Autorisation de ré-enrôlement requise", status_code=409)
    if authorization_expired(db, user.id):
        return Response("Autorisation de ré-enrôlement expirée", status_code=409)
    secret = enrollment_secret(db, user.id)
    if secret is None:
        return Response("Secret illisible", status_code=410)
    import base64 as _b64

    url = totp_service.otpauth_url(user.email, _b64.b32encode(secret).decode("ascii"))
    return Response(content=totp_service.qr_png_bytes(url), media_type="image/png",
                    headers={"Cache-Control": "no-store"})
