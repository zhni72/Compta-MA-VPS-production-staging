"""TVA : regime declaratif, declaration periodique, echeances.

Bareme 2026 : uniquement 20 % (normal) et 10 % (reduit). Regime mensuel si le
chiffre d'affaires est >= 1 000 000 MAD, trimestriel en dessous ; echeances
CGI 2026 art. 110/111 (teledeclaration : avant l'expiration du mois suivant ;
classique : avant le 20), teledeclaration obligatoire art. 155.

Source unique des periodes declaratives : `current_vat_period` (utilisee par le
tableau de bord, la declaration, le releve EDI et les exports). Aucun ecran ne
recalcule une periode de son cote (LAC-DEMO-04, ANO-DEMO-001/002).
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.rates_ma import VAT_DECLARATION_THRESHOLD, money
from app.models import (
    INVOICE_STATUS_CANCELLED,
    INVOICE_STATUS_DRAFT,
    Invoice,
    InvoiceLine,
)
from app.services.accounting import AccountingError
from app.services.reporting import movements

VAT_COLLECTED_PREFIX = "4455"
VAT_DEDUCTIBLE_PREFIX = "3455"

# Modes de depot de la declaration TVA (R01) : la teledeclaration SIMPL-TVA
# est obligatoire (CGI art. 155, generalisation a toutes les entreprises
# depuis 2017) ; la declaration classique (papier) est residuelle.
VAT_MODE_TELEDECLARATION = "teledeclaration"
VAT_MODE_CLASSIQUE = "classique"
VAT_MODES = (VAT_MODE_TELEDECLARATION, VAT_MODE_CLASSIQUE)

# Jour du mois suivant la periode pour la declaration CLASSIQUE (papier) :
# regle historique conservee pour ce seul mode. Elle ne determine PLUS
# l'echeance SIMPL-TVA (correction R01 : la teledeclaration suit les
# articles 110/111, voir `vat_deadline`).
VAT_CLASSIC_FILING_DAY = 20

VAT_REGIME_MENSUEL = "mensuel"
VAT_REGIME_TRIMESTRIEL = "trimestriel"
VAT_REGIMES = (VAT_REGIME_MENSUEL, VAT_REGIME_TRIMESTRIEL)

# Sources des echeances TVA par exercice (R01). Edition de reference : CGI
# 2026 (loi de finances n° 50-25 ; art. 110 mensuel, art. 111 trimestriel,
# art. 155 teledeclaration obligatoire). L'art. 169 n'ayant pu etre verifie
# sur source accessible, aucune regle ne lui est rattachee ; aucune
# prorogation (week-end, ferie) n'est codee, faute de texte confirmatif.
SOURCES_ECHEANCES_TVA: dict[int, list[dict[str, str]]] = {
    2025: [
        {
            "element": "TVA mensuelle - teledeclaration et telepaiement",
            "valeur": "avant l'expiration du mois suivant le mois declare",
            "base": "mois civil declare (regime mensuel)",
            "source": "CGI art. 110 (par continuite de la regle 2026)",
            "statut": "documente (a confirmer sur l'edition CGI 2025)",
        },
        {
            "element": "TVA trimestrielle - teledeclaration et telepaiement",
            "valeur": "avant l'expiration du premier mois suivant le trimestre",
            "base": "trimestre civil declare (regime trimestriel)",
            "source": "CGI art. 111 (par continuite de la regle 2026)",
            "statut": "documente (a confirmer sur l'edition CGI 2025)",
        },
    ],
    2026: [
        {
            "element": "TVA mensuelle - teledeclaration et telepaiement",
            "valeur": "avant l'expiration du mois suivant le mois declare",
            "base": "mois civil declare (regime mensuel)",
            "source": "CGI 2026 art. 110 ; teledeclaration obligatoire art. 155",
            "statut": "documente",
        },
        {
            "element": "TVA trimestrielle - teledeclaration et telepaiement",
            "valeur": "avant l'expiration du premier mois suivant le trimestre",
            "base": "trimestre civil declare (regime trimestriel)",
            "source": "CGI 2026 art. 111 ; teledeclaration obligatoire art. 155",
            "statut": "documente",
        },
        {
            "element": "TVA - declaration classique (papier, residuelle)",
            "valeur": "avant le 20 du mois suivant la periode",
            "base": "mois ou trimestre declare",
            "source": "regle historique papier (pratique documentee) ; "
            "residuelle depuis la generalisation art. 155 (2017)",
            "statut": "documente (a confirmer)",
        },
    ],
}


def sources_echeance_tva(exercice: int) -> list[dict[str, str]]:
    """Sources documentees des echeances TVA d'un exercice ([] si inconnu)."""
    return SOURCES_ECHEANCES_TVA.get(int(exercice), [])


