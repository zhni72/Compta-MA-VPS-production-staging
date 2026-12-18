"""LR02 additif : justificatifs, sans modification des données existantes.

Revision ID: lr02a20261217
Revises: ws04a20261215
"""
from alembic import op
import sqlalchemy as sa
revision = "lr02a20261217"
down_revision = "ws04a20261215"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table(
        "fiscal_evidence",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=False),
        sa.Column("reference", sa.String(250), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("recorded_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("legal_reference", sa.String(250), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("valid_from <= valid_to", name=op.f("ck_fiscal_evidence_valid_dates")),
        sa.CheckConstraint("subject_id > 0", name=op.f("ck_fiscal_evidence_positive_subject")),
        sa.UniqueConstraint("company_id", "kind", "subject_id", "valid_from", "valid_to", "reference", "sha256", name="uq_fiscal_evidence_document"),
    )
    op.create_index("ix_fiscal_evidence_company_id", "fiscal_evidence", ["company_id"])

def downgrade():
    # Ne jamais supprimer des justificatifs historiques en rollback automatique.
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT COUNT(*) FROM fiscal_evidence")).scalar_one():
        raise RuntimeError("LR02: justificatifs présents, downgrade destructif refusé")
    op.drop_index("ix_fiscal_evidence_company_id", table_name="fiscal_evidence")
    op.drop_table("fiscal_evidence")
