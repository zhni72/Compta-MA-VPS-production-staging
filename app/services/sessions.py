"""Sessions authentifiées adossées en base (LAC-IAM-01, R-04/R-05).

Architecture : JWT réutilisé comme vecteur, chaque `jti` étant adossé à une
ligne `user_sessions` (expiration absolue + inactivité, révocation, Cohérence
multi-workers, survie au redémarrage). Aucun retour silencieux vers un
mécanisme non sécurisé : sans ligne valide, refus.

  - Création : mot de passe vérifié (+ MFA si enrôlée, sinon jeton d'attente).
  - Validation : révocation, expiration absolue, inactivité (privilégiés),
    statut du compte (suspendu/expiré/révoqué), expiration du compte,
    e-mail vérifié (comptes issus d'une demande), MFA exigée si enrôlée.
  - Transition MFA : un privilégié SANS enrôlement n'est pas verrouillé — il
    est dirigé vers l'enrôlement (`MustEnrollMfa`) ; un privilégié ENRÔLÉ sans
    `mfa_passed` est refusé (aucune session pleine avant validation MFA).
  - Jeton d'attente MFA : JWT 5 min, `scope="mfa"`, sans ligne de session,
    utilisable uniquement sur les points de vérification MFA.

Rôles privilégiés : `is_superadmin`, `ADMIN`, `EXPERT_COMPTABLE` (privilèges
sensibles : utilisateurs, validation, clôture, verrouillage).
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.core.config import settings
from app.core.security import create_access_token, decode_token
from app.models import COMPTE_ACTIF, User, UserSession, UserTotp

PRIVILEGED_ROLES = frozenset({"ADMIN", "EXPERT_COMPTABLE"})
MFA_PENDING_MINUTES = 5
MFA_SCOPE = "mfa"
LAST_SEEN_WRITE_SECONDS = 60  # limite les écritures d'inactivité


class SessionRefused(Exception):
    """Session refusée (message sûr, affichable)."""


class SessionRevoked(SessionRefused):
    pass


class SessionExpired(SessionRefused):
    pass


class SessionIdleTimeout(SessionRefused):
    pass


class AccountBlocked(SessionRefused):
    pass


class MfaRequired(SessionRefused):
    """MFA enrôlée mais non validée pour cette session."""


class MustEnrollMfa(SessionRefused):
    """Privilégié sans enrôlement TOTP : diriger vers l'enrôlement."""


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_privileged(user: User) -> bool:
    """Vrai pour SUPERADMIN et rôles à privilèges sensibles."""
    from app.core.workspace_policy import any_effective_roles, is_platform_admin
    from app.services.workspace_admin import managed_organizations
    db = object_session(user)
    # Si un utilisateur détaché est rencontré, appliquer la politique MFA stricte.
    from app.models.training import TrainingSpace, TrainingMember
    from app.core.workspace_policy import effective_roles
    trainer = False
    if db is not None:
        trainer = any(effective_roles(db, user.id, cid) for cid in db.scalars(
            select(TrainingSpace.company_id).join(TrainingMember, TrainingMember.space_id == TrainingSpace.id).where(
                TrainingMember.user_id == user.id, TrainingMember.kind == 'trainer', TrainingMember.revoked.is_(False))))
    return bool(db is None or user.is_superadmin or is_platform_admin(db, user.id) or trainer
                or managed_organizations(db, user.id)
                or any_effective_roles(db, user.id).intersection(PRIVILEGED_ROLES))


def professional_mfa_required(user: User) -> bool:
    """A professional identity keeps MFA even after contextual access is revoked."""
    from app.models.workspace import Organization, OrganizationMembership
    db = object_session(user)
    return bool(db is not None and db.scalar(select(OrganizationMembership.user_id).join(
        Organization, Organization.id == OrganizationMembership.organization_id).where(
        OrganizationMembership.user_id == user.id, Organization.kind.in_(['enterprise','cabinet'])).limit(1)) is not None)