def suggested_vat_regime(ca_annuel: Decimal | int | float | str) -> str:
    """Regime de declaration TVA selon le chiffre d'affaires annuel."""
    return (
        "mensuel"
        if Decimal(str(ca_annuel)) >= VAT_DECLARATION_THRESHOLD
        else "trimestriel"
    )


def _end_of_month(year: int, month: int) -> date:
    return (
        date(year, 12, 31)
        if month == 12
        else date(year, month + 1, 1) - timedelta(days=1)
    )


def period_bounds(
    year: int, month: int | None = None, quarter: int | None = None
) -> tuple[date, date]:
    """Bornes de la periode declarative (mois en regime mensuel, sinon trimestre)."""
    if month:
        return date(year, month, 1), _end_of_month(year, month)
    if quarter:
        if quarter not in (1, 2, 3, 4):
            raise AccountingError("Trimestre invalide (1 a 4)")
        start_month = 3 * (quarter - 1) + 1
        return date(year, start_month, 1), _end_of_month(year, start_month + 2)
    raise AccountingError("Precisez le mois (regime mensuel) ou le trimestre")


def vat_deadline(date_to: date, *, mode: str = VAT_MODE_TELEDECLARATION) -> date:
    """Echeance legale de la periode declaree (fin `date_to`), selon le mode.

    - Teledeclaration SIMPL-TVA (defaut, obligatoire - CGI art. 155) : depot
      et telepaiement **avant l'expiration du mois suivant** la periode -
      art. 110 (mensuel) et art. 111 (trimestriel), CGI 2026 : l'echeance est
      le **dernier jour du mois suivant** la fin de periode (fevrier et
      bissextiles traites) ;
    - Declaration classique (papier, residuelle) : avant le 20 du mois
      suivant (`VAT_CLASSIC_FILING_DAY`).

    Correction R01 d'une assertion anterieure erronee : le "20" ne regit
    pas la teledeclaration SIMPL-TVA ; il ne s'applique qu'au mode classique.

    Source : CGI 2026 art. 110 (mensuel) et 111 (trimestriel) ;
    teledeclaration obligatoire art. 155. Le jour d'exigibilite n'est code
    en dur pour aucun mode : fin de mois calculee, ou `VAT_CLASSIC_FILING_DAY`
    pour le mode classique.
    """
    if mode not in VAT_MODES:
        raise AccountingError(
            f"Mode de depot invalide : {mode!r} "
            f"(attendu : {', '.join(VAT_MODES)})"
        )
    if mode == VAT_MODE_CLASSIQUE:
        if date_to.month == 12:
            return date(date_to.year + 1, 1, VAT_CLASSIC_FILING_DAY)
        return date(date_to.year, date_to.month + 1, VAT_CLASSIC_FILING_DAY)
    if date_to.month == 12:
        return date(date_to.year + 1, 1, 31)
    return _end_of_month(date_to.year, date_to.month + 1)


def current_vat_period(
    vat_regime: str | None, year: int, today: date | None = None
) -> tuple[date, date, str, str, str]:
    """Periode declarative en cours selon le regime de la societe.

    Source unique utilisee par le tableau de bord, la declaration TVA, le
    releve des deductions et les exports EDI (ANO-DEMO-001) : un dossier au
    regime mensuel suit des periodes mensuelles, un dossier trimestriel des
    periodes trimestrielles - aucun agregat analytique ne s'y substitue.

    Retourne (debut, fin, libelle, month, quarter) : `month`/`quarter`
    renseignent le selecteur de periode des ecrans (l'autre reste vide).
    """
    jour = today or date.today()
    regime = (vat_regime or "").strip().lower()
    if regime not in VAT_REGIMES:
        regime = VAT_REGIME_TRIMESTRIEL
    if regime == VAT_REGIME_MENSUEL:
        mois = min(max(jour.month, 1), 12)
        debut, fin = period_bounds(year, month=mois)
        return debut, fin, f"mois {mois:02d}/{year}", str(mois), ""
    trimestre = (jour.month - 1) // 3 + 1
    debut, fin = period_bounds(year, quarter=trimestre)
    return debut, fin, f"T{trimestre} {year}", "", str(trimestre)


