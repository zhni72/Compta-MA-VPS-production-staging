"""Securite : hachage des mots de passe (Argon2id) et jetons JWT.

Utilise des le MVP (un utilisateur), indispensable en phase 2 (multi-utilisateurs).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from app.core.config import settings

import secrets

_hasher = PasswordHasher()

# LAC-IAM-01 (R-04/R-05) : le registre mémoire des révocations est SUPPRIMÉ et
# remplacé par les sessions adossées en base (`app/services/sessions.py`).
# Les jetons émis avant le déploiement (sans ligne de session) sont refusés :
# chaque utilisateur se reconnecte une fois (transition documentée).


def hash_password(plain_password: str) -> str:
    """Hache un mot de passe avec Argon2id."""
    return _hasher.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verifie un mot de passe contre son empreinte Argon2id."""
    try:
        return _hasher.verify(password_hash, plain_password)
    except (VerifyMismatchError, InvalidHashError, ValueError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """Indique si une empreinte doit être régénérée (montée en paramètres).

    Appelé après chaque succès d'authentification : les hashes existants sont
    préservés et vérifiables, et migrés en douceur si les paramètres Argon2
    évoluent (LAC-IAM-01, compatibilité des hashes).
    """
    try:
        return bool(_hasher.check_needs_rehash(password_hash))
    except (InvalidHashError, ValueError, AttributeError):
        return False


def create_access_token(
    subject: str,
    extra: dict[str, Any] | None = None,
    expires_minutes: int | None = None,
    jti: str | None = None,
) -> str:
    """Genere un jeton d'acces JWT pour un utilisateur (`sub` = identifiant).

    LAC-IAM-01 : le `jti` peut être imposé (sessions adossées en base) ;
    sinon un identifiant aléatoire est généré (compatibilité, jetons MFA).
    """
    minutes = expires_minutes or settings.access_token_expire_minutes
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(subject),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=minutes)).timestamp()),
        "jti": jti or secrets.token_urlsafe(16),
    }
    if extra:
        extra = {k: v for k, v in extra.items() if k != "jti"}
        payload.update(extra)
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def decode_token(token: str) -> dict[str, Any]:
    """Decode et valide un jeton JWT. Leve jwt.PyJWTError si invalide/expire."""
    return jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])


def decode_token_unverified(token: str) -> dict[str, Any] | None:
    """Décode sans vérifier l'expiration (déconnexion : révoquer même expiré).

    La SIGNATURE reste vérifiée. Retourne `None` si le jeton est forgé.
    """
    try:
        return jwt.decode(
            token, settings.secret_key, algorithms=[settings.algorithm],
            options={"verify_exp": False},
        )
    except jwt.PyJWTError:
        return None