def mfa_required_for(user: User) -> bool:
    """Politique MFA distincte de la notion de privilège et de l'inactivité."""
    return settings.mfa_required_all or professional_mfa_required(user) or (settings.mfa_required_privileged and is_privileged(user))


def mfa_enrolled(db: Session, user_id: int) -> bool:
    """Enrôlement TOTP confirmé présent."""
    row = db.get(UserTotp, user_id)
    return bool(row is not None and row.enabled)


def absolute_minutes_default() -> int:
    """Expiration absolue par environnement (choix opérationnels centralisés)."""
    if settings.is_demo:
        return settings.demo_session_minutes
    return settings.access_token_expire_minutes


def idle_minutes_for(user: User) -> int | None:
    """Inactivité maximale (`None` = pas de limite distincte de l'absolue)."""
    if is_privileged(user):
        return settings.privileged_idle_minutes
    return None


def create_session(
    db: Session,
    user: User,
    *,
    ip: str = "",
    user_agent: str = "",
    mfa_passed: bool = False,
    absolute_minutes: int | None = None,
) -> str:
    """Crée une session adossée et retourne le JWT correspondant."""
    jti = secrets.token_urlsafe(24)
    minutes = absolute_minutes or absolute_minutes_default()
    now = _now()
    db.add(
        UserSession(
            jti=jti,
            user_id=user.id,
            created_at=now,
            last_seen_at=now,
            absolute_expires_at=now + timedelta(minutes=minutes),
            ip=(ip or "")[:64],
            user_agent=(user_agent or "")[:200],
            mfa_passed=mfa_passed,
        )
    )
    db.commit()
    return create_access_token(
        user.id, extra={"email": user.email}, expires_minutes=minutes, jti=jti
    )


def create_session_after_mfa(
    db: Session,
    user: User,
    *,
    ip: str = "",
    user_agent: str = "",
    reason: str = "mfa_transition",
) -> tuple[str, int]:
    """Rotation de session à l'issue de la validation / de l'enrôlement MFA.

    LAC-IAM-02 §S01 : la session de transition (`mfa_passed=False`) ne doit
    jamais survivre au second facteur. Toutes les sessions du compte sont
    révoquées puis une nouvelle session `mfa_passed=True` est créée dans la
    même transaction : l'ancien jeton cesse immédiatement d'être valide, même
    s'il reste présent dans un navigateur (cookie résiduel).

    Retourne `(jeton, nombre_de_sessions_revoquées)`.
    """
    revoquees = revoke_all_user_sessions(db, user.id, reason, commit=False)
    jeton = create_session(db, user, ip=ip, user_agent=user_agent, mfa_passed=True)
    return jeton, revoquees


def create_mfa_pending_token(user: User) -> str:
    """Jeton d'attente MFA (5 min, `scope=mfa`, sans session)."""
    return create_access_token(
        user.id,
        extra={"email": user.email, "scope": MFA_SCOPE},
        expires_minutes=MFA_PENDING_MINUTES,
    )


def validate_mfa_pending(token: str) -> int:
    """Valide un jeton d'attente MFA. Retourne l'identifiant utilisateur."""
    try:
        payload = decode_token(token)
    except jwt.PyJWTError as exc:
        raise SessionExpired("Session d'authentification expirée.") from exc
    if payload.get("scope") != MFA_SCOPE:
        raise SessionRefused("Jeton inattendu pour cette étape.")
    try:
        return int(payload.get("sub", 0))
    except (TypeError, ValueError) as exc:
        raise SessionRefused("Jeton invalide.") from exc


def check_account_usable(user: User, now: datetime | None = None) -> None:
    """Refuse les comptes inactifs, bloqués, expirés ou non vérifiés (demandes)."""
    moment = now or _now()
    if not user.is_active or (user.status or COMPTE_ACTIF) != COMPTE_ACTIF:
        raise AccountBlocked("Compte suspendu, expiré ou révoqué.")
    if user.expires_at is not None and moment >= user.expires_at.replace(tzinfo=None):
        raise AccountBlocked("Compte expiré.")
    if user.created_via_request_id is not None and user.email_verified_at is None:
        raise AccountBlocked("Adresse e-mail non vérifiée.")


