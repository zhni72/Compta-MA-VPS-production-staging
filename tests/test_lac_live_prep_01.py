"""LAC-LIVE-PREP-01 — qualification du lot consolide (R01-B, R06-B, D06-B, UI01).

Chaque test verrouille une regle du lot :

- **R01-B** : le regime d'IS n'est **jamais devine** (defaut = droit commun) ;
  tout regime derogatoire ou l'historique 100 M DH exige un justificatif ecrit,
  trace dans l'audit ; un exercice verrouille n'est plus requalifiable.
- **R06-B** : registre des deficits fiscaux — origine justifiee, delai de quatre
  exercices (CGI art. 12), fraction amortissements reportable sans limite, FIFO,
  anti double saisie / double imputation, isolation par dossier, simulation.
- **D06-B** : la ventilation par taux de TVA ne masque plus un ecart avec le
  grand livre (la declaration opposable reste celle du grand livre).
- **UI01** : l'etat d'ouverture « a-nouveaux » est explicite (jamais « presente /
  absente »).
- **UI02** : feuille d'impression A4 portee par l'ecran de TVA seulement.
- **SEC01** : le perimetre du dossier n'est jamais franchi (services + API).
- **Migration** `f1a2b3c4d5e6` : additive, cycle upgrade / downgrade / upgrade.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.db import seed as seed_module
from app.db.seed import get_or_create_fiscal_year
from app.models import AuditLog, EntryLine, FiscalDeficitUsage
from app.models.fiscal import (
    REGIME_IS_CFC,
    REGIME_IS_FINANCIER,
    REGIME_IS_LABELS,
    REGIME_IS_STANDARD,
)
from app.services import closing as cloture
from app.services import fiscal_deficits as deficits
from app.services import fiscal_liasse as fiscal
from app.services.accounting import create_entry, get_journal
from app.services.fiscal_deficits import (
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
from app.services.vat import coherence_ventilation_tva, vat_return

ANNEE = 2026
JUSTIF = "Liasse fiscale de l'exercice deposee (copie certifiee)"
API = "/api"
CONNEXION = {"email": "admin@test.ma", "password": "MotDePasse123"}


# ---------------------------------------------------------------------------
# Outils communs
# ---------------------------------------------------------------------------
def _exercice(db, ctx, annee: int):
    """Exercice du dossier de test (cree a la demande)."""
    return get_or_create_fiscal_year(db, ctx["company"], annee)


def _ecriture(db, ctx, lignes: list[dict], *, jour: date, label: str, journal: str = "OD"):
    """Passe une ecriture validee (journal des operations diverses par defaut)."""
    exercice = get_or_create_fiscal_year(db, ctx["company"], jour.year)
    ecriture = create_entry(
        db,
        company_id=ctx["company"].id,
        fiscal_year=exercice,
        journal=get_journal(db, ctx["company"].id, journal),
        entry_date=jour,
        label=label,
        lines=lignes,
        validate=True,
    )
    db.commit()
    return ecriture


def _socle_benefice(db, ctx, *, ventes: str = "100000", achats: str = "20000"):
    """Exercice simple : ventes HT + TVA 20 % et achats, benefice de 80 000 DH."""
    _ecriture(
        db,
        ctx,
        [
            {"account_number": "3421", "debit": "120000", "label": "Client"},
            {"account_number": "7111", "credit": ventes, "label": "Ventes"},
            {"account_number": "4455", "credit": "20000", "label": "TVA collectee"},
        ],
        jour=date(ANNEE, 2, 10),
        label="Facture de vente",
        journal="VE",
    )
    _ecriture(
        db,
        ctx,
        [
            {"account_number": "6111", "debit": achats, "label": "Achats"},
            {"account_number": "4411", "credit": achats, "label": "Fournisseur"},
        ],
        jour=date(ANNEE, 3, 5),
        label="Facture d'achat",
        journal="AC",
    )


def _nombre(valeur) -> float:
    """Montant JSON (float ou chaine) compare en Decimal."""
    return float(Decimal(str(valeur)))


def _jeton(client, email: str) -> dict:
    """En-tetes Bearer d'un utilisateur (API sous /api).

    `client.request` n'est pas enveloppe par la simulation CSRF de `conftest`
    (le formulaire OAuth2 est transmis tel quel, comme un client API reel).
    """
    reponse = client.request(
        "POST",
        API + "/auth/token",
        data={"username": email, "password": "MotDePasse123"},
    )
    assert reponse.status_code == 200, reponse.text
    return {"Authorization": f"Bearer {reponse.json()['access_token']}"}


# ---------------------------------------------------------------------------
# R01-B — regime d'IS qualifie (jamais devine)
# ---------------------------------------------------------------------------
def test_regime_is_par_defaut_jamais_devine(db, ctx):
    """Sans qualification saisie : droit commun, signale comme non qualifie."""
    etat = etat_regime_is(db, ctx["company"], ANNEE)
    assert etat["regime"] == REGIME_IS_STANDARD
    assert etat["source"] == "defaut"
    assert etat["qualifie"] is False
    assert etat["particulier"] is False
    assert etat["taux"] is None  # aucun benefice fourni : aucun taux affiche
    assert etat["historique_100m"] is False

    calcul = fiscal.calculer_is(db, ctx["company"], ANNEE, detection_automatique=False)
    assert calcul["regime"] == REGIME_IS_STANDARD
    assert calcul["regime_source"] == "defaut"
    assert calcul["regime_qualifie"] is False


def test_regime_derogatoire_exige_un_justificatif_ecrit(db, ctx):
    """Un taux particulier ne s'applique qu'avec un justificatif ecrit et trace."""
    with pytest.raises(RegimeIsError, match="derogatoire"):
        qualifier_regime_is(
            db, ctx["company"], ANNEE, regime=REGIME_IS_FINANCIER, justificatif="BAM"
        )
    db.rollback()

    etat = qualifier_regime_is(
        db,
        ctx["company"],
        ANNEE,
        regime=REGIME_IS_FINANCIER,
        bnf_reference="800000",
        justificatif="Agrement BAM n° 12-2026 (etablissement de credit agree)",
        user_id=ctx["user"].id,
    )
    assert etat["qualifie"] is True
    assert etat["particulier"] is True
    assert etat["source"] == "registre"
    assert etat["regime_libelle"] == REGIME_IS_LABELS[REGIME_IS_FINANCIER]
    assert etat["taux"] == Decimal("0.40")  # bareme 2026 des etablissements de credit

    traces = (
        db.execute(select(AuditLog).where(AuditLog.action == "fiscal.regime_is.qualifie"))
        .scalars()
        .all()
    )
    assert [trace.company_id for trace in traces] == [ctx["company"].id]
    assert json.loads(traces[0].payload_json)["apres"]["regime"] == REGIME_IS_FINANCIER


def test_regime_inconnu_refuse(db, ctx):
    """Aucun code de regime hors registre n'est accepte."""
    with pytest.raises(RegimeIsError, match="inconnu"):
        qualifier_regime_is(
            db, ctx["company"], ANNEE, regime="exoneratoire_total", justificatif=JUSTIF
        )
    db.rollback()
    assert etat_regime_is(db, ctx["company"], ANNEE)["qualifie"] is False


