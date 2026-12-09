"""Dependances FastAPI : session, utilisateur, societe courante, roles (RBAC)."""

from __future__ import annotations

from collections.abc import Callable

import jwt
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.access_policy import has_roles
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
    """Societe courante, avec isolation par dossier (LAC-DEMO-06).

    - ``X-Company-Id`` explicite : autorisé si superadmin, si l'utilisateur n'a
      aucune affectation (installation historique mono-dossier), ou si le dossier
      figure parmi ses affectations ; sinon 403 (IDOR refusé, fail-closed).
    - Sans en-tête : premier dossier actif affecté à l'utilisateur (ou premier
      dossier actif pour superadmin / historique sans affectation).
    """
    assigned = set(user.company_ids or set())
    # LAC-IAM-01 (E) : en exposition publique, un compte ordinaire sans
    # affectation n'obtient implicitement AUCUN dossier (repli historique levé).
    if (
        (settings.is_demo or settings.environment == "production")
        and not user.is_superadmin
        and not assigned
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès refusé : aucun dossier affecté à cet utilisateur",
        )
    if x_company_id is not None:
        if not user.is_superadmin and assigned and x_company_id not in assigned:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Accès refusé : dossier non affecté à cet utilisateur",
            )
        company = db.get(Company, x_company_id)
    elif not user.is_superadmin and assigned:
        company = db.execute(
            select(Company)
            .where(Company.is_active.is_(True), Company.id.in_(assigned))
            .order_by(Company.id)
        ).scalars().first()
    else:
        company = db.execute(
            select(Company).where(Company.is_active.is_(True)).order_by(Company.id)
        ).scalars().first()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Aucune societe disponible : executez l'amorcage (python -m app.db.seed)",
        )
    return company


def require_roles(*codes: str) -> Callable[[User], User]:
    """Controle d'acces par role (RBAC)."""

    def dependency(user: User = Depends(get_current_user)) -> User:
        if has_roles(user, *codes):
            return user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Acces refuse : role requis parmi {sorted(codes)}",
        )

    return dependency