def validate_session(
    db: Session, payload: dict, *, touch_activity: bool = True
) -> tuple[User, UserSession]:
    """Valide un payload JWT décodé ; affichage de refus sans écriture si demandé."""
    if (payload or {}).get("scope") == MFA_SCOPE:
        raise MfaRequired("Validation MFA requise avant tout accès.")
    jti = (payload or {}).get("jti")
    try:
        user_id = int((payload or {}).get("sub", 0))
    except (TypeError, ValueError) as exc:
        raise SessionRefused("Jeton invalide.") from exc
    now = _now()
    row = db.get(UserSession, str(jti)) if jti else None
    if row is None or row.user_id != user_id:
        raise SessionExpired("Session inconnue ou expirée : reconnectez-vous.")
    if row.revoked_at is not None:
        raise SessionRevoked("Session révoquée : reconnectez-vous.")
    if now >= row.absolute_expires_at.replace(tzinfo=None):
        raise SessionExpired("Session expirée : reconnectez-vous.")
    user = db.get(User, user_id)
    if user is None:
        raise SessionRefused("Utilisateur inexistant.")
    check_account_usable(user, now)
    idle = idle_minutes_for(user)
    last_seen = (row.last_seen_at or row.created_at).replace(tzinfo=None)
    if idle is not None and (now - last_seen).total_seconds() > idle * 60:
        if touch_activity:
            row.revoked_at = now
            row.revoked_reason = "idle_timeout"
            db.commit()
        raise SessionIdleTimeout("Session expirée par inactivité : reconnectez-vous.")
    if (
        mfa_required_for(user)
        and mfa_enrolled(db, user.id)
        and not row.mfa_passed
    ):
        raise MfaRequired("Validation MFA requise pour ce compte.")
    if (
        mfa_required_for(user)
        and not mfa_enrolled(db, user.id)
    ):
        raise MustEnrollMfa("Enrôlement MFA requis : configurez votre second facteur.")
    if touch_activity and (now - last_seen).total_seconds() > LAST_SEEN_WRITE_SECONDS:
        row.last_seen_at = now
        db.commit()
    return user, row


def revoke_session(db: Session, jti: str, reason: str = "logout") -> bool:
    """Révoque une session. Retourne False si inconnue ou déjà révoquée."""
    row = db.get(UserSession, jti)
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = _now()
    row.revoked_reason = reason[:120]
    db.commit()
    return True


def revoke_all_user_sessions(
    db: Session,
    user_id: int,
    reason: str,
    *,
    except_jti: str | None = None,
    commit: bool = True,
) -> int:
    """Révoque toutes les sessions d'un utilisateur (suspension, mot de passe...).

    `commit=False` laisse l'appelant valider une transaction unique (révocation
    + état d'attente / nouvelle session dans le même commit).
    """
    now = _now()
    query = select(UserSession).where(
        UserSession.user_id == user_id, UserSession.revoked_at.is_(None)
    )
    if except_jti:
        query = query.where(UserSession.jti != except_jti)
    count = 0
    for row in db.execute(query).scalars():
        row.revoked_at = now
        row.revoked_reason = reason[:120]
        count += 1
    if commit:
        db.commit()
    else:
        db.flush()
    return count


def list_active_sessions(db: Session, user_id: int) -> list[UserSession]:
    """Sessions actives (ni révoquées ni absolument expirées)."""
    now = _now()
    return list(
        db.execute(
            select(UserSession)
            .where(
                UserSession.user_id == user_id,
                UserSession.revoked_at.is_(None),
                UserSession.absolute_expires_at > now,
            )
            .order_by(UserSession.last_seen_at.desc())
        ).scalars()
    )


def purge_expired_sessions(db: Session) -> int:
    """Purge les sessions absolument expirées. Retourne le nombre supprimé."""
    now = _now()
    deleted = (
        db.query(UserSession)
        .filter(UserSession.absolute_expires_at <= now)
        .delete()
    )
    db.commit()
    return deleted
