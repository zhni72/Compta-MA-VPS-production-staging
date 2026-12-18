"""TVA : taux, regime declaratif, declaration periodique."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_company, get_current_user
from app.api.errors import http_error
from app.db.session import get_db
from app.models import Company, User, VatRate
from app.services.accounting import AccountingError
from app.services.vat_reconciliation import rapprochement_preparatoire, TVA_HOLD
from app.services.edi_tva import (
    BASE_PERIODE_DEFAUT,
    EdiTvaError,
    collect_rd_lines,
    limite_lignes,
    regime_code,
)
from app.services.pdf_documents import nom_fichier_pdf, pdf_bordereau_tva
from app.services.vat import (
    coherence_ventilation_tva,
    period_bounds,
    suggested_vat_regime,
    vat_return,
    vat_summary_by_rate,
)

router = APIRouter(prefix="/vat", tags=["TVA"])


def _resolve_period(
    year: int, month: int | None, quarter: int | None
) -> tuple[date, date]:
    try:
        return period_bounds(year, month=month, quarter=quarter)
    except AccountingError as exc:
        raise http_error(exc) from exc


@router.get("/rates", summary="Taux de TVA en vigueur (bareme 2026 : 20 % et 10 %)")
def list_rates(
    db: Session = Depends(get_db), _: User = Depends(get_current_user)
) -> list[dict]:
    rows = db.execute(select(VatRate).order_by(VatRate.rate.desc())).scalars()
    return [rate.as_dict() for rate in rows]


@router.get("/regime", summary="Regime declaratif suggere selon le chiffre d'affaires")
def regime(
    ca_annuel: float = Query(..., ge=0, description="Chiffre d'affaires annuel en MAD"),
    _: User = Depends(get_current_user),
) -> dict:
    suggested = suggested_vat_regime(ca_annuel)
    return {
        "ca_annuel": ca_annuel,
        "regime": suggested,
        # R01 : echeance de teledeclaration (CGI art. 110/111), centralisee
        # dans `services.vat` (le "20" ne vaut que pour le mode classique).
        "echeance": (
            "avant l'expiration du mois suivant le mois declare "
            "(teledeclaration, CGI art. 110)"
            if suggested == "mensuel"
            else "avant l'expiration du premier mois suivant le trimestre "
            "(teledeclaration, CGI art. 111)"
        ),
        "seuil_mensuel": 1000000,
    }


@router.get("/return", summary="État comptable TVA et rapprochement préparatoire (non déposable)")
def get_return(
    year: int = Query(..., ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12, description="Regime mensuel"),
    quarter: int | None = Query(default=None, ge=1, le=4, description="Regime trimestriel"),
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    if (month is None) == (quarter is None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Precisez le mois (regime mensuel) ou le trimestre (regime trimestriel)",
        )
    date_from, date_to = _resolve_period(year, month, quarter)
    result = vat_return(db, company.id, date_from, date_to)
    result["rapprochement"] = rapprochement_preparatoire(db, company, date_from, date_to)
    result["regime"] = company.vat_regime
    result["periode"] = (
        f"{month:02d}/{year}" if month else f"T{quarter} {year}"
    )
    return result


@router.get(
    "/summary-by-rate",
    summary="Récapitulatif par taux de TVA (ventes = collectée, achats = déductible)",
)
def get_summary_by_rate(
    year: int = Query(..., ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12),
    quarter: int | None = Query(default=None, ge=1, le=4),
    type: str | None = Query(
        default="vente",
        description="vente (TVA collectée), achat (TVA déductible) ou vide pour les deux",
    ),
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> list[dict]:
    date_from, date_to = _resolve_period(year, month, quarter)
    type_facture = type if type in ("vente", "achat") else None
    return vat_summary_by_rate(
        db, company.id, date_from, date_to, invoice_type=type_facture
    )


@router.get(
    "/coherence",
    summary="Ecart entre ventilation par taux (factures) et declaration (grand livre)",
)
def get_coherence(
    year: int = Query(..., ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12),
    quarter: int | None = Query(default=None, ge=1, le=4),
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    """Controle D06-B : totaux du grand livre vs ventilation par taux (lecture seule).

    La lecture comptable provient du grand livre ; tout ecart avec les
    factures validees est restitue avec un message explicite (ecritures sans
    facture : saisie manuelle, encaissement, OD, a-nouveaux).
    """
    date_from, date_to = _resolve_period(year, month, quarter)
    return coherence_ventilation_tva(db, company.id, date_from, date_to)


# ---------------------------------------------------------------------------
# Export EDI : releve des deductions de TVA (SIMPL-TVA / DGI)
# ---------------------------------------------------------------------------
@router.get(
    "/edi/check",
    summary="Controles prealables du releve des deductions (anomalies a corriger)",
)
def edi_check(
    year: int = Query(..., ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12),
    quarter: int | None = Query(default=None, ge=1, le=4),
    include_zero_vat: bool = Query(default=False),
    max_lignes: int | None = Query(
        default=None,
        ge=1,
        description="Limite de lignes du releve (<ord>) ; defaut : settings.max_rd_lines (127)",
    ),
    base_periode: str = Query(
        default=BASE_PERIODE_DEFAUT,
        description="paiement (hypothèse de contrôle) ou facture (contrôle comptable)",
    ),
    prorata: float = Query(
        default=1,
        gt=0,
        le=1,
        description="Hypothèse de contrôle : 1 = 100 %, pas un droit à déduction",
    ),
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    date_from, date_to = _resolve_period(year, month, quarter)
    regime = regime_code(company)
    try:
        collecte = collect_rd_lines(
            db,
            company,
            date_from,
            date_to,
            include_zero_vat=include_zero_vat,
            prorata=Decimal(str(prorata)),
            base_periode=base_periode,
        )
    except EdiTvaError as exc:
        raise http_error(exc) from exc
    return {
        "company_id": company.id,
        "date_from": date_from,
        "date_to": date_to,
        "regime": regime,
        "statut_reglementaire": "HOLD", "depot_autorise": False, "message": TVA_HOLD,
        "base_periode": collecte["base_periode"],
        "prorata": str(collecte["prorata"]),
        "limite_lignes": limite_lignes(max_lignes),
        "regime_libelle": "mensuel" if regime == 1 else "trimestriel",
        "identifiant_fiscal": company.fiscal_id,
        "lignes": [ligne.as_dict() for ligne in collecte["lignes"]],
        "exclues": collecte["exclues"],
        "anomalies": collecte["anomalies"],
        "totaux": collecte["totaux"],
    }


@router.get(
    "/edi/rd",
    summary="Export XML suspendu (LR02)",
    response_class=Response,
)
def edi_rd(
    year: int = Query(..., ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12),
    quarter: int | None = Query(default=None, ge=1, le=4),
    tx_unit: str = Query(default="percent", description="percent (20) ou ratio (0.20)"),
    include_zero_vat: bool = Query(default=False),
    max_lignes: int | None = Query(
        default=None,
        ge=1,
        description="Limite de lignes du releve (<ord>) ; defaut : settings.max_rd_lines (127)",
    ),
    inclure_prorata: bool = Query(
        default=False,
        description="Ajouter la balise <prorata> (absente du XSD officiel DGI)",
    ),
    blocage_anomalies: bool = Query(
        default=True,
        description="Refuser la generation si une anomalie bloquante est detectee",
    ),
    base_periode: str = Query(
        default=BASE_PERIODE_DEFAUT,
        description="paiement (hypothèse de contrôle) ou facture (contrôle comptable)",
    ),
    prorata: float = Query(
        default=1,
        gt=0,
        le=1,
        description="Hypothèse de contrôle : 1 = 100 %, pas un droit à déduction",
    ),
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> Response:
    raise http_error(EdiTvaError(TVA_HOLD))


@router.get(
    "/edi/bordereau",
    summary="Contrôle préparatoire TVA (PDF non déposable)",
    response_class=Response,
)
def edi_bordereau(
    year: int = Query(..., ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12),
    quarter: int | None = Query(default=None, ge=1, le=4),
    company: Company = Depends(get_current_company),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> Response:
    """PDF recapitulant exactement les totaux, exclusions et anomalies du XML."""
    try:
        pdf = pdf_bordereau_tva(db, company, year, month=month, quarter=quarter)
    except AccountingError as exc:
        raise http_error(exc) from exc
    nom = nom_fichier_pdf(
        "Bordereau_TVA", year, f"P{month or quarter or 0}", company.name
    )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{nom}"'},
    )