# Statuts d'echeance TVA affiches au tableau de bord. La classification est
# explicite (et non deduite d'un simple booleen) pour eviter toute ambiguite :
# une echeance deja passee n'est jamais presentee comme « a venir ».
STATUT_ECHEANCE_DECLAREE = "declaree"
STATUT_ECHEANCE_EN_RETARD = "en_retard"
STATUT_ECHEANCE_AUJOURDHUI = "aujourd_hui"
STATUT_ECHEANCE_A_VENIR = "a_venir"
STATUTS_ECHEANCE_TVA: dict[str, str] = {
    STATUT_ECHEANCE_DECLAREE: "Declaree",
    STATUT_ECHEANCE_EN_RETARD: "En retard",
    STATUT_ECHEANCE_AUJOURDHUI: "A deposer aujourd'hui",
    STATUT_ECHEANCE_A_VENIR: "A venir",
}


def statut_echeance_tva(echeance: date, jour: date, declaree: bool) -> str:
    """Statut d'une echeance TVA au regard de la date de reference.

    * ``declaree`` : la periode est deja declaree (soumise ou acceptee) ;
    * ``en_retard`` : l'echeance est passee et la declaration manque ;
    * ``aujourd_hui`` : l'echeance tombe le jour de reference ;
    * ``a_venir`` : l'echeance n'est pas atteinte.
    """
    if declaree:
        return STATUT_ECHEANCE_DECLAREE
    if echeance < jour:
        return STATUT_ECHEANCE_EN_RETARD
    if echeance == jour:
        return STATUT_ECHEANCE_AUJOURDHUI
    return STATUT_ECHEANCE_A_VENIR


def libelle_statut_echeance_tva(statut: str) -> str:
    """Libelle francais du statut d'echeance (inchange si statut inconnu)."""
    return STATUTS_ECHEANCE_TVA.get(statut, statut)


def prochaine_echeance_tva(
    db: Session, company_id: int, vat_regime: str | None, year: int,
    today: date | None = None, *, mode: str = VAT_MODE_TELEDECLARATION,
) -> dict:
    """Prochaine echeance TVA : premiere periode non declaree, sinon en cours.

    Tient compte des obligations deja declarees (`tax_declarations`, type TVA,
    statuts « soumise » / « acceptee ») : une periode declaree n'est plus due.
    Sans declaration enregistree, l'echeance est celle de la periode en cours.
    La plus ancienne periode non declaree est retournee en premier (une
    echeance passee signale un retard : `en_retard`). L'echeance suit le mode
    de depot (`teledeclaration` par defaut, voir `vat_deadline`, R01).

    Le dictionnaire porte aussi une **classification explicite** de l'echeance
    (`statut` = `declaree` / `en_retard` / `aujourd_hui` / `a_venir`, avec son
    libelle francais) : le tableau de bord n'a plus a deduire l'etat du seul
    booleen `en_retard`.
    """
    from app.models.declaration import (
        DECLARATION_ACCEPTEE,
        DECLARATION_SOUMISE,
        DECLARATION_TVA,
        TaxDeclaration,
    )

    jour = today or date.today()
    regime = (vat_regime or "").strip().lower()
    if regime not in VAT_REGIMES:
        regime = VAT_REGIME_TRIMESTRIEL
    declarees = {
        row[0]
        for row in db.execute(
            select(TaxDeclaration.periode).where(
                TaxDeclaration.company_id == company_id,
                TaxDeclaration.type == DECLARATION_TVA,
                TaxDeclaration.statut.in_(
                    (DECLARATION_SOUMISE, DECLARATION_ACCEPTEE)
                ),
            )
        ).all()
    }
    periodes: list[tuple[str, date, date]] = []
    if regime == VAT_REGIME_MENSUEL:
        for mois in range(1, 13):
            debut, fin = period_bounds(year, month=mois)
            periodes.append((f"{year}-{mois:02d}", debut, fin))
    else:
        for trimestre in range(1, 5):
            debut, fin = period_bounds(year, quarter=trimestre)
            periodes.append((f"{year}-T{trimestre}", debut, fin))
    for cle, debut, fin in periodes:
        if cle in declarees:
            continue
        echeance = vat_deadline(fin, mode=mode)
        en_retard = echeance < jour
        statut = statut_echeance_tva(echeance, jour, declaree=False)
        return {
            "periode": cle,
            "debut": debut,
            "fin": fin,
            "echeance": echeance,
            "mode": mode,
            "declaree": False,
            "en_retard": en_retard,
            "statut": statut,
            "libelle_statut": libelle_statut_echeance_tva(statut),
        }
    debut, fin, _libelle, _mois, _trimestre = current_vat_period(
        regime, year, today=jour
    )
    echeance_courante = vat_deadline(fin, mode=mode)
    statut_courant = statut_echeance_tva(echeance_courante, jour, declaree=True)
    return {
        "periode": f"{year}-{jour.month:02d}" if regime == VAT_REGIME_MENSUEL
        else f"{year}-T{(jour.month - 1) // 3 + 1}",
        "debut": debut,
        "fin": fin,
        "echeance": echeance_courante,
        "mode": mode,
        "declaree": True,
        "en_retard": False,
        "statut": statut_courant,
        "libelle_statut": libelle_statut_echeance_tva(statut_courant),
    }