def test_regime_exercice_verrouille_non_requalifiable(db, ctx):
    """Un exercice verrouille conserve sa qualification (liasse deposee)."""
    _exercice(db, ctx, 2025)
    qualifier_regime_is(db, ctx["company"], 2025, regime=REGIME_IS_STANDARD)
    exercice = _exercice(db, ctx, 2025)
    exercice.status = "locked"
    db.flush()

    with pytest.raises(RegimeIsError, match="verrouille"):
        qualifier_regime_is(
            db, ctx["company"], 2025, regime=REGIME_IS_CFC, justificatif=JUSTIF
        )
    db.rollback()
    assert etat_regime_is(db, ctx["company"], 2025)["regime"] == REGIME_IS_STANDARD


def test_historique_100m_signale_puis_qualifie(db, ctx):
    """Benefice >= 100 M DH : la qualification est exigee, jamais deduite."""
    etat = etat_regime_is(db, ctx["company"], ANNEE, bnf=Decimal("150000000"))
    assert etat["a_qualifier"] is True
    assert "247-XXXVII-A" in etat["motif_a_qualifier"]
    assert etat["taux"] == Decimal("0.35")  # taux des grandes entreprises 2026

    with pytest.raises(RegimeIsError, match="100 M DH"):
        qualifier_regime_is(
            db, ctx["company"], ANNEE, regime=REGIME_IS_STANDARD, historique_100m=True
        )
    db.rollback()

    etat = qualifier_regime_is(
        db,
        ctx["company"],
        ANNEE,
        regime=REGIME_IS_STANDARD,
        bnf_reference="150000000",
        historique_100m=True,
        justificatif="Benefice fiscal 2025 de 120 M DH (liasse deposee)",
    )
    assert etat["a_qualifier"] is False
    assert etat["historique_100m"] is True
    assert etat["taux"] == Decimal("0.35")


def test_calcul_is_utilise_le_regime_qualifie(db, ctx):
    """Le taux applique suit la qualification du registre, jamais le montant."""
    _socle_benefice(db, ctx)

    avant = fiscal.calculer_is(db, ctx["company"], ANNEE, detection_automatique=False)
    assert avant["resultat_avant_report"] == Decimal("80000.00")
    assert avant["is_theorique"] == Decimal("16000.00")  # 20 % (droit commun 2026)

    qualifier_regime_is(
        db,
        ctx["company"],
        ANNEE,
        regime=REGIME_IS_FINANCIER,
        bnf_reference="80000",
        justificatif="Agrement BAM n° 12-2026 (etablissement de credit agree)",
    )
    apres = fiscal.calculer_is(db, ctx["company"], ANNEE, detection_automatique=False)
    assert apres["regime"] == REGIME_IS_FINANCIER
    assert apres["regime_source"] == "registre"
    assert apres["regime_qualifie"] is True
    assert apres["is_theorique"] == Decimal("32000.00")  # 40 % (bareme 2026)


def test_controles_signalent_le_regime_a_qualifier(db, ctx):
    """Un benefice >= 100 M DH bloque la liasse tant que le regime n'est pas qualifie."""
    _ecriture(
        db,
        ctx,
        [
            {"account_number": "3421", "debit": "180000000", "label": "Client"},
            {"account_number": "7111", "credit": "150000000", "label": "Ventes"},
            {"account_number": "4455", "credit": "30000000", "label": "TVA collectee"},
        ],
        jour=date(ANNEE, 6, 30),
        label="Marche exceptionnel",
        journal="VE",
    )
    codes = {c["code"]: c for c in fiscal.controles_fiscaux(db, ctx["company"], ANNEE)}
    assert "fiscal.regime_is_a_qualifier" in codes
    assert codes["fiscal.regime_is_a_qualifier"]["niveau"] == "bloquant"

    qualifier_regime_is(
        db,
        ctx["company"],
        ANNEE,
        regime=REGIME_IS_STANDARD,
        bnf_reference="150000000",
        justificatif="Benefice fiscal 2025 de 120 M DH (liasse deposee)",
    )
    codes = {c["code"]: c for c in fiscal.controles_fiscaux(db, ctx["company"], ANNEE)}
    assert "fiscal.regime_is_a_qualifier" not in codes


