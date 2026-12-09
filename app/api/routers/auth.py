"""Authentification et gestion des utilisateurs (RBAC)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_session_user, get_current_user, require_roles
from app.core.rate_limit import (
    LOGIN_ACCOUNT_LIMIT,
    LOGIN_IP_LIMIT,
    TOTP_ACCOUNT_LIMIT,
    TOTP_WINDOW_SECONDS,
    check_and_record,
    get_client_ip,
    is_blocked,
    login_account_key,
    login_ip_key,
    record_failure,
    reset_key,
    totp_account_key,
)
from app.core.config import settings
from app.core.security import hash_password, needs_rehash, verify_password
from app.db.session import get_db
from app.services.sessions import (
    AccountBlocked,
    check_account_usable,
    create_mfa_pending_token,
    create_session,
    mfa_enrolled,
)
from app.models import RecoveryCode, Role, User, UserTotp
from app.schemas import (
    MfaRecover,
    MfaResetRequest,
    MfaResetResult,
    MfaVerify,
    Token,
    UserCreate,
    UserRead,
)

router = APIRouter(prefix="/auth", tags=["authentification"])

logger = logging.getLogger("lacompta.auth")


def _trop_de_tentatives(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Trop de tentatives : réessayez plus tard.",
        headers={"Retry-After": str(retry_after)},
    )


@router.post("/token", response_model=Token, summary="Obtenir un jeton d'acces JWT")
def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
) -> Token:
    """Connexion (e-mail + mot de passe). Le champ `username` recoit l'e-mail."""
    email = (form.username or "").strip().lower()
    ip = get_client_ip(request)
    # 1) Limite par IP (toutes tentatives). 2) Blocage par compte (échecs).
    allowed_ip, retry_ip = check_and_record(db, login_ip_key(ip), LOGIN_IP_LIMIT)
    if not allowed_ip:
        logger.warning("auth.token rate-limit ip=%s email=%s", ip, email)
        raise _trop_de_tentatives(retry_ip)
    account_key = login_account_key(email)
    blocked, retry_acct = is_blocked(db, account_key, LOGIN_ACCOUNT_LIMIT)
    if blocked:
        logger.warning("auth.token compte verrouillé email=%s ip=%s", email, ip)
        raise _trop_de_tentatives(retry_acct)
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if (
        user is None
        or not user.is_active
        or not verify_password(form.password, user.password_hash)
    ):
        record_failure(db, account_key, LOGIN_ACCOUNT_LIMIT)
        logger.warning("auth.token échec email=%s ip=%s", email, ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identifiants invalides",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        check_account_usable(user)
    except AccountBlocked as exc:
        logger.warning("auth.token compte bloqué email=%s ip=%s", email, ip)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    reset_key(db, account_key)
    logger.info("auth.token succès email=%s ip=%s user_id=%s", email, ip, user.id)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(form.password)
        db.commit()
    # MFA : aucune session pleine avant validation du second facteur.
    if mfa_enrolled(db, user.id):
        return Token(mfa_required=True, mfa_token=create_mfa_pending_token(user))
    jeton = create_session(
        db, user, ip=ip, user_agent=request.headers.get("user-agent", "")
    )
    return Token(access_token=jeton)


@router.get("/me", response_model=UserRead, summary="Profil de l'utilisateur connecte")
def read_me(user: User = Depends(get_current_user)) -> User:
    return user


@router.get(
    "/users",
    response_model=list[UserRead],
    summary="Lister les utilisateurs (administrateur)",
)
def list_users(
    db: Session = Depends(get_db), _: User = Depends(require_roles("ADMIN"))
) -> list[User]:
    return list(db.execute(select(User).order_by(User.id)).scalars())


def _exiger_session_mfa_fraiche(session_ligne, user: User) -> None:
    """Ré-authentification API : session MFA-passée récente exigée.

    Appliquée aux attributions de privilèges plateforme et à la
    réinitialisation MFA. Inactive quand l'obligation MFA est coupée
    (tests non-MFA, environnements sans obligation).
    """
    from datetime import datetime, timezone

    if not (settings.mfa_required_all or settings.mfa_required_privileged):
        return
    if not getattr(session_ligne, "mfa_passed", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Session MFA requise : reconnectez-vous avec votre second facteur.",
        )
    cree_le = (session_ligne.created_at or datetime.now(timezone.utc)).replace(tzinfo=None)
    age = (datetime.now(timezone.utc).replace(tzinfo=None) - cree_le).total_seconds()
    if age > settings.privileged_idle_minutes * 60:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Session MFA trop ancienne : reconnectez-vous pour cette opération sensible.",
        )


