"""Schemas utilisateur, role et jeton d'acces."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class Token(BaseModel):
    # LAC-IAM-01 : `access_token` est vide quand la MFA est requise — le client
    # doit alors appeler `/auth/mfa/verify` avec `mfa_token` + code TOTP.
    access_token: str = ""
    token_type: str = "bearer"
    mfa_required: bool = False
    mfa_token: str | None = None


class UserCreate(BaseModel):
    email: str = Field(..., max_length=150)
    password: str = Field(..., min_length=15, description="15 caracteres minimum (NIST, LAC-IAM-01)")
    full_name: str | None = None
    roles: list[str] = Field(default_factory=lambda: ["COMPTABLE"])
    is_superadmin: bool = False


class MfaVerify(BaseModel):
    """Vérification du second facteur (API)."""

    mfa_token: str = Field(..., min_length=10)
    code: str = Field(..., min_length=6, max_length=9)


class MfaRecover(BaseModel):
    """Connexion par code de secours (API, usage unique)."""

    mfa_token: str = Field(..., min_length=10)
    recovery_code: str = Field(..., min_length=8, max_length=64)


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    full_name: str
    is_active: bool
    is_superadmin: bool
    role_codes: set[str] = Field(default_factory=set)