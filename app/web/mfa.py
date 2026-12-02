"""MFA TOTP et sessions personnelles (LAC-IAM-01, interface web française).

Parcours :
  - `/mfa/enroler` : QR + secret + confirmation du premier code (privilégiés
    redirigés ici tant que non enrôlés ; autres rôles : enrôlement volontaire) ;
  - `/mfa/verifier` : second facteur après mot de passe (cookie d'attente 5 min) ;
  - `/mfa/recuperation` : code de secours à usage unique (même attente) ;
  - `/mfa/desactiver` : retrait du facteur (ré-authentification exigée) ;
  - `/mfa/codes/renouveler` : renouvellement des codes de secours
    (ré-authentification + TOTP exigés, anciens codes invalidés) ;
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
from app.services.sessions import (
    create_session,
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
    get_web_company,
    get_web_user,
    login_user,
    render,
)

router = APIRouter(tags=["mfa"])
logger = logging.getLogger("lacompta.auth")


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _rediriger(path: str, msg: str = "", level: str = "success") -> RedirectResponse:
    from urllib.parse import urlencode

    cible = path
    if msg:
        separateur = "&" if "?" in path else "?"
        cible = f"{path}{separateur}{urlencode({'msg': msg, 'level': level})}"
    return RedirectResponse(cible, status_code=303)


def _destination_sure(next: str | None) -> str:
    if next and next.startswith("/") and not next.startswith("//"):
        return next
    return "/"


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
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    enrolement = db.get(UserTotp, user.id)
    if enrolement is not None and enrolement.enabled:
        codes_restants = db.execute(
            select(RecoveryCode).where(
                RecoveryCode.user_id == user.id, RecoveryCode.used_at.is_(None)
            )
        ).scalars().all()
        return render(
            request, "mfa_statut.html", user=user, company=company,
            title="Double authentification", active="",
            confirme_le=enrolement.confirmed_at, codes_restants=len(codes_restants),
        )
    # Secret d'enrôlement : réutilisé s'il existe (QR stable), sinon créé.
    if enrolement is None:
        secret = totp_service.generate_secret()
        enrolement = UserTotp(
            user_id=user.id,
            secret_encrypted=totp_service.encrypt_secret(secret),
            enabled=False,
            enrolled_at=_utcnow(),
            last_counter=-1,
        )
        db.add(enrolement)
        db.commit()
        db.refresh(enrolement)
    else:
        secret = totp_service.decrypt_secret(enrolement.secret_encrypted)
    import base64 as _b64

    secret_b32 = _b64.b32encode(secret).decode("ascii")
    url = totp_service.otpauth_url(user.email, secret_b32)
    qr_b64 = base64.b64encode(totp_service.qr_png_bytes(url)).decode("ascii")
    return render(
        request, "mfa_enroler.html", user=user, company=company,
        title="Activer la double authentification", active="",
        qr_data_uri=f"data:image/png;base64,{qr_b64}", secret_manuel=secret_b32,
    )


@router.post("/mfa/enroler/confirmer")
def confirmer_enrolement(
    request: Request,
    code: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_enrollment_user),
) -> HTMLResponse:
    enrolement = db.get(UserTotp, user.id)
    if enrolement is None:
        return _rediriger("/mfa/enroler", "Recommencez l'enrôlement.", "error")
    if enrolement.enabled:
        return _rediriger("/mfa/enroler", "Second facteur déjà actif.", "info")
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
    # Codes de secours : remplacés à chaque (ré)enrôlement, affichés une fois.
    db.query(RecoveryCode).filter(RecoveryCode.user_id == user.id).delete()
    codes_secours = totp_service.generate_recovery_codes()
    for c in codes_secours:
        db.add(RecoveryCode(user_id=user.id, code_hash=totp_service.hash_recovery_code(c)))
    log_action(db, action="MFA_ENROLLED", entity="User", entity_id=user.id,
               user_id=user.id, ip_address=ip)
    db.commit()
    logger.info("mfa.enroler succès user_id=%s ip=%s", user.id, ip)
    # `mfa_recovery_codes` (et non `codes`) : `base.html` posait un `{% set
    # codes %}` racine qui masquait ce contexte (LAC-IAM-HOTFIX-01).
    return _sans_cache(render(
        request, "mfa_codes.html", user=user, company=None,
        title="Codes de secours", mfa_recovery_codes=codes_secours,
    ))


# ---------------------------------------------------------------------------
# Renouvellement des codes de secours (ADMIN-1 et tout compte enrôlé)
# ---------------------------------------------------------------------------
@router.get("/mfa/codes", response_class=HTMLResponse)
def page_codes_secours(
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """État des codes de secours (jamais leur contenu) + renouvellement."""
    enrolement = db.get(UserTotp, user.id)
    if enrolement is None or not enrolement.enabled:
        return _rediriger("/mfa/enroler", "Activez d'abord la double authentification.",
                          "error")
    restants = db.execute(
        select(RecoveryCode).where(
            RecoveryCode.user_id == user.id, RecoveryCode.used_at.is_(None)
        )
    ).scalars().all()
    return _sans_cache(render(
        request, "mfa_statut.html", user=user, company=company,
        title="Double authentification", active="",
        confirme_le=enrolement.confirmed_at, codes_restants=len(restants),
    ))


@router.post("/mfa/codes/renouveler")
def renouveler_codes_secours(
    request: Request,
    password: str = Form(...),
    code: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_web_user),
) -> HTMLResponse:
    """Renouvelle les codes de secours d'un compte déjà enrôlé.

    Trois conditions cumulatives (aucun contournement par SQL) : session web
    valide avec second facteur passé, mot de passe courant re-fourni, et code
    TOTP valide non rejoué. Les anciens codes sont invalidés puis les nouveaux
    sont affichés une seule fois et jamais restitués ensuite.
    """
    enrolement = db.get(UserTotp, user.id)
    if enrolement is None or not enrolement.enabled:
        return _rediriger("/mfa/enroler", "Activez d'abord la double authentification.",
                          "error")
    ip = get_client_ip(request)
    cle = totp_account_key(user.id)
    autorise, delai = check_and_record(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if not autorise:
        logger.warning("mfa.codes.renouveler rate-limit user_id=%s ip=%s", user.id, ip)
        reponse = _rediriger("/mfa/codes", "Trop d'essais : réessayez plus tard.", "error")
        reponse.headers["Retry-After"] = str(delai)
        return reponse
    if not verify_password(password, user.password_hash):
        logger.warning("mfa.codes.renouveler ré-auth refusée user_id=%s ip=%s", user.id, ip)
        return _rediriger("/mfa/codes", "Mot de passe incorrect.", "error")
    try:
        secret = totp_service.decrypt_secret(enrolement.secret_encrypted)
    except ValueError:
        logger.error("mfa.codes.renouveler secret illisible user_id=%s", user.id)
        return _rediriger("/mfa/codes", "Secret illisible : contactez l'administrateur.",
                          "error")
    consomme = totp_service.verify_code(secret, code, last_counter=enrolement.last_counter)
    if consomme is None:
        logger.warning("mfa.codes.renouveler code invalide user_id=%s ip=%s", user.id, ip)
        return _rediriger("/mfa/codes", "Code de vérification invalide.", "error")
    reset_key(db, cle)
    enrolement.last_counter = consomme
    # Rotation atomique : anciennes empreintes supprimées, nouvelles créées dans
    # la même transaction (aucune fenêtre où un ancien code reste valide).
    invalides = db.query(RecoveryCode).filter(RecoveryCode.user_id == user.id).delete()
    nouveaux = totp_service.generate_recovery_codes()
    for c in nouveaux:
        db.add(RecoveryCode(user_id=user.id, code_hash=totp_service.hash_recovery_code(c)))
    # Journal d'audit : événement seul, jamais de code ni d'empreinte.
    log_action(db, action="MFA_RECOVERY_CODES_ROTATED", entity="User", entity_id=user.id,
               user_id=user.id, payload={"codes_invalides": invalides}, ip_address=ip)
    db.commit()
    logger.info("mfa.codes.renouveler succès user_id=%s ip=%s", user.id, ip)
    return _sans_cache(render(
        request, "mfa_codes.html", user=user, company=None,
        title="Codes de secours", mfa_recovery_codes=nouveaux,
    ))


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
    if user is None or not user.is_active:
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


@router.get("/mfa/recuperation", response_class=HTMLResponse)
def page_recuperation(request: Request, next: str = "/", db: Session = Depends(get_db)):
    user = _utilisateur_attente(request, db)
    if user is None:
        return _rediriger("/connexion", "Session d'authentification expirée.", "error")
    return render(request, "mfa_recuperation.html", title="Code de secours", next_url=next)


@router.post("/mfa/recuperation")
def recuperation(
    request: Request,
    code: str = Form(...),
    next: str = Form("/"),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    import hmac as _hmac

    user = _utilisateur_attente(request, db)
    if user is None:
        return _rediriger("/connexion", "Session d'authentification expirée.", "error")
    ip = get_client_ip(request)
    cle = totp_account_key(user.id)
    bloque, delai = is_blocked(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if bloque:
        reponse = render(request, "mfa_recuperation.html", title="Code de secours",
                         msg="Trop d'essais : réessayez plus tard.", level="error",
                         next_url=next)
        reponse.status_code = 429
        reponse.headers["Retry-After"] = str(delai)
        return reponse
    empreinte = totp_service.hash_recovery_code(code)
    ligne = None
    for candidat in db.execute(
        select(RecoveryCode).where(
            RecoveryCode.user_id == user.id, RecoveryCode.used_at.is_(None)
        )
    ).scalars():
        if _hmac.compare_digest(candidat.code_hash, empreinte):
            ligne = candidat
            break
    if ligne is None:
        check_and_record(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
        logger.warning("mfa.recuperation échec user_id=%s ip=%s", user.id, ip)
        return render(request, "mfa_recuperation.html", title="Code de secours",
                      msg="Code de secours invalide.", level="error", next_url=next)
    reset_key(db, cle)
    ligne.used_at = _utcnow()
    destination = _destination_sure(next)
    jeton = create_session(
        db, user, ip=ip, user_agent=request.headers.get("user-agent", ""),
        mfa_passed=True,
    )
    log_action(db, action="MFA_RECOVERY_USED", entity="User", entity_id=user.id,
               user_id=user.id, ip_address=ip)
    db.commit()
    logger.info("mfa.recuperation succès user_id=%s ip=%s", user.id, ip)
    reponse = _rediriger(destination, "Connecté avec un code de secours (usage unique).", "info")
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


@router.get("/sessions", response_class=HTMLResponse)
def page_sessions(
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    sessions = list_active_sessions(db, user.id)
    courant = None
    jeton = request.cookies.get(SESSION_COOKIE)
    if jeton:
        from app.core.security import decode_token_unverified

        courant = (decode_token_unverified(jeton) or {}).get("jti")
    return render(
        request, "sessions.html", user=user, company=company,
        title="Mes sessions", active="", sessions=sessions, courant=courant,
    )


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
    try:
        secret = totp_service.decrypt_secret(enrolement.secret_encrypted)
    except ValueError:
        return Response("Secret illisible", status_code=410)
    import base64 as _b64

    url = totp_service.otpauth_url(user.email, _b64.b32encode(secret).decode("ascii"))
    return Response(content=totp_service.qr_png_bytes(url), media_type="image/png",
                    headers={"Cache-Control": "no-store"})
