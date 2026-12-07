"""Schemas Pydantic du regime d'IS (R01-B) et du registre des deficits (R06-B)."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, Field

from app.models.fiscal import REGIMES_IS_QUALIFIABLES


class RegimeIsQualificationRequest(BaseModel):
    """Qualification du regime d'IS d'un exercice (jamais deduit : saisi + justifie)."""

    regime: str = Field(
        description=(
            "Regime retenu pour l'exercice : "
            + ", ".join(REGIMES_IS_QUALIFIABLES)
            + ". Un regime derogatoire exige un justificatif ecrit."
        )
    )
    bnf_reference: Decimal = Field(
        default=Decimal("0"),
        ge=0,
        description=(
            "Benefice net fiscal de reference de l'exercice (sert au taux applique et au "
            "seuil 100 M DH, jamais a deduire le regime)."
        ),
    )
    historique_100m: bool = Field(
        default=False,
        description=(
            "L'entreprise a realise un benefice >= 100 M DH au titre d'un exercice "
            "precedent (CGI art. 247-XXXVII-A) : qualification explicite."
        ),
    )
    justificatif: str = Field(
        default="",
        max_length=2000,
        description="Motif de la qualification (obligatoire pour tout regime derogatoire).",
    )


class DeficitCreateRequest(BaseModel):
    """Enregistrement d'une origine de deficit fiscal (CGI art. 12)."""

    annee_origine: int = Field(ge=2000, le=2100, description="Exercice de naissance du deficit")
    montant_origine: Decimal = Field(gt=0, description="Deficit fiscal constate (DH)")
    fraction_amortissements: Decimal = Field(
        default=Decimal("0"),
        ge=0,
        description=(
            "Part du deficit correspondant aux amortissements (reportable sans limite de "
            "duree, CGI art. 12) — ne peut depasser le montant d'origine."
        ),
    )
    justificatif: str = Field(
        default="",
        max_length=2000,
        description="Origine et nature du deficit (obligatoire : tracabilite fiscale).",
    )


class DeficitAllocation(BaseModel):
    """Part d'un deficit d'origine imputee sur l'exercice."""

    deficit_id: int = Field(gt=0, description="Origine de deficit (registre du dossier)")
    montant: Decimal = Field(gt=0, description="Montant impute sur cette origine (DH)")


class DeficitImputationRequest(BaseModel):
    """Imputation du report deficitaire sur un exercice (FIFO ou allocations explicites)."""

    annee: int = Field(ge=2000, le=2100, description="Exercice d'imputation")
    montant: Decimal | None = Field(
        default=None,
        gt=0,
        description="Montant a imputer (FIFO par anciennete). Exclusif avec `allocations`.",
    )
    allocations: list[DeficitAllocation] | None = Field(
        default=None,
        description="Imputation explicite origine par origine (complète le mode FIFO).",
    )
    reference: str = Field(
        default="", max_length=60, description="Reference de la piece (liasse, declaration)"
    )
    simulation: bool = Field(
        default=False,
        description="Simulation : aucun montant n'est ecrit (le projet d'imputation est renvoye).",
    )


class DeficitVerrouillageRequest(BaseModel):
    """Verrouillage d'une origine de deficit (apres declaration definitive)."""

    justificatif: str = Field(
        default="",
        max_length=2000,
        description="Motif du verrouillage (declaration deposee, controle fiscal...).",
    )
