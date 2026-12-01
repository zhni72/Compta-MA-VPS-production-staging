"""Modèles IAM (LAC-IAM-01) : sessions persistantes, MFA TOTP, demandes d'accès.

Tables strictement ADDITIVES (migration Alembic non destructive) :
  - `user_sessions` : sessions JWT adossées (expiration absolue + inactivité,
    révocation, Cohérence multi-workers, survie au redémarrage) ;
  - `user_totp` : secret TOTP chiffré (Fernet, clé hors dépôt), anti-rejeu ;
  - `recovery_codes` : codes de secours à usage unique (empreintes SHA-256) ;
  - `rate_counters` : limitation atomique par clé (compte / IP / TOTP) ;
  - `account_requests` : cycle de vie des demandes DEMO/LIVE (états contrôlés) ;
  - `email_outbox` : file transactionnelle persistante (pas de perte silencieuse).

Conventions : datetimes naïfs UTC (cohérents avec `func.now()` du socle),
comparés en Python à `datetime.now(timezone.utc)` dépourvu de tzinfo.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# --- États de compte (colonne `users.status`, défaut `actif`) -----------------
COMPTE_ACTIF = "actif"
COMPTE_SUSPENDU = "suspendu"
COMPTE_EXPIRE = "expire"
COMPTE_REVOQUE = "revoque"
COMPTE_STATUTS = (COMPTE_ACTIF, COMPTE_SUSPENDU, COMPTE_EXPIRE, COMPTE_REVOQUE)
COMPTE_STATUT_LABELS = {
    COMPTE_ACTIF: "Actif",
    COMPTE_SUSPENDU: "Suspendu",
    COMPTE_EXPIRE: "Expiré",
    COMPTE_REVOQUE: "Révoqué",
}

# --- Demandes d'accès ----------------------------------------------------------
DEMANDE_RECUE = "recue"
DEMANDE_EMAIL_VERIFIEE = "email_verifiee"
DEMANDE_EN_ATTENTE = "en_attente"  # e-mail vérifié, en attente de validation admin
DEMANDE_INVITATION_EMISE = "invitation_emise"
DEMANDE_REFUSEE = "refusee"
DEMANDE_EXPIREE = "expiree"
DEMANDE_STATUTS = (
    DEMANDE_RECUE,
    DEMANDE_EMAIL_VERIFIEE,
    DEMANDE_EN_ATTENTE,
    DEMANDE_INVITATION_EMISE,
    DEMANDE_REFUSEE,
    DEMANDE_EXPIREE,
)
DEMANDE_STATUT_LABELS = {
    DEMANDE_RECUE: "Demande reçue",
    DEMANDE_EMAIL_VERIFIEE: "E-mail vérifié",
    DEMANDE_EN_ATTENTE: "En attente de validation",
    DEMANDE_INVITATION_EMISE: "Invitation émise",
    DEMANDE_REFUSEE: "Demande refusée",
    DEMANDE_EXPIREE: "Expirée",
}
DEMANDE_TRANSITIONS = {
    DEMANDE_RECUE: (DEMANDE_EMAIL_VERIFIEE, DEMANDE_EXPIREE),
    DEMANDE_EMAIL_VERIFIEE: (DEMANDE_EN_ATTENTE,),
    DEMANDE_EN_ATTENTE: (DEMANDE_INVITATION_EMISE, DEMANDE_REFUSEE, DEMANDE_EXPIREE),
    DEMANDE_INVITATION_EMISE: (DEMANDE_EXPIREE,),  # + activation (compte créé)
    DEMANDE_REFUSEE: (),
    DEMANDE_EXPIREE: (),
}
DEMANDE_KIND_PROSPECT = "demo_prospect"  # 7 jours, lecture seule partagée
DEMANDE_KIND_FORMATION = "demo_formation"  # 30 jours, dossiers fictifs
DEMANDE_KIND_LIVE = "live_client"  # parcours LIVE (désactivé par défaut)
DEMANDE_KINDS = (DEMANDE_KIND_PROSPECT, DEMANDE_KIND_FORMATION, DEMANDE_KIND_LIVE)

# --- Outbox --------------------------------------------------------------------
OUTBOX_PENDING = "pending"
OUTBOX_SENT = "sent"
OUTBOX_FAILED = "failed"
OUTBOX_STATUTS = (OUTBOX_PENDING, OUTBOX_SENT, OUTBOX_FAILED)


class UserSession(Base):
    """Session authentifiée adossée (JWT `jti` = clé primaire)."""

    __tablename__ = "user_sessions"

    jti: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked_reason: Mapped[str | None] = mapped_column(String(120))
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    mfa_passed: Mapped[bool] = mapped_column(Boolean, default=False)


class UserTotp(Base):
    """Enrôlement TOTP d'un utilisateur (secret chiffré, anti-rejeu par compteur)."""

    __tablename__ = "user_totp"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    secret_encrypted: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    enrolled_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_counter: Mapped[int] = mapped_column(BigInteger, default=-1)


class RecoveryCode(Base):
    """Code de secours MFA à usage unique (seule l'empreinte est stockée)."""

    __tablename__ = "recovery_codes"
    __table_args__ = (UniqueConstraint("user_id", "code_hash"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    code_hash: Mapped[str] = mapped_column(String(64))
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class PasswordResetToken(Base):
    """Jeton de récupération de compte (usage unique, 30 min, haché)."""

    __tablename__ = "password_reset_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class RateCounter(Base):
    """Compteur de limitation atomique par clé et fenêtre fixe."""

    __tablename__ = "rate_counters"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime)
    count: Mapped[int] = mapped_column(Integer, default=0)


class AccountRequest(Base):
    """Demande d'accès DEMO/LIVE (états contrôlés, jetons hachés)."""

    __tablename__ = "account_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), default=DEMANDE_KIND_PROSPECT)
    first_name: Mapped[str] = mapped_column(String(80))
    last_name: Mapped[str] = mapped_column(String(80))
    company_name: Mapped[str] = mapped_column(String(150))
    email: Mapped[str] = mapped_column(String(150), index=True)
    phone: Mapped[str | None] = mapped_column(String(40))
    motif: Mapped[str] = mapped_column(String(500))
    consentement: Mapped[bool] = mapped_column(Boolean, default=False)
    consentement_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), default=DEMANDE_RECUE, index=True)
    email_token_hash: Mapped[str | None] = mapped_column(String(64))
    email_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    invitation_token_hash: Mapped[str | None] = mapped_column(String(64))
    invitation_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    assigned_roles: Mapped[str] = mapped_column(Text, default="[]")  # JSON
    assigned_company_ids: Mapped[str] = mapped_column(Text, default="[]")  # JSON
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    motif_refus: Mapped[str | None] = mapped_column(String(500))
    created_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class EmailOutbox(Base):
    """File transactionnelle d'e-mails (envoi borné, sans perte silencieuse)."""

    __tablename__ = "email_outbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    to_email: Mapped[str] = mapped_column(String(150), index=True)
    subject: Mapped[str] = mapped_column(String(200))
    body_text: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(40), default="notification")
    status: Mapped[str] = mapped_column(String(20), default=OUTBOX_PENDING, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(String(300))
    dedupe_key: Mapped[str | None] = mapped_column(String(100), unique=True)