@router.post(
    "/users",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    summary="Creer un utilisateur (administrateur)",
    dependencies=[Depends(require_roles("ADMIN"))],
)
def create_user(
    payload: UserCreate,
    db: Session = Depends(get_db),
    session_data: tuple = Depends(get_current_session_user),
) -> User:
    auteur, ligne_session = session_data
    if not (auteur.is_superadmin or "ADMIN" in auteur.role_codes):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acces refuse : role requis parmi ['ADMIN']",
        )
    # Politique NIST (LAC-IAM-01) : 15 minimum + liste courante + identifiant.
    # (La longueur minimale est aussi contrat du schéma ; ce contrôle ajoute
    # les rejets sémantiques avec un message 400 explicite.)
    from app.core.password_policy import validate_new_password

    rejets = validate_new_password(
        payload.password, email=payload.email, full_name=payload.full_name
    )
    if rejets:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=" ".join(rejets)
        )
    if payload.is_superadmin and not auteur.is_superadmin:
        raise HTTPException(status_code=403, detail="Attribution SUPERADMIN interdite.")
    # Attribution de privilèges plateforme : session MFA fraîche exigée.
    if "ADMIN" in (payload.roles or []) or payload.is_superadmin:
        _exiger_session_mfa_fraiche(ligne_session, auteur)
    exists = db.execute(
        select(User).where(User.email == payload.email)
    ).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email deja utilise")
    user = User(
        email=payload.email,
        full_name=payload.full_name or payload.email,
        password_hash=hash_password(payload.password),
        is_superadmin=payload.is_superadmin,
    )
    for code in payload.roles:
        role = db.execute(select(Role).where(Role.code == code)).scalar_one_or_none()
        if role is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=f"Role inconnu : {code}"
            )
        user.roles.append(role)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _utilisateur_attente_mfa(mfa_token: str, db: Session) -> User:
    """Résout un jeton d'attente MFA en utilisateur actif (sinon 401)."""
    from app.services.sessions import SessionRefused, validate_mfa_pending

    try:
        user_id = validate_mfa_pending(mfa_token)
    except SessionRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Session invalide."
        )
    return user


