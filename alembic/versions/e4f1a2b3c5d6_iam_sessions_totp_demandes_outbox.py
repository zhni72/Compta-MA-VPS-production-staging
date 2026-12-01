"""IAM LAC-IAM-01 : sessions persistantes, TOTP, demandes d'acces, outbox.

Revision ID: e4f1a2b3c5d6
Revises: a50e63267636
Create Date: 2026-11-30

Strictement ADDITIVE et non destructive :
  - 7 tables créées (sessions, TOTP, codes de secours, jetons de récupération,
    compteurs de limitation, demandes de comptes, file d'e-mails) ;
  - 5 colonnes ajoutées à `users` avec défauts préservant l'existant
    (statut `actif`, expirations nulles, vérification non exigée pour les
    comptes historiques).
Rollback : suppression des colonnes et des tables (les données métier
comptables ne sont jamais touchées ; les sessions/demandes créées entre-temps
sont perdues — acceptable, documenté au rapport).
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = 'e4f1a2b3c5d6'
down_revision = 'a50e63267636'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(length=20), nullable=False, server_default="demo_prospect"),
        sa.Column("first_name", sa.String(length=80), nullable=False),
        sa.Column("last_name", sa.String(length=80), nullable=False),
        sa.Column("company_name", sa.String(length=150), nullable=False),
        sa.Column("email", sa.String(length=150), nullable=False, index=True),
        sa.Column("phone", sa.String(length=40), nullable=True),
        sa.Column("motif", sa.String(length=500), nullable=False),
        sa.Column("consentement", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("consentement_at", sa.DateTime(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="recue", index=True),
        sa.Column("email_token_hash", sa.String(length=64), nullable=True),
        sa.Column("email_token_expires_at", sa.DateTime(), nullable=True),
        sa.Column("invitation_token_hash", sa.String(length=64), nullable=True),
        sa.Column("invitation_expires_at", sa.DateTime(), nullable=True),
        sa.Column("assigned_roles", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("assigned_company_ids", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("motif_refus", sa.String(length=500), nullable=True),
        sa.Column("created_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "user_sessions",
        sa.Column("jti", sa.String(length=64), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("absolute_expires_at", sa.DateTime(), nullable=False, index=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_reason", sa.String(length=120), nullable=True),
        sa.Column("ip", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("user_agent", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("mfa_passed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "user_totp",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("secret_encrypted", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("enrolled_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
        sa.Column("last_counter", sa.BigInteger(), nullable=False, server_default="-1"),
    )
    op.create_table(
        "recovery_codes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "code_hash"),
    )
    op.create_table(
        "password_reset_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "rate_counters",
        sa.Column("key", sa.String(length=200), primary_key=True),
        sa.Column("window_start", sa.DateTime(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "email_outbox",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("to_email", sa.String(length=150), nullable=False, index=True),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("body_text", sa.Text(), nullable=False),
        sa.Column("body_html", sa.Text(), nullable=True),
        sa.Column("kind", sa.String(length=40), nullable=False, server_default="notification"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending", index=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.Column("dedupe_key", sa.String(length=100), nullable=True, unique=True),
    )
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("status", sa.String(length=20), nullable=False, server_default="actif"))
        batch_op.add_column(sa.Column("expires_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("email_verified_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("created_via_request_id", sa.Integer(), sa.ForeignKey("account_requests.id", ondelete="SET NULL"), nullable=True))
        batch_op.add_column(sa.Column("password_changed_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("password_changed_at")
        batch_op.drop_column("created_via_request_id")
        batch_op.drop_column("email_verified_at")
        batch_op.drop_column("expires_at")
        batch_op.drop_column("status")
    op.drop_table("email_outbox")
    op.drop_table("rate_counters")
    op.drop_table("password_reset_tokens")
    op.drop_table("recovery_codes")
    op.drop_table("user_totp")
    op.drop_table("user_sessions")
    op.drop_table("account_requests")