# ---------------------------------------------------------------------------
# R06-B — registre des deficits fiscaux (CGI art. 12)
# ---------------------------------------------------------------------------
def test_deficit_sans_justificatif_refuse(db, ctx):
    """Un deficit n'est pas un solde libre : l'origine doit etre justifiee."""
    _exercice(db, ctx, 2024)
    with pytest.raises(DeficitError, match="justificatif"):
        enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif="perdu")
    db.rollback()
    assert etat_registre(db, ctx["company"].id, 2025)["nb_origines"] == 0


def test_delai_de_report_quatre_exercices(db, ctx):
    """Le deficit 2021 s'impute jusqu'en 2025 ; la part ordinaire perime en 2026."""
    for annee in (2021, 2025, 2026):
        _exercice(db, ctx, annee)
    origine = enregistrer_deficit(db, ctx["company"], 2021, "100000", justificatif=JUSTIF)
    assert origine["premier_exercice_imputation"] == 2022
    assert origine["dernier_exercice_imputation"] == 2025

    etat_2025 = etat_registre(db, ctx["company"].id, 2025)
    assert etat_2025["origines"][0]["statut"] == "disponible"
    assert etat_2025["disponible_total"] == Decimal("100000.00")
    assert etat_2025["expirees"] == []

    etat_2026 = etat_registre(db, ctx["company"].id, 2026)
    # C01 : `partiellement_expire` exige qu'une fraction amortissements subsiste.
    # Ici aucune fraction n'a ete declaree : la part ordinaire est perdue et plus
    # rien n'est imputable -> `epuise` (la perte reste exposee, jamais masquee).
    origine_2026 = etat_2026["origines"][0]
    assert origine_2026["statut"] == "epuise"
    assert origine_2026["imputable"] is False
    assert origine_2026["perte_ordinaire"] == Decimal("100000.00")
    assert etat_2026["disponible_total"] == Decimal("0.00")
    assert etat_2026["expirees"] == [
        {"annee_origine": 2021, "perte_ordinaire": Decimal("100000.00")}
    ]
    assert any("2021" in message for message in etat_2026["messages"])

    codes = {c["code"] for c in fiscal.controles_fiscaux(db, ctx["company"], 2026)}
    assert "fiscal.deficits_perimes" in codes  # information du contribuable


def test_imputation_fifo_plus_ancien_d_abord(db, ctx):
    """Le deficit le plus ancien s'impute en premier (seniorite)."""
    for annee in (2022, 2023, 2025):
        _exercice(db, ctx, annee)
    enregistrer_deficit(db, ctx["company"], 2022, "50000", justificatif=JUSTIF)
    enregistrer_deficit(db, ctx["company"], 2023, "30000", justificatif=JUSTIF)

    resultat = imputer_deficits(db, ctx["company"], 2025, "60000")
    assert resultat["statut"] == "impute"
    assert resultat["total_impute"] == Decimal("60000.00")
    assert resultat["solde_non_impute"] == Decimal("0.00")
    ordre = [(a["annee_origine"], a["montant"]) for a in resultat["allocations"]]
    assert ordre == [(2022, Decimal("50000.00")), (2023, Decimal("10000.00"))]
    assert resultat["registre"]["disponible_total"] == Decimal("20000.00")


def test_fraction_amortissements_reportable_sans_limite(db, ctx):
    """La fraction amortissements echappe au delai de quatre exercices."""
    for annee in (2020, 2026):
        _exercice(db, ctx, annee)
    enregistrer_deficit(
        db,
        ctx["company"],
        2020,
        "80000",
        fraction_amortissements="30000",
        justificatif="Amortissements reglementaires differes (CGI art. 12)",
    )
    origine = etat_registre(db, ctx["company"].id, 2026)["origines"][0]
    assert origine["part_ordinaire"] == Decimal("50000.00")
    assert origine["statut"] == "partiellement_expire"
    assert origine["disponible"] == Decimal("30000.00")
    assert origine["perte_ordinaire"] == Decimal("50000.00")

    resultat = imputer_deficits(db, ctx["company"], 2026, "30000")
    assert resultat["statut"] == "impute"
    assert resultat["total_impute"] == Decimal("30000.00")
    assert resultat["registre"]["disponible_total"] == Decimal("0.00")


def test_imputation_limitee_au_benefice(db, ctx):
    """Un deficit ne cree jamais une perte : l'imputation est bornee au benefice."""
    for annee in (2024, 2025):
        _exercice(db, ctx, annee)
    enregistrer_deficit(db, ctx["company"], 2024, "100000", justificatif=JUSTIF)

    with pytest.raises(DeficitError, match="benefice"):
        imputer_deficits(db, ctx["company"], 2025, "60000", resultat_avant_report="40000")
    db.rollback()

    simulation = imputer_deficits(
        db, ctx["company"], 2025, "40000", resultat_avant_report="40000", simulation=True
    )
    assert simulation["statut"] == "simule"
    assert simulation["total_impute"] == Decimal("40000.00")

    # La simulation n'ecrit rien : le registre reste intact.
    registre = etat_registre(db, ctx["company"].id, 2025)
    assert registre["total_consomme"] == Decimal("0.00")
    assert registre["origines"][0]["imputations"] == []


