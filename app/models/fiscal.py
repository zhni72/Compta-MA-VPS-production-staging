"""Registres fiscaux d'IS : qualification du regime et deficits reportables.

LAC-LIVE-PREP-01 (lots R01-B et R06-B). Deux registres **auditables**, crees par
une migration additive (aucune colonne existante n'est modifiee) :

1. `fiscal_regime_qualifications` (R01-B) — le regime d'IS **retenu** pour un
   exercice. Les taux particuliers (industriel, financier, CFC/ZAI, convention
   d'investissement) et l'historique de benefice 100 M DH (CGI art.
   247-XXXVII-A) ne sont **jamais devines** : ils sont qualifies par le
   comptable, avec justificatif. Le regime de droit commun est le defaut, il
   n'exige aucun document.

2. `fiscal_deficits` / `fiscal_deficit_utilisations` (R06-B) — registre des
   deficits fiscaux : origine (exercice + montant + fraction amortissements
   admissible, CGI art. 12), imputations par exercice, verrouillage. Le solde
   disponible est **derive** (`montant_origine - somme des imputations`), il
   n'est jamais stocke : aucune divergence possible entre le registre et son
   etat.

Isolation multi-dossier : toutes les tables portent `company_id` avec une cle
etrangere `ON DELETE CASCADE` et une contrainte d'unicite par dossier.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.types import Money

# ---------------------------------------------------------------------------
# Regimes d'IS qualifiables (valeurs persistees : ne jamais renommer)
# ---------------------------------------------------------------------------
REGIME_IS_STANDARD = "standard"  # droit commun (CGI art. 19) — defaut
REGIME_IS_SPECIAL_20 = "special_20"  # ancien taux specifique de 20 %
REGIME_IS_INDUSTRIEL = "industrial"  # entreprises industrielles (2025)
REGIME_IS_FINANCIER = "financial"  # banques, assurances, BAM, CDG
REGIME_IS_CFC = "cfc"  # Casablanca Finance City / ZAI
REGIME_IS_CONVENTION = "investment_convention"  # convention d'investissement

REGIMES_IS_QUALIFIABLES: tuple[str, ...] = (
    REGIME_IS_STANDARD,
    REGIME_IS_SPECIAL_20,
    REGIME_IS_INDUSTRIEL,
    REGIME_IS_FINANCIER,
    REGIME_IS_CFC,
    REGIME_IS_CONVENTION,
)

REGIME_IS_LABELS: dict[str, str] = {
    REGIME_IS_STANDARD: "Droit commun (CGI art. 19)",
    REGIME_IS_SPECIAL_20: "Taux specifique de 20 % (ancien regime)",
    REGIME_IS_INDUSTRIEL: "Regime industriel (CGI 2025 art. 247-XXXVII-A)",
    REGIME_IS_FINANCIER: "Etablissements de credit, assurances, BAM, CDG",
    REGIME_IS_CFC: "Casablanca Finance City / ZAI",
    REGIME_IS_CONVENTION: "Convention d'investissement (CGI art. 19-I-B-3)",
}

# Regimes qui ne s'appliquent **jamais** sans qualification explicite : ils
# ouvrent droit a un taux derogatoire et exigent donc un justificatif.
REGIMES_IS_PARTICULIERS: tuple[str, ...] = (
    REGIME_IS_SPECIAL_20,
    REGIME_IS_INDUSTRIEL,
    REGIME_IS_FINANCIER,
    REGIME_IS_CFC,
    REGIME_IS_CONVENTION,
)

# Duree legale de report d'un deficit ordinaire (CGI art. 12, exercices
# suivants). La fraction des amortissements admissibles n'est pas frappee par
# ce delai (report sans limitation de duree).
DUREE_REPORT_DEFICITAIRE = 4


class FiscalRegimeQualification(Base):
    """Regime d'IS qualifie pour un exercice (R01-B)."""

    __tablename__ = "fiscal_regime_qualifications"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "annee", name="uq_fiscal_regime_qualifications_company_annee"
        ),
        CheckConstraint("annee >= 2000 AND annee <= 2100", name="annee_valide"),
        CheckConstraint("bnf_reference >= 0", name="bnf_reference_positif"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    annee: Mapped[int] = mapped_column(Integer)
    regime: Mapped[str] = mapped_column(String(40), default=REGIME_IS_STANDARD)
    # Benefice net fiscal de reference au moment de la qualification : trace la
    # valeur qui a servi a comparer au seuil de 100 M DH.
    bnf_reference: Mapped[Decimal] = mapped_column(Money, default=Decimal("0.00"))
    # Historique de benefice >= 100 M DH qualifie par le comptable
    # (CGI art. 247-XXXVII-A), hors exception de cession.
    historique_100m: Mapped[bool] = mapped_column(Boolean, default=False)
    justificatif: Mapped[str] = mapped_column(Text, default="")
    qualifie_par_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    qualifie_le: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<FiscalRegimeQualification company={self.company_id} "
            f"annee={self.annee} regime={self.regime!r}>"
        )


