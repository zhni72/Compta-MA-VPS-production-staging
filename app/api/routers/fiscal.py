"""Regime d'IS qualifie (R01-B) et registre des deficits fiscaux (R06-B).

Aucune de ces routes ne **devine** une qualification fiscale : le regime d'IS et
le report deficitaire sont saisis, justifies et traces (audit). Les montants
renvoyes sont toujours derives du registre (aucun solde stocke).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.api.deps import get_current_company, get_current_user, require_roles
from app.api.errors import http_error
from app.core.rate_limit import get_client_ip
from app.db.session import get_db
from app.models import Company, User
from app.schemas.fiscal import (
    DeficitCreateRequest,
    DeficitImputationRequest,
    DeficitVerrouillageRequest,
    RegimeIsQualificationRequest,
)
from app.services.fiscal_deficits import (
    LONGUEUR_REFERENCE_MIN,
    DeficitError,
    DeficitIntrouvable,
    enregistrer_deficit,
    etat_registre,
    imputer_deficits,
    verrouiller_deficit,
)
from app.services.fiscal_regime import (
    RegimeIsError,
    etat_regime_is,
    qualifier_regime_is,
)

router = APIRouter(prefix="/fiscal", tags=["fiscal"])

# La qualification du regime et le registre des deficits engagent la declaration :
# ADMIN / EXPERT_COMPTABLE / COMPTABLE (RBAC identique aux autres mutations fiscales).
MUTATION_ROLES = ("ADMIN", "EXPERT_COMPTABLE", "COMPTABLE")


@router.get("/regime/{annee}", summary="Regime d'IS de l'exercice (registre + taux applicable)")
def regime_is_route(
    annee: int,
    bnf: float | None = Query(
        default=None,
        ge=0,
        description="Benefice net fiscal de reference (taux applicable et seuil 100 M DH)",
    ),
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    try:
        return etat_regime_is(db, company, annee, bnf=bnf)
    except RegimeIsError as exc:
        raise http_error(exc) from exc


@router.post(
    "/regime/{annee}/qualifier",
    summary="Qualifier le regime d'IS de l'exercice (justificatif exige si derogatoire)",
)
def qualifier_regime_route(
    annee: int,
    payload: RegimeIsQualificationRequest,
    request: Request,
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*MUTATION_ROLES)),
) -> dict:
    try:
        qualifier_regime_is(
            db,
            company,
            annee,
            regime=payload.regime,
            bnf_reference=payload.bnf_reference,
            historique_100m=payload.historique_100m,
            justificatif=payload.justificatif,
            user_id=user.id,
            ip_address=get_client_ip(request),
            commit=False,
        )
        db.commit()
    except RegimeIsError as exc:
        db.rollback()
        raise http_error(exc) from exc
    return etat_regime_is(db, company, annee, bnf=payload.bnf_reference)


@router.get("/deficits/{annee}", summary="Registre des deficits fiscaux d'un exercice")
def registre_deficits_route(
    annee: int,
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    """Origines, soldes **derives** des imputations, echeances et messages du registre."""
    try:
        return etat_registre(db, company.id, annee)
    except DeficitError as exc:
        raise http_error(exc) from exc


@router.post("/deficits", summary="Enregistrer l'origine d'un deficit fiscal")
def enregistrer_deficit_route(
    payload: DeficitCreateRequest,
    request: Request,
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*MUTATION_ROLES)),
) -> dict:
    try:
        deficit = enregistrer_deficit(
            db,
            company,
            payload.annee_origine,
            payload.montant_origine,
            fraction_amortissements=payload.fraction_amortissements,
            justificatif=payload.justificatif,
            user_id=user.id,
            ip_address=get_client_ip(request),
            commit=False,
        )
        db.commit()
    except (DeficitError, DeficitIntrouvable) as exc:
        db.rollback()
        raise http_error(exc) from exc
    return deficit


@router.post("/deficits/imputer", summary="Imputer le report deficitaire sur un exercice")
def imputer_deficits_route(
    payload: DeficitImputationRequest,
    request: Request,
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*MUTATION_ROLES)),
) -> dict:
    """Imputation FIFO (`montant`) ou explicite (`allocations`) ; `simulation` n'ecrit rien.

    **C02** : le plafond d'imputation n'est jamais fourni par le client — il est
    reconstitue cote serveur par le calcul fiscal du dossier. Une imputation
    **definitive** exige en outre la reference de la piece qui l'autorise
    (liasse, declaration deposee, avis de verification).
    """
    if not payload.simulation and len((payload.reference or "").strip()) < LONGUEUR_REFERENCE_MIN:
        raise http_error(
            DeficitError(
                "Une imputation definitive exige la reference de la piece qui l'autorise "
                "(liasse, declaration deposee, avis de verification) : la simulation reste "
                "possible sans reference."
            )
        )
    allocations = (
        [item.model_dump() for item in payload.allocations]
        if payload.allocations is not None
        else None
    )
    try:
        resultat = imputer_deficits(
            db,
            company,
            payload.annee,
            payload.montant,
            allocations=allocations,
            reference=payload.reference,
            user_id=user.id,
            simulation=payload.simulation,
            ip_address=get_client_ip(request),
            commit=False,
        )
        if payload.simulation:
            db.rollback()  # une simulation ne laisse aucune trace
        else:
            db.commit()
    except (DeficitError, DeficitIntrouvable) as exc:
        db.rollback()
        raise http_error(exc) from exc
    return resultat


@router.post("/deficits/{deficit_id}/verrouiller", summary="Verrouiller une origine de deficit")
def verrouiller_deficit_route(
    deficit_id: int,
    payload: DeficitVerrouillageRequest,
    request: Request,
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*MUTATION_ROLES)),
) -> dict:
    try:
        resultat = verrouiller_deficit(
            db,
            company,
            deficit_id,
            motif=payload.justificatif,
            user_id=user.id,
            ip_address=get_client_ip(request),
            commit=False,
        )
        db.commit()
    except (DeficitError, DeficitIntrouvable) as exc:
        db.rollback()
        raise http_error(exc) from exc
    return resultat