def test_origine_unique_par_exercice(db, ctx):
    """Une double saisie du meme exercice est refusee (idempotence de l'origine)."""
    _exercice(db, ctx, 2024)
    enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)
    with pytest.raises(DeficitError, match="deja enregistre"):
        enregistrer_deficit(db, ctx["company"], 2024, "20000", justificatif=JUSTIF)
    db.rollback()
    assert etat_registre(db, ctx["company"].id, 2024)["nb_origines"] == 1


def test_deficit_non_imputable_sur_son_exercice_d_origine(db, ctx):
    """Un deficit ne s'impute jamais sur son exercice d'origine ni avant."""
    for annee in (2024, 2025):
        _exercice(db, ctx, annee)
    origine = enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)

    # Repartition automatique : aucune origine imputable, rien n'est ecrit.
    auto = imputer_deficits(db, ctx["company"], 2024, "5000")
    assert auto["statut"] == "aucun_deficit"
    assert auto["total_impute"] == Decimal("0.00")

    # Allocation explicite : refus motive (report sur les exercices suivants).
    with pytest.raises(DeficitError, match="exercices suivants"):
        imputer_deficits(
            db,
            ctx["company"],
            2024,
            allocations=[{"deficit_id": origine["id"], "montant": "5000"}],
        )
    db.rollback()


def test_imputation_double_refusee_puis_idempotente(db, ctx):
    """Une origine ne s'impute qu'une fois par exercice (aucune ecriture double)."""
    for annee in (2024, 2025):
        _exercice(db, ctx, annee)
    origine = enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)

    premier = imputer_deficits(db, ctx["company"], 2025, "4000")
    assert premier["statut"] == "impute"

    with pytest.raises(DeficitError, match="apparait deux fois"):
        imputer_deficits(
            db,
            ctx["company"],
            2025,
            allocations=[
                {"deficit_id": origine["id"], "montant": "1000"},
                {"deficit_id": origine["id"], "montant": "1000"},
            ],
        )
    db.rollback()

    second = imputer_deficits(db, ctx["company"], 2025, "4000")
    assert second["statut"] == "deja_impute"
    assert second["total_impute"] == Decimal("0.00")
    nb_usages = db.execute(
        select(func.count())
        .select_from(FiscalDeficitUsage)
        .where(FiscalDeficitUsage.company_id == ctx["company"].id)
    ).scalar_one()
    assert nb_usages == 1  # une seule imputation reellement ecrite


def test_depassement_du_disponible_refuse(db, ctx):
    """Une allocation superieure au disponible est refusee, sans ecriture partielle."""
    for annee in (2024, 2025):
        _exercice(db, ctx, annee)
    origine = enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)

    with pytest.raises(DeficitError, match="ne dispose que"):
        imputer_deficits(
            db,
            ctx["company"],
            2025,
            allocations=[{"deficit_id": origine["id"], "montant": "12000"}],
        )
    db.rollback()
    assert etat_registre(db, ctx["company"].id, 2025)["total_consomme"] == Decimal("0.00")


def test_deficit_verrouille_non_imputable(db, ctx):
    """Un deficit verrouille est fige : plus aucune imputation."""
    for annee in (2024, 2025):
        _exercice(db, ctx, annee)
    origine = enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)
    verrou = verrouiller_deficit(
        db, ctx["company"], origine["id"], motif="Liasse 2024 deposee (recu DGI)"
    )
    assert verrou["statut"] == "verrouille"
    assert etat_registre(db, ctx["company"].id, 2025)["verrouillees"] == [2024]

    with pytest.raises(DeficitError, match="verrouille"):
        imputer_deficits(
            db,
            ctx["company"],
            2025,
            allocations=[{"deficit_id": origine["id"], "montant": "5000"}],
        )
    db.rollback()


def test_imputation_interdite_sur_exercice_verrouille(db, ctx):
    """Exercice verrouille : l'imputation est refusee (liasse deja deposee)."""
    for annee in (2024, 2025):
        _exercice(db, ctx, annee)
    enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)
    exercice = _exercice(db, ctx, 2025)
    exercice.status = "locked"
    db.commit()

    with pytest.raises(DeficitError, match="verrouille"):
        imputer_deficits(db, ctx["company"], 2025, "5000")
    db.rollback()

    simulation = imputer_deficits(db, ctx["company"], 2025, "5000", simulation=True)
    assert simulation["statut"] == "simule"


# ---------------------------------------------------------------------------
# R06-B non-regression : une saisie explicite a zero reste qualifiee
# ---------------------------------------------------------------------------
def test_report_deficitaire_zero_explicite_n_est_pas_signale(db, ctx):
    """Une saisie explicite de zero ne doit pas declencher de controle bloquant."""
    _socle_benefice(db, ctx)
    calcul = fiscal.calculer_is(db, ctx["company"], ANNEE, report_deficitaire="0")
    assert calcul["report_deficitaire_source"] == "saisie"
    assert calcul["report_deficitaire_qualifie"] is True
    assert calcul["report_deficitaire_utilise"] == Decimal("0.00")

    # Sans saisie, le montant vient du registre : qualifie par construction.
    auto = fiscal.calculer_is(db, ctx["company"], ANNEE)
    assert auto["report_deficitaire_source"] == "registre deficits"
    assert auto["report_deficitaire_qualifie"] is True