class FiscalDeficit(Base):
    """Deficit fiscal d'origine (R06-B) — une ligne par exercice deficitaire."""

    __tablename__ = "fiscal_deficits"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "annee_origine",
            name="uq_fiscal_deficits_company_annee_origine",
        ),
        CheckConstraint(
            "annee_origine >= 2000 AND annee_origine <= 2100", name="annee_valide"
        ),
        CheckConstraint("montant_origine > 0", name="montant_origine_positif"),
        CheckConstraint(
            "fraction_amortissements >= 0 AND fraction_amortissements <= montant_origine",
            name="fraction_amortissements_valide",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    annee_origine: Mapped[int] = mapped_column(Integer)
    montant_origine: Mapped[Decimal] = mapped_column(Money)
    # Fraction « amortissements » du deficit (CGI art. 12) : reportable sans
    # limitation de duree, contrairement au deficit ordinaire.
    fraction_amortissements: Mapped[Decimal] = mapped_column(
        Money, default=Decimal("0.00")
    )
    justificatif: Mapped[str] = mapped_column(Text, default="")
    verrouille: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    verrouille_le: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    verrouille_par_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    cree_par_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    utilisations: Mapped[list[FiscalDeficitUsage]] = relationship(
        back_populates="deficit", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<FiscalDeficit company={self.company_id} origine={self.annee_origine} "
            f"montant={self.montant_origine}>"
        )


class FiscalDeficitUsage(Base):
    """Imputation d'un deficit sur le benefice d'un exercice (R06-B)."""

    __tablename__ = "fiscal_deficit_utilisations"
    __table_args__ = (
        UniqueConstraint(
            "deficit_id",
            "annee_imputation",
            name="uq_fiscal_deficit_utilisations_deficit_annee",
        ),
        CheckConstraint(
            "annee_imputation >= 2000 AND annee_imputation <= 2100", name="annee_valide"
        ),
        CheckConstraint("montant > 0", name="montant_positif"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    deficit_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_deficits.id", ondelete="CASCADE"), index=True
    )
    # Denormalise pour les controles d'isolation (aucune jointure necessaire).
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    annee_imputation: Mapped[int] = mapped_column(Integer)
    montant: Mapped[Decimal] = mapped_column(Money)
    reference: Mapped[str] = mapped_column(String(60), default="")
    impute_par_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    impute_le: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    deficit: Mapped[FiscalDeficit] = relationship(back_populates="utilisations")

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<FiscalDeficitUsage deficit={self.deficit_id} "
            f"annee={self.annee_imputation} montant={self.montant}>"
        )


__all__ = [
    "DUREE_REPORT_DEFICITAIRE",
    "REGIME_IS_CFC",
    "REGIME_IS_CONVENTION",
    "REGIME_IS_FINANCIER",
    "REGIME_IS_INDUSTRIEL",
    "REGIME_IS_LABELS",
    "REGIME_IS_SPECIAL_20",
    "REGIME_IS_STANDARD",
    "REGIMES_IS_PARTICULIERS",
    "REGIMES_IS_QUALIFIABLES",
    "FiscalDeficit",
    "FiscalDeficitUsage",
    "FiscalRegimeQualification",
]
