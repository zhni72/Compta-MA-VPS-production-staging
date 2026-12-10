"""Dependances FastAPI : session, utilisateur, societe courante, roles (RBAC)."""

from __future__ import annotations

from collections.abc import Callable

import jwt
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.workspace_policy import accessible_company_ids, can_access, is_platform_admin
from app.core.config import settings
from app.core.security import decode_token
from app.db.session import get_db
from app.models import Company, User
from app.services.sessions import (
    AccountBlocked,
    MfaRequired,
    MustEnrollMfa,
    SessionExpired,
    SessionIdleTimeout,
    SessionRefused,
    SessionRevoked,
    validate_session,
)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/token", auto_error=False)


def get_current_user(
    token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Utilisateur authentifié (session adossée : révocation, expirations, MFA)."""
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentification requise",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = decode_token(token)
    except (jwt.PyJWTError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Jeton invalide ou expire",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    try:
        user, _ = validate_session(db, payload)
    except MustEnrollMfa as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc) + " (enrôlement via l'interface web).",
        ) from exc
    except MfaRequired as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except AccountBlocked as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except (SessionRevoked, SessionExpired, SessionIdleTimeout) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except SessionRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc
    return user


def get_current_session_user(
    token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    """Variante retournant `(utilisateur, session)` (opérations sensibles MFA)."""
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentification requise",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = decode_token(token)
        return validate_session(db, payload)
    except (jwt.PyJWTError, SessionRefused) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session invalide ou expirée : reconnectez-vous.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def get_current_company(
    x_company_id: int | None = Header(default=None, alias="X-Company-Id"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Company:
    """Dossier actif explicitement autorisé. Aucun repli hors affectation."""
    assigned = accessible_company_ids(db, user.id)
    if x_company_id is not None and x_company_id not in assigned:
        raise HTTPException(status_code=403, detail="Dossier non autorisé")
    if not assigned:
        raise HTTPException(status_code=403, detail="Aucun dossier autorisé")
    company_id = x_company_id if x_company_id is not None else min(assigned)
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=403, detail="Dossier non autorisé")
    return company


def require_roles(*codes: str):
    """Rôles métier du dossier résolu par la même dépendance que le handler."""
    def dependency(user: User = Depends(get_current_user),
                   company: Company = Depends(get_current_company),
                   db: Session = Depends(get_db)) -> User:
        if can_access(db, user.id, company.id, *codes):
            return user
        raise HTTPException(status_code=403, detail="Role insuffisant dans ce dossier")
    return dependency


def require_path_company_roles(*codes: str):
    """Le dossier dans le chemin fait foi, jamais un en-tête concurrent."""
    def dependency(company_id: int, user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)) -> User:
        if can_access(db, user.id, company_id, *codes):
            return user
        raise HTTPException(status_code=403, detail="Role insuffisant dans ce dossier")
    return dependency


def require_platform_admin(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
    if is_platform_admin(db, user.id):
        return user
    raise HTTPException(status_code=403, detail="Administration plateforme requise")