# ---------------------------------------------------------------------------
# SEC01 — isolation par dossier (services et API)
# ---------------------------------------------------------------------------
def _dossier_b(db, ctx):
    """Second dossier complet (societe + exercices) avec son propre administrateur."""
    autre = seed_module.create_company(
        db,
        "Dossier B SARL",
        year=ANNEE,
        ice="009999999000099",
        fiscal_id="9999999",
        rc="99999",
        address="1 rue du Dossier B",
        city="Rabat",
    )
    get_or_create_fiscal_year(db, autre, 2024)
    get_or_create_fiscal_year(db, autre, 2025)
    seed_module.create_user(
        db, "b@test.ma", "MotDePasse123", full_name="Admin B", roles=("ADMIN",), company=autre
    )
    db.commit()
    return autre


def test_service_deficits_ne_franchit_pas_le_dossier(db, ctx):
    """Une origine d'un autre dossier est introuvable, jamais imputable."""
    autre = _dossier_b(db, ctx)
    get_or_create_fiscal_year(db, ctx["company"], 2024)
    origine_a = enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)
    enregistrer_deficit(
        db, autre, 2024, "5000", justificatif="Deficit du dossier B (liasse deposee)"
    )

    assert etat_registre(db, autre.id, 2025)["nb_origines"] == 1
    assert etat_registre(db, autre.id, 2025)["total_origine"] == Decimal("5000.00")

    with pytest.raises(DeficitIntrouvable, match="dossier"):
        imputer_deficits(
            db,
            autre,
            2025,
            allocations=[{"deficit_id": origine_a["id"], "montant": "1000"}],
        )
    db.rollback()

    with pytest.raises(DeficitIntrouvable, match="dossier"):
        verrouiller_deficit(db, autre, origine_a["id"], motif="tentative inter-dossier")
    db.rollback()


def test_api_deficits_isoles_par_dossier(client, db, ctx, auth_headers):
    """Un dossier ne lit ni ne verrouille les deficits d'un autre dossier."""
    autre = _dossier_b(db, ctx)
    _exercice(db, ctx, 2024)
    deficit_a = enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)
    enregistrer_deficit(
        db, autre, 2024, "5000", justificatif="Deficit du dossier B (liasse deposee)"
    )
    entetes_b = _jeton(client, "b@test.ma")

    registre_b = client.get(API + "/fiscal/deficits/2025", headers=entetes_b)
    assert registre_b.status_code == 200, registre_b.text
    corps = registre_b.json()
    assert [origine["annee_origine"] for origine in corps["origines"]] == [2024]
    assert _nombre(corps["total_origine"]) == 5000.0

    refus = client.post(
        API + f"/fiscal/deficits/{deficit_a['id']}/verrouiller",
        json={"justificatif": "tentative inter-dossier"},
        headers=entetes_b,
    )
    assert refus.status_code == 404, refus.text
    assert "dossier" in refus.json()["detail"]

    # L'origine du dossier A est intacte.
    assert etat_registre(db, ctx["company"].id, 2025)["verrouillees"] == []


def test_api_regime_is_par_dossier(client, db, ctx, auth_headers):
    """La qualification du regime est propre a chaque dossier."""
    autre = _dossier_b(db, ctx)
    qualifier_regime_is(
        db,
        ctx["company"],
        ANNEE,
        regime=REGIME_IS_FINANCIER,
        justificatif="Agrement BAM n° 12-2026 (etablissement de credit agree)",
    )
    etat_b = etat_regime_is(db, autre, ANNEE)
    assert etat_b["regime"] == REGIME_IS_STANDARD
    assert etat_b["qualifie"] is False

    entetes_b = _jeton(client, "b@test.ma")
    reponse = client.get(API + f"/fiscal/regime/{ANNEE}", headers=entetes_b)
    assert reponse.status_code == 200, reponse.text
    assert reponse.json()["regime"] == REGIME_IS_STANDARD
    assert reponse.json()["qualifie"] is False


# ---------------------------------------------------------------------------
# D06-B — ventilation TVA : un ecart n'est jamais un zero silencieux
# ---------------------------------------------------------------------------
def _decembre_d06b(db, ctx):
    """Scenario D06-B : vente 12 500 HT / 2 500 TVA, achat 10 000 HT / 2 000 TVA."""
    _ecriture(
        db,
        ctx,
        [
            {"account_number": "3421", "debit": "15000", "label": "Client"},
            {"account_number": "7111", "credit": "12500", "label": "Ventes"},
            {"account_number": "4455", "credit": "2500", "label": "TVA collectee"},
        ],
        jour=date(ANNEE, 12, 5),
        label="Vente de decembre",
        journal="VE",
    )
    _ecriture(
        db,
        ctx,
        [
            {"account_number": "6111", "debit": "10000", "label": "Achats"},
            {"account_number": "3455", "debit": "2000", "label": "TVA deductible"},
            {"account_number": "4411", "credit": "12000", "label": "Fournisseur"},
        ],
        jour=date(ANNEE, 12, 12),
        label="Achat de decembre",
        journal="AC",
    )