@router.post("/mfa/verify", response_model=Token, summary="Valider le second facteur (TOTP)")
def mfa_verify(
    payload: MfaVerify, request: Request, db: Session = Depends(get_db)
) -> Token:
    """Échange un jeton d'attente + code TOTP contre une session pleine."""
    from app.services import totp as totp_service

    user = _utilisateur_attente_mfa(payload.mfa_token, db)
    ip = get_client_ip(request)
    cle = totp_account_key(user.id)
    bloque, delai = is_blocked(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if bloque:
        logger.warning("auth.mfa rate-limit user_id=%s ip=%s", user.id, ip)
        raise _trop_de_tentatives(delai)
    enrolement = db.get(UserTotp, user.id)
    consomme = None
    if enrolement is not None and enrolement.enabled:
        try:
            secret = totp_service.decrypt_secret(enrolement.secret_encrypted)
        except ValueError:
            secret = None
        if secret is not None:
            consomme = totp_service.verify_code(
                secret, payload.code, last_counter=enrolement.last_counter
            )
    if consomme is None:
        check_and_record(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
        logger.warning("auth.mfa échec user_id=%s ip=%s", user.id, ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Code invalide."
        )
    reset_key(db, cle)
    enrolement.last_counter = consomme
    jeton = create_session(
        db, user, ip=ip, user_agent=request.headers.get("user-agent", ""),
        mfa_passed=True,
    )
    logger.info("auth.mfa succès user_id=%s ip=%s", user.id, ip)
    return Token(access_token=jeton)


@router.post(
    "/mfa/recover", response_model=Token,
    summary="Se connecter avec un code de secours (usage unique)",
)
def mfa_recover(
    payload: MfaRecover, request: Request, db: Session = Depends(get_db)
) -> Token:
    """Échange un jeton d'attente + code de secours contre une session pleine."""
    import hmac as _hmac
    from datetime import datetime, timezone

    from app.services import totp as totp_service

    user = _utilisateur_attente_mfa(payload.mfa_token, db)
    ip = get_client_ip(request)
    cle = totp_account_key(user.id)
    bloque, delai = is_blocked(db, cle, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if bloque:
        raise _trop_de_tentatives(delai)
    empreinte = totp_service.hash_recovery_code(payload.recovery_code)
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
        logger.warning("auth.mfa.recuperation échec user_id=%s ip=%s", user.id, ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Code de secours invalide."
        )
    reset_key(db, cle)
    ligne.used_at = datetime.now(timezone.utc).replace(tzinfo=None)
    jeton = create_session(
        db, user, ip=ip, user_agent=request.headers.get("user-agent", ""),
        mfa_passed=True,
    )
    logger.info("auth.mfa.recuperation succès user_id=%s ip=%s", user.id, ip)
    return Token(access_token=jeton)


@router.post(
    "/users/{user_id}/mfa/reset",
    response_model=MfaResetResult,
    summary="Réinitialiser la MFA d'un utilisateur (administrateur, audité)",
    dependencies=[Depends(require_roles("ADMIN"))],
)
def mfa_reset(
    user_id: int,
    request: Request,
    payload: MfaResetRequest | None = None,
    db: Session = Depends(get_db),
    session_data: tuple = Depends(get_current_session_user),
) -> MfaResetResult:
    """Invalide le secret TOTP et les codes de secours, révoque les sessions,
    puis émet une autorisation de ré-enrôlement à usage unique transmise hors
    bande par l'administrateur (LAC-IAM-02 §S03/S04).

    Sans ce code, la page d'enrôlement refuse d'afficher un QR code : un tiers
    qui ne connaîtrait que le mot de passe ne peut plus ré-enrôler le compte.

    Opération sensible : rôle ADMIN + session MFA fraîche + motif obligatoire +
    périmètre (jamais son propre compte, SUPERADMIN réservé au SUPERADMIN).
    L'utilisateur visé se ré-enrôle avec le code reçu hors bande.
    """
    from app.core.audit import log_action

    from app.services.mfa_recovery import (
        MfaRecoveryError,
        issue_authorization,
        valider_motif,
    )

    auteur, ligne_session = session_data
    if not (auteur.is_superadmin or "ADMIN" in auteur.role_codes):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acces refuse : role requis parmi ['ADMIN']",
        )
    _exiger_session_mfa_fraiche(ligne_session, auteur)
    cible = db.get(User, user_id)
    if cible is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Utilisateur introuvable"
        )
    if auteur.id == user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Réinitialisez votre propre second facteur depuis la page Sécurité.",
        )
    try:
        motif = valider_motif(payload.motif if payload is not None else "")
    except MfaRecoveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    if cible.is_superadmin and not auteur.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Seul un superadministrateur peut réinitialiser "
                "un superadministrateur."
            ),
        )
    autorisation = issue_authorization(
        db, cible, issued_by=f"user:{auteur.id}", source="api", motif=motif
    )
    log_action(
        db, action="MFA_RESET_BY_ADMIN", entity="User", entity_id=user_id,
        user_id=auteur.id,
        payload=dict(
            motif=motif,
            sessions_revoquees=autorisation.sessions_revoquees,
            codes_revoques=autorisation.codes_revoques,
            autorisation_expire_le=autorisation.expires_at.isoformat(
                timespec="seconds"
            ),
        ),
        ip_address=get_client_ip(request),
    )
    db.commit()
    logger.info(
        "auth.mfa.reset admin_id=%s cible_id=%s sessions=%s",
        auteur.id, user_id, autorisation.sessions_revoquees,
        autorisation.codes_revoques,
    )
    return MfaResetResult(
        user_id=user_id,
        authorization_code=autorisation.code,
        expires_at=autorisation.expires_at,
        motif=motif,
        sessions_revoquees=autorisation.sessions_revoquees,
        codes_revoques=autorisation.codes_revoques,
    )