def vat_return(
    db: Session, company_id: int, date_from: date, date_to: date,
    *, mode: str = VAT_MODE_TELEDECLARATION,
) -> dict:
    """Declaration de TVA d'une periode : collectee, deductible, net, credit.

    L'echeance suit le mode de depot (`teledeclaration` par defaut,
    obligatoire - CGI art. 155 ; voir `vat_deadline`, R01).
    """
    rows = movements(db, company_id, date_from, date_to)
    collectee = money(
        sum(
            (-r["solde"] for r in rows if r["account_number"].startswith(VAT_COLLECTED_PREFIX)),
            Decimal("0"),
        )
    )
    deductible = money(
        sum(
            (r["solde"] for r in rows if r["account_number"].startswith(VAT_DEDUCTIBLE_PREFIX)),
            Decimal("0"),
        )
    )
    nette = money(collectee - deductible)
    return {
        "company_id": company_id,
        "statut_reglementaire": "HOLD", "depot_autorise": False,
        "nature": "mouvements_comptables_non_declaratifs",
        "date_from": date_from,
        "date_to": date_to,
        "tva_collectee": collectee,
        "tva_deductible": deductible,
        "tva_nette": nette,
        "solde_comptable_positif": max(nette, money(0)),
        "tva_a_payer": None,
        "solde_comptable_negatif_absolu": max(-nette, money(0)),
        "credit_tva_a_reporter": None,
        "montant_a_declarer": None,
        "echeance": vat_deadline(date_to, mode=mode),
        "mode_depot": mode,
        "detail": [
            r
            for r in rows
            if r["account_number"].startswith((VAT_COLLECTED_PREFIX, VAT_DEDUCTIBLE_PREFIX))
        ],
    }


def vat_summary_by_rate(
    db: Session,
    company_id: int,
    date_from: date,
    date_to: date,
    invoice_type: str | None = None,
) -> list[dict]:
    """Recapitulatif par taux de TVA (base, TVA, TTC) sur une periode.

    `invoice_type` :
      - "vente" : TVA collectee (a declarer) ;
      - "achat" : TVA deductible (releve des deductions) ;
      - None : agrege les deux (controle interne uniquement).

    Le filtrage par type est indispensable : agreger ventes et achats fausse
    toute lecture de la declaration (defaut corrige).
    """
    stmt = (
        select(
            InvoiceLine.vat_rate,
            func.sum(InvoiceLine.line_ht),
            func.sum(InvoiceLine.line_vat),
        )
        .join(Invoice, Invoice.id == InvoiceLine.invoice_id)
        .where(
            Invoice.company_id == company_id,
            Invoice.status.notin_(
                (INVOICE_STATUS_DRAFT, INVOICE_STATUS_CANCELLED)
            ),
            Invoice.invoice_date >= date_from,
            Invoice.invoice_date <= date_to,
        )
        .group_by(InvoiceLine.vat_rate)
        .order_by(InvoiceLine.vat_rate)
    )
    if invoice_type:
        stmt = stmt.where(Invoice.invoice_type == invoice_type)
    return [
        {
            "vat_rate": rate,
            "base_ht": money(base or 0),
            "tva": money(tva or 0),
            "ttc": money((base or 0) + (tva or 0)),
        }
        for rate, base, tva in db.execute(stmt).all()
    ]