def test_coherence_tva_ecart_explicite(db, ctx):
    """Grand livre non nul + aucune facture ventilee = ecart signale, pas un zero."""
    _decembre_d06b(db, ctx)
    declaration = vat_return(db, ctx["company"].id, date(ANNEE, 12, 1), date(ANNEE, 12, 31))
    assert declaration["tva_collectee"] == Decimal("2500.00")
    assert declaration["tva_deductible"] == Decimal("2000.00")
    assert declaration["tva_nette"] == Decimal("500.00")  # 2 500 - 2 000 (D06-B)

    coherence = coherence_ventilation_tva(
        db, ctx["company"].id, date(ANNEE, 12, 1), date(ANNEE, 12, 31), declaration=declaration
    )
    assert coherence["coherent"] is False
    assert coherence["ventilation_disponible"] is False
    assert len(coherence["ecarts"]) == 2
    assert coherence["ventes"]["grand_livre"] == Decimal("2500.00")
    assert coherence["ventes"]["factures"] == Decimal("0.00")
    assert coherence["ventes"]["ecart"] == Decimal("2500.00")
    assert coherence["achats"]["ecart"] == Decimal("2000.00")
    assert "Ventilation par taux incomplete" in coherence["message"]
    assert coherence["source_declaration"] == "grand_livre"


def test_api_coherence_tva(client, db, ctx, auth_headers):
    """L'ecart est expose par l'API (jamais confondu avec une absence de TVA)."""
    _decembre_d06b(db, ctx)
    reponse = client.get(API + "/vat/coherence?year=2026&month=12", headers=auth_headers)
    assert reponse.status_code == 200, reponse.text
    corps = reponse.json()
    assert corps["coherent"] is False
    assert len(corps["ecarts"]) == 2
    assert _nombre(corps["ventes"]["ecart"]) == 2500.0
    assert _nombre(corps["achats"]["ecart"]) == 2000.0


def test_ecran_tva_affiche_ecart_et_regle_a4(client, db, ctx):
    """UI02 : la feuille A4 et l'alerte d'ecart sont portees par l'ecran de TVA."""
    _decembre_d06b(db, ctx)
    client.post("/connexion", data=CONNEXION, follow_redirects=False)

    page = client.get("/tva?year=2026&month=12")
    assert page.status_code == 200, page.text[:200]
    assert "Ventilation par taux incomplète" in page.text
    assert "Écart (grand livre − factures)" in page.text
    # UI02 : format d'impression A4 declare sur cet ecran.
    assert "size: A4 portrait" in page.text
    assert "@media print" in page.text


def test_impression_a4_non_portee_par_les_autres_ecrans(client, db, ctx):
    """UI02 : aucune autre page ne redéfinit le format d'impression."""
    client.post("/connexion", data=CONNEXION, follow_redirects=False)
    page = client.get("/parametres/a-nouveaux?year=2026")
    assert page.status_code == 200
    assert "size: A4 portrait" not in page.text


# ---------------------------------------------------------------------------
# UI01 — etats d'ouverture : cinq situations mutuellement exclusives
# ---------------------------------------------------------------------------
def test_etat_a_nouveaux_premier_exercice(db, ctx):
    """UI01 : premier exercice du dossier — « non applicable », jamais « absente »."""
    etat = cloture.etat_a_nouveaux(db, ctx["company"], ANNEE)
    assert etat["code"] == cloture.ETAT_ANOUVEAUX_NON_APPLICABLE
    assert etat["libelle"] == "Non applicable (premier exercice)"
    assert etat["niveau"] == ""
    assert etat["bloquant"] is False
    assert etat["precedent"]["existe"] is False
    assert len(cloture.ETATS_ANOUVEAUX) == 5


def test_etat_a_nouveaux_attente_absente_equilibree_desequilibree(db, ctx):
    """UI01 : N-1 ouvert / clos sans ouverture / equilibree / desequilibree."""
    precedent = get_or_create_fiscal_year(db, ctx["company"], ANNEE - 1)
    db.commit()

    etat = cloture.etat_a_nouveaux(db, ctx["company"], ANNEE)
    assert etat["code"] == cloture.ETAT_ANOUVEAUX_EN_ATTENTE
    assert etat["libelle"] == "En attente de cloture de N-1"
    assert etat["niveau"] == "warning"
    assert etat["bloquant"] is False
    assert etat["precedent"] == {"year": ANNEE - 1, "existe": True, "statut": "open"}

    precedent.status = "closed"
    db.commit()
    etat = cloture.etat_a_nouveaux(db, ctx["company"], ANNEE)
    assert etat["code"] == cloture.ETAT_ANOUVEAUX_ABSENTE
    assert etat["libelle"] == "Absente"
    assert etat["niveau"] == "negative"
    assert etat["bloquant"] is False

    ouverture = create_entry(
        db,
        company_id=ctx["company"].id,
        fiscal_year=_exercice(db, ctx, ANNEE),
        journal=cloture.journal_a_nouveaux(db, ctx["company"].id),
        entry_date=date(ANNEE, 1, 1),
        label=f"A-nouveaux {ANNEE}",
        lines=[
            {"account_number": "3421", "debit": "5000", "label": "Clients"},
            {"account_number": "4411", "credit": "5000", "label": "Fournisseurs"},
        ],
        source=cloture.SOURCE_OUVERTURE,
        validate=True,
    )
    db.commit()
    etat = cloture.etat_a_nouveaux(db, ctx["company"], ANNEE)
    assert etat["code"] == cloture.ETAT_ANOUVEAUX_EQUILIBREE
    assert etat["niveau"] == "positive"
    assert etat["controle"]["existe"] is True
    assert etat["controle"]["equilibre"] is True

    # Ecriture d'ouverture desequilibree (alteration hors service) : bloquant.
    db.add(
        EntryLine(
            entry_id=ouverture.id,
            account_number="3421",
            debit=Decimal("100"),
            credit=Decimal("0"),
            label="Alteration hors service",
            position=99,
        )
    )
    db.commit()
    db.expire_all()
    etat = cloture.etat_a_nouveaux(db, ctx["company"], ANNEE)
    assert etat["code"] == cloture.ETAT_ANOUVEAUX_DESEQUILIBREE
    assert etat["niveau"] == "negative"
    assert etat["bloquant"] is True
    assert etat["controle"]["equilibre"] is False


