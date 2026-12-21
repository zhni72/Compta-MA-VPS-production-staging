"""Habilitation pédagogique explicite, clôture pédagogique et traçabilité d'émetteur.

Migration strictement additive (LAC-DEMO-FINAL-06) : aucune donnée historique n'est
modifiée. Les formations, membres, devoirs, remises et preuves existants conservent
leurs valeurs ; les nouvelles colonnes restent NULL (habilitation absente, formation
non clôturée, invitation historique émise par un administrateur).
"""
from alembic import op
import sqlalchemy as sa

revision = "tr03b20261221"
down_revision = "tr03a20261220"
branch_labels = None
depends_on = None


def _table_columns(bind, table):
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def _add_column(bind, table, column, ddl_sqlite, referent=None, constraint=None):
    """Ajoute une colonne nulle si elle n'existe pas déjà (idempotence contrôlée)."""
    if column.name in _table_columns(bind, table):
        return
    if bind.dialect.name == "sqlite":
        op.execute(ddl_sqlite)
    else:
        op.add_column(table, column)
        if referent is not None and constraint is not None:
            op.create_foreign_key(constraint, table, referent[0], [column.name], [referent[1]])


def upgrade():
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError("Dialecte de migration non qualifié : " + dialect)
    if not sa.inspect(bind).has_table("training_trainer_delegations"):
        op.create_table(
            "training_trainer_delegations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("granted_by", sa.Integer(), nullable=False),
            sa.Column("granted_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_by", sa.Integer(), nullable=True),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_training_delegation_user"),
            sa.ForeignKeyConstraint(["granted_by"], ["users.id"], name="fk_training_delegation_granted_by"),
            sa.ForeignKeyConstraint(["revoked_by"], ["users.id"], name="fk_training_delegation_revoked_by"),
            sa.CheckConstraint("expires_at > granted_at", name="ck_training_delegation_dates"),
            sa.CheckConstraint("revoked_at IS NULL OR revoked_at >= granted_at", name="ck_training_delegation_revoked"),
        )
        op.create_index("ix_training_trainer_delegations_user", "training_trainer_delegations", ["user_id"])
    _add_column(
        bind, "training_spaces",
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        "ALTER TABLE training_spaces ADD COLUMN closed_at DATETIME",
    )
    _add_column(
        bind, "training_spaces",
        sa.Column("closed_by", sa.Integer(), nullable=True),
        "ALTER TABLE training_spaces ADD COLUMN closed_by INTEGER CONSTRAINT fk_training_closed_by REFERENCES users(id)",
        referent=("users", "id"), constraint="fk_training_closed_by",
    )
    _add_column(
        bind, "training_spaces",
        sa.Column("closed_pending", sa.Integer(), nullable=True),
        "ALTER TABLE training_spaces ADD COLUMN closed_pending INTEGER",
    )
    _add_column(
        bind, "training_invitations",
        sa.Column("issued_by_delegation_id", sa.Integer(), nullable=True),
        "ALTER TABLE training_invitations ADD COLUMN issued_by_delegation_id INTEGER CONSTRAINT fk_training_invitation_delegation REFERENCES training_trainer_delegations(id)",
        referent=("training_trainer_delegations", "id"), constraint="fk_training_invitation_delegation",
    )


def downgrade():
    raise RuntimeError("Downgrade destructif interdit : conserver la traçabilité pédagogique.")