# ---------------------------------------------------------------------------
# D06-B — coherence ventilation par taux (factures) / grand livre (4455-3455)
# ---------------------------------------------------------------------------
# **Constat (D06-B)** : l'ecran de TVA juxtaposait deux sources de montants sans
# les confronter :
#   - les **totaux declares**, lus au grand livre (comptes 4455 collectee et
#     3455 deductible) — ils englobent *toutes* les ecritures : factures,
#     encaissements, OD de regularisation, a-nouveaux ;
#   - la **ventilation par taux**, lue uniquement sur les **factures** validees.
# Une periode alimentee par des ecritures manuelles (sans facture) affichait donc
# une ventilation vide *et* des totaux non nuls : le lecteur pouvait croire a une
# ventilation a zero. Le present controle rend l'ecart **explicite** ; il ne
# modifie aucune donnee et ne bloque aucune declaration (lecture seule).
ECART_VENTILATION_TOLERANCE = Decimal("0.01")

SOURCE_DECLARATION_GRAND_LIVRE = "grand_livre"
SOURCE_VENTILATION_FACTURES = "factures_validees"


def coherence_ventilation_tva(
    db: Session,
    company_id: int,
    date_from: date,
    date_to: date,
    *,
    declaration: dict | None = None,
) -> dict:
    """Ecart entre ventilation par taux (factures) et declaration (grand livre).

    La lecture comptable est celle du **grand livre** : la ventilation par
    taux n'est qu'une lecture de detail des factures validees. Toute difference
    est restituee ligne a ligne (`ecarts`) avec un message explicite, afin qu'un
    ecart ne puisse plus etre confondu avec une absence de TVA.
    """
    etat = declaration or vat_return(db, company_id, date_from, date_to)
    ventes = vat_summary_by_rate(db, company_id, date_from, date_to, invoice_type="vente")
    achats = vat_summary_by_rate(db, company_id, date_from, date_to, invoice_type="achat")
    tva_ventes = money(sum((ligne["tva"] for ligne in ventes), Decimal("0")))
    tva_achats = money(sum((ligne["tva"] for ligne in achats), Decimal("0")))

    def _bloc(libelle: str, grand_livre: Decimal, factures: Decimal) -> dict:
        ecart = money(grand_livre - factures)
        return {
            "libelle": libelle,
            "grand_livre": money(grand_livre),
            "factures": money(factures),
            "ecart": ecart,
            "coherent": abs(ecart) <= ECART_VENTILATION_TOLERANCE,
        }

    blocs = [
        _bloc("TVA collectee (4455)", etat["tva_collectee"], tva_ventes),
        _bloc("TVA deductible (3455)", etat["tva_deductible"], tva_achats),
    ]
    ecarts = [bloc for bloc in blocs if not bloc["coherent"]]
    if ecarts:
        details = " ; ".join(
            f"{bloc['libelle']} : {bloc['ecart']} DH d'ecart" for bloc in ecarts
        )
        message = (
            "Ventilation par taux incomplete : " + details + ". "
            "Ecarts a rapprocher : ecritures manuelles, immobilisations, reglements, "
            "OD ou autres origines. Les totaux du grand livre ne prouvent pas "
            "l'exigibilite ni le droit a deduction fiscal."
        )
    else:
        message = (
            "Ventilation par taux : totaux egaux au grand livre. Cette egalite "
            "ne prouve ni l'origine de chaque ecriture ni la qualification fiscale."
        )
    return {
        "date_from": date_from,
        "date_to": date_to,
        "source_declaration": SOURCE_DECLARATION_GRAND_LIVRE,
        "source_ventilation": SOURCE_VENTILATION_FACTURES,
        "ventes": blocs[0],
        "achats": blocs[1],
        "coherent": not ecarts,
        "ecarts": ecarts,
        "message": message,
        "ventilation_disponible": bool(ventes or achats),
        "tolerance": ECART_VENTILATION_TOLERANCE,
    }