def test_ecran_a_nouveaux_affiche_un_seul_etat(client, db, ctx):
    """UI01 : l'ecran affiche l'etat courant et aucun des autres libelles."""
    client.post("/connexion", data=CONNEXION, follow_redirects=False)

    etat = cloture.etat_a_nouveaux(db, ctx["company"], ANNEE)
    page = client.get("/parametres/a-nouveaux?year=2026")
    assert page.status_code == 200, page.text[:200]
    assert etat["libelle"] in page.text
    for code, libelle in cloture.ETATS_ANOUVEAUX_LABELS.items():
        if code == etat["code"] or libelle in etat["libelle"]:
            continue
        assert libelle not in page.text, libelle

    get_or_create_fiscal_year(db, ctx["company"], ANNEE - 1)
    db.commit()
    etat2 = cloture.etat_a_nouveaux(db, ctx["company"], ANNEE)
    assert etat2["code"] == cloture.ETAT_ANOUVEAUX_EN_ATTENTE
    page2 = client.get("/parametres/a-nouveaux?year=2026")
    assert page2.status_code == 200
    assert "En attente de cloture de N-1" in page2.text
    assert etat["libelle"] not in page2.text


# ---------------------------------------------------------------------------
# API fiscal — RBAC et refus explicites (les mutations engagent la declaration)
# ---------------------------------------------------------------------------
def test_api_lecteur_ne_qualifie_pas_et_n_enregistre_pas(client, db, ctx, auth_headers):
    """RBAC : un lecteur consulte mais ne qualifie ni n'enregistre aucun deficit."""
    seed_module.create_user(
        db,
        "lecteur@test.ma",
        "MotDePasse123",
        full_name="Lecteur",
        roles=("LECTEUR",),
        company=ctx["company"],
    )
    db.commit()
    entetes = _jeton(client, "lecteur@test.ma")

    assert client.get(API + f"/fiscal/regime/{ANNEE}", headers=entetes).status_code == 200
    assert client.get(API + "/fiscal/deficits/2025", headers=entetes).status_code == 200

    refus = client.post(
        API + f"/fiscal/regime/{ANNEE}/qualifier",
        json={"regime": REGIME_IS_FINANCIER, "justificatif": "Agrement BAM (test RBAC)"},
        headers=entetes,
    )
    assert refus.status_code == 403, refus.text
    assert "role" in refus.json()["detail"].lower()
    assert etat_regime_is(db, ctx["company"], ANNEE)["qualifie"] is False

    get_or_create_fiscal_year(db, ctx["company"], 2024)
    db.commit()
    refus = client.post(
        API + "/fiscal/deficits",
        json={"annee_origine": 2024, "montant_origine": "10000", "justificatif": JUSTIF},
        headers=entetes,
    )
    assert refus.status_code == 403, refus.text
    assert etat_registre(db, ctx["company"].id, 2025)["nb_origines"] == 0

    refus = client.post(
        API + "/fiscal/deficits/imputer",
        json={"annee": ANNEE, "montant": "1000"},
        headers=entetes,
    )
    assert refus.status_code == 403, refus.text


def test_api_cycle_regime_puis_deficits(client, db, ctx, auth_headers):
    """Cycle API complet : qualification justifiee, origine, simulation, imputation."""
    # Un regime derogatoire sans justificatif est refuse (422/400 explicite).
    refus = client.post(
        API + f"/fiscal/regime/{ANNEE}/qualifier",
        json={"regime": REGIME_IS_FINANCIER},
        headers=auth_headers,
    )
    assert refus.status_code in (400, 422), refus.text
    assert "justificatif" in refus.json()["detail"].lower()
    assert etat_regime_is(db, ctx["company"], ANNEE)["qualifie"] is False

    accord = client.post(
        API + f"/fiscal/regime/{ANNEE}/qualifier",
        json={
            "regime": REGIME_IS_FINANCIER,
            "bnf_reference": "80000",
            "justificatif": "Agrement BAM n° 12-2026 (etablissement de credit agree)",
        },
        headers=auth_headers,
    )
    assert accord.status_code == 200, accord.text
    assert accord.json()["regime"] == REGIME_IS_FINANCIER
    assert accord.json()["qualifie"] is True

    get_or_create_fiscal_year(db, ctx["company"], 2024)
    db.commit()
    creation = client.post(
        API + "/fiscal/deficits",
        json={"annee_origine": 2024, "montant_origine": "10000", "justificatif": JUSTIF},
        headers=auth_headers,
    )
    assert creation.status_code == 200, creation.text
    assert _nombre(creation.json()["montant_origine"]) == 10000.0

    simulation = client.post(
        API + "/fiscal/deficits/imputer",
        json={"annee": ANNEE, "montant": "4000", "simulation": True},
        headers=auth_headers,
    )
    assert simulation.status_code == 200, simulation.text
    projet = simulation.json()
    assert projet.get("statut") in (None, "simule", "simulation")
    assert _nombre(projet["total_impute"]) == 4000.0
    assert etat_registre(db, ctx["company"].id, ANNEE)["total_consomme"] == Decimal("0.00")

    imputation = client.post(
        API + "/fiscal/deficits/imputer",
        json={"annee": ANNEE, "montant": "4000", "reference": "LIASSE-2026"},
        headers=auth_headers,
    )
    assert imputation.status_code == 200, imputation.text
    assert _nombre(imputation.json()["total_impute"]) == 4000.0

    registre = client.get(API + f"/fiscal/deficits/{ANNEE}", headers=auth_headers)
    assert registre.status_code == 200, registre.text
    corps = registre.json()
    assert _nombre(corps["total_consomme"]) == 4000.0
    assert _nombre(corps["disponible_total"]) == 6000.0
    assert corps["origines"][0]["annee_origine"] == 2024


