"""LAC-LIVE-PREP-01 : regime d'IS qualifie (R01-B) et registre des deficits (R06-B).

Revision ID: f1a2b3c4d5e6
Revises: e4f1a2b3c5d6
Create Date: 2026-12-07

Strictement ADDITIVE : trois tables nouvelles, aucune colonne existante n'est
modifiee, aucun type n'est change, aucune donnee n'est supprimee.

  - `fiscal_regime_qualifications` : regime d'IS retenu par exercice (un seul
    par dossier et par exercice), avec benefice de reference, qualification de
    l'historique 100 M DH (CGI art. 247-XXXVII-A) et justificatif ;
  - `fiscal_deficits` : origine d'un deficit fiscal par exercice (montant,
    fraction amortissements CGI art. 12, verrouillage) ;
  - `fiscal_deficit_utilisations` : imputations par exercice (une seule par
    origine et par exercice).

Le solde disponible n'est pas stocke : il est derive des imputations, ce qui
interdit toute divergence entre le registre et son etat. Les cles etrangeres
sont en `ON DELETE CASCADE` vers `companies` (isolation multi-dossier) et
`ON DELETE SET NULL` vers `users` (tracabilite de l'auteur sans bloquer la
suppression d'un compte).

Rollback : suppression des trois tables (les donnees comptables et les
declarations deposees ne sont jamais touchees ; les qualifications et
imputations saisies entre-temps sont perdues — documente au rapport).
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "f1a2b3c4d5e6"
down_revision = "e4f1a2b3c5d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fiscal_regime_qualifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("annee", sa.Integer(), nullable=False),
        sa.Column("regime", sa.String(length=40), nullable=False, server_default="standard"),
        sa.Column(
            "bnf_reference",
            sa.Numeric(precision=14, scale=2),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "historique_100m", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("justificatif", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "qualifie_par_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "qualifie_le", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "company_id", "annee", name="uq_fiscal_regime_qualifications_company_annee"
        ),
        sa.CheckConstraint("annee >= 2000 AND annee <= 2100", name="annee_valide"),
        sa.CheckConstraint("bnf_reference >= 0", name="bnf_reference_positif"),
    )

    op.create_table(
        "fiscal_deficits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("annee_origine", sa.Integer(), nullable=False),
        sa.Column("montant_origine", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column(
            "fraction_amortissements",
            sa.Numeric(precision=14, scale=2),
            nullable=False,
            server_default="0",
        ),
        sa.Column("justificatif", sa.Text(), nullable=False, server_default=""),
        sa.Column("verrouille", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("verrouille_le", sa.DateTime(), nullable=True),
        sa.Column(
            "verrouille_par_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "cree_par_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "company_id", "annee_origine", name="uq_fiscal_deficits_company_annee_origine"
        ),
        sa.CheckConstraint(
            "annee_origine >= 2000 AND annee_origine <= 2100", name="annee_valide"
        ),
        sa.CheckConstraint("montant_origine > 0", name="montant_origine_positif"),
        sa.CheckConstraint(
            "fraction_amortissements >= 0 AND fraction_amortissements <= montant_origine",
            name="fraction_amortissements_valide",
        ),
    )
    op.create_index("ix_fiscal_deficits_verrouille", "fiscal_deficits", ["verrouille"])

    op.create_table(
        "fiscal_deficit_utilisations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "deficit_id",
            sa.Integer(),
            sa.ForeignKey("fiscal_deficits.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("annee_imputation", sa.Integer(), nullable=False),
        sa.Column("montant", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("reference", sa.String(length=60), nullable=False, server_default=""),
        sa.Column(
            "impute_par_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("impute_le", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "deficit_id",
            "annee_imputation",
            name="uq_fiscal_deficit_utilisations_deficit_annee",
        ),
        sa.CheckConstraint(
            "annee_imputation >= 2000 AND annee_imputation <= 2100", name="annee_valide"
        ),
        sa.CheckConstraint("montant > 0", name="montant_positif"),
    )


def downgrade() -> None:
    op.drop_table("fiscal_deficit_utilisations")
    op.drop_index("ix_fiscal_deficits_verrouille", table_name="fiscal_deficits")
    op.drop_table("fiscal_deficits")
    op.drop_table("fiscal_regime_qualifications")