# ---------------------------------------------------------------------------
# Migration f1a2b3c4d5e6 — strictement additive (upgrade / downgrade / upgrade)
# ---------------------------------------------------------------------------
class TestMigrationLacLivePrep01:
    """Cycle complet sur une base isolee : jamais la base de developpement."""

    REVISION_PRECEDENTE = "e4f1a2b3c5d6"  # IAM (derniere revision avant ce lot)
    REVISION = "f1a2b3c4d5e6"
    TABLES = (
        "fiscal_regime_qualifications",
        "fiscal_deficits",
        "fiscal_deficit_utilisations",
    )

    @staticmethod
    def _tables(url: str) -> set[str]:
        from sqlalchemy import create_engine, inspect

        moteur = create_engine(url)
        try:
            return set(inspect(moteur).get_table_names())
        finally:
            moteur.dispose()

    @staticmethod
    def _executer(url: str, sql: str) -> None:
        from sqlalchemy import create_engine, text

        moteur = create_engine(url)
        try:
            with moteur.begin() as cx:
                # La base isolee ne contient aucun dossier : on teste les
                # invariants de colonne (unicite, CHECK), pas les cles etrangeres.
                cx.execute(text("PRAGMA foreign_keys=OFF"))
                cx.execute(text(sql))
        finally:
            moteur.dispose()

    def test_cycle_upgrade_downgrade_upgrade(self, tmp_path, monkeypatch):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy.exc import IntegrityError

        cible = tmp_path / "mig_lac_live_prep_01.db"
        url = f"sqlite:///{cible.as_posix()}"
        # env.py relit l'URL depuis `settings` : la rediriger vers la copie isolee.
        monkeypatch.setattr(settings, "database_url", url, raising=False)
        monkeypatch.setattr(settings, "migration_database_url", None, raising=False)
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", url)

        # Etat de depart : revision precedente, sans aucune table du lot.
        command.upgrade(cfg, self.REVISION_PRECEDENTE)
        avant = self._tables(url)
        assert {"companies", "users", "entries", "entry_lines"} <= avant
        for table in self.TABLES:
            assert table not in avant, table

        # Upgrade : les trois tables et leurs invariants apparaissent.
        command.upgrade(cfg, self.REVISION)
        apres = self._tables(url)
        for table in self.TABLES:
            assert table in apres, table

        # Invariants portes par la base (anti double saisie / anti double imputation).
        self._executer(
            url,
            "INSERT INTO fiscal_deficits "
            "(company_id, annee_origine, montant_origine, justificatif) "
            "VALUES (1, 2024, 1000, 'origine de test')",
        )
        with pytest.raises(IntegrityError):
            self._executer(
                url,
                "INSERT INTO fiscal_deficits "
                "(company_id, annee_origine, montant_origine, justificatif) "
                "VALUES (1, 2024, 500, 'doublon')",
            )
        with pytest.raises(IntegrityError):
            self._executer(
                url,
                "INSERT INTO fiscal_deficits "
                "(company_id, annee_origine, montant_origine, justificatif) "
                "VALUES (1, 2025, -1, 'montant negatif')",
            )
        with pytest.raises(IntegrityError):
            self._executer(
                url,
                "INSERT INTO fiscal_deficits (company_id, annee_origine, montant_origine, "
                "fraction_amortissements, justificatif) VALUES (1, 2026, 100, 200, 'fraction')",
            )
        self._executer(
            url,
            "INSERT INTO fiscal_deficit_utilisations "
            "(deficit_id, company_id, annee_imputation, montant) VALUES (1, 1, 2025, 400)",
        )
        with pytest.raises(IntegrityError):
            self._executer(
                url,
                "INSERT INTO fiscal_deficit_utilisations "
                "(deficit_id, company_id, annee_imputation, montant) VALUES (1, 1, 2025, 100)",
            )

        # Rollback : seules les tables du lot disparaissent (additif).
        command.downgrade(cfg, self.REVISION_PRECEDENTE)
        retour = self._tables(url)
        for table in self.TABLES:
            assert table not in retour, table
        assert {"companies", "users", "entries", "entry_lines"} <= retour

        # Re-upgrade : le schema revient a l'identique.
        command.upgrade(cfg, self.REVISION)
        final = self._tables(url)
        assert set(self.TABLES) <= final
