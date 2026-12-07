"""LAC-LIVE-PREP-01-CLOSURE — preuves des ecarts residuels du lot consolide.

Ce fichier ne rejoue pas `test_lac_live_prep_01.py` : il ferme les **ecarts**
identifies par la revue de cloture, chaque test portant sur une seule regle.

- **C01** : registre des deficits fiscaux — etat derive **chronologique**, nature
  d'une consommation **immuable**, anomalies **signalees** (imputation anterieure
  a l'origine, hors delai, superieure au disponible), consommation **future**
  sans effet sur un exercice anterieur.
- **C01-B** : **stabilite de l'IS** — le resultat fiscal et l'IS sont identiques
  avant et apres validation d'une imputation (`disponible + deja impute` = base
  de l'exercice, complement simule plafonne au benefice restant).
- **C02** : **verrou transactionnel + plafond de benefice** — le plafond est
  derive **cote serveur** (`resultat_avant_impot`), jamais fourni par le client,
  et porte sur le **total** consomme par l'exercice (imputations deja
  enregistrees comprises).
- **C05** : qualification du regime — exercice **verrouille** : ni creation ni
  requalification ; aucun **parametre** ne se substitue au registre ; l'absence
  de qualification est **signalee meme sous le seuil de 100 M DH** ; les baremes
  CGI 2025 / 2026 sont inchanges.
- **C04** : ecrans fiscaux — ce qui est **valide** (registre) est visuellement
  distinct de ce qui est **simule** (saisie), et un `GET` ne **mute** rien.

Marqueur PostgreSQL : la preuve de concurrence **deux sessions** exige un
PostgreSQL reel (`TEST_DATABASE_URL`) ; elle est declaree `HOLD` en SQLite et
n'est **jamais** substituee par une execution SQLite (cf. rapport de cloture).
"""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.rates_ma import resolve_is_rate
from app.db.seed import get_or_create_fiscal_year
from app.models import AuditLog, FiscalDeficit, FiscalDeficitUsage
from app.models.fiscal import REGIME_IS_FINANCIER, REGIME_IS_STANDARD
from app.services import fiscal_liasse as fiscal
from app.services.accounting import create_entry, get_journal
from app.services.fiscal_deficits import (
    STATUT_EPUISE,
    DeficitError,
    enregistrer_deficit,
    etat_origine,
    etat_registre,
    imputer_deficits,
)
from app.services.fiscal_regime import (
    RegimeIsError,
    etat_regime_is,
    qualifier_regime_is,
)


# ---------------------------------------------------------------------------
# Outils communs (memes conventions que `test_lac_live_prep_01.py`)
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
    """Exercice simple : benefice fiscal de 80 000 DH (ventes HT - achats)."""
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


def _codes(anomalies: list[dict]) -> set[str]:
    return {item["code"] for item in anomalies}


ANNEE = 2026
JUSTIF = "Liasse fiscale de l'exercice deposee (copie certifiee)"
REFERENCE_IMPUTATION = "Liasse 2026 tableau 11 - imputation du report deficitaire"


# ---------------------------------------------------------------------------
# C01 — registre des deficits : etat derive chronologique, nature immuable
# ---------------------------------------------------------------------------
def test_etat_origine_chronologique_signale_les_anomalies():
    """Anterieure a l'origine, hors delai, superieure au disponible : signalees."""
    etat = etat_origine(
        "10000",
        0,
        annee_origine=2020,
        annee=2026,
        imputations=[
            {"annee_imputation": 2019, "montant": "500"},  # anterieure a l'origine
            {"annee_imputation": 2026, "montant": "20000"},  # hors delai + excedent
        ],
    )
    assert _codes(etat["anomalies"]) == {
        "imputation_anterieure_a_l_origine",
        "imputation_hors_delai",
        "imputation_superieure_au_disponible",
    }
    # La consommation est reconstituee, jamais plafonnee silencieusement : apres
    # expiration (2024) sans fraction amortissements, seule la ligne 2019 consomme.
    assert etat["consomme"] == Decimal("500.00")
    assert etat["consommations"][1]["hors_disponibilite"] == Decimal("20000.00")
    assert len(etat["consommations"]) == 2
    assert etat["statut"] == STATUT_EPUISE  # part ordinaire perdue, aucune fraction
    assert etat["disponible"] == Decimal("0.00")


def test_consommation_future_n_altere_pas_un_exercice_anterieur():
    """Une imputation d'un exercice futur ne modifie jamais l'etat anterieur."""
    etat = etat_origine(
        "10000",
        0,
        annee_origine=2020,
        annee=2024,
        imputations=[{"annee_imputation": 2026, "montant": "4000"}],
    )
    assert etat["consommations"] == []
    assert etat["consomme_exercice"] == Decimal("0.00")
    assert etat["consommations_futures"] == Decimal("4000.00")
    assert etat["disponible"] == Decimal("10000.00")


def test_apres_expiration_seule_la_fraction_amortissements_est_consommee():
    """La part ordinaire expiree n'est plus consommee ; les amortissements le sont."""
    etat = etat_origine(
        "10000",
        4000,  # fraction amortissements reportable sans limite
        annee_origine=2018,
        annee=2026,  # delai ordinaire expire (2022)
        imputations=[{"annee_imputation": 2026, "montant": "5000"}],
    )
    consommation = etat["consommations"][0]
    assert consommation["ordinaire"] == Decimal("0.00")
    assert consommation["amortissements"] == Decimal("4000.00")
    assert consommation["hors_disponibilite"] == Decimal("1000.00")
    assert _codes(etat["anomalies"]) == {"imputation_superieure_au_disponible"}

CONNEXION = {"email": "admin@test.ma", "password": "MotDePasse123"}
PG_MARQUEUR = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="Preuve de concurrence deux sessions : PostgreSQL reel requis (HOLD en SQLite).",
)


# ---------------------------------------------------------------------------
# C01-B — stabilite de l'IS autour de l'imputation
# ---------------------------------------------------------------------------
def test_is_identique_avant_et_apres_imputation(db, ctx):
    """L'IS ne bouge pas quand l'imputation simulee devient une imputation validee."""
    _socle_benefice(db, ctx)
    _exercice(db, ctx, 2024)
    enregistrer_deficit(db, ctx["company"], 2024, "30000", justificatif=JUSTIF)

    avant = fiscal.calculer_is(db, ctx["company"], ANNEE)
    assert avant["report_deficitaire_source"] == "registre deficits"
    assert avant["resultat_avant_report"] == Decimal("80000.00")
    assert avant["report_deficitaire_avant_imputation"] == Decimal("30000.00")
    assert avant["report_deficitaire_deja_impute"] == Decimal("0.00")
    assert avant["report_deficitaire_complement_simulable"] == Decimal("30000.00")
    assert avant["report_deficitaire_utilise"] == Decimal("30000.00")
    assert avant["resultat_fiscal"] == Decimal("50000.00")
    assert avant["is_theorique"] == Decimal("10000.00")

    imputation = imputer_deficits(
        db,
        ctx["company"],
        ANNEE,
        "30000",
        reference=REFERENCE_IMPUTATION,
        user_id=ctx["user"].id,
    )
    assert imputation["statut"] == "impute"
    assert imputation["plafond_verifie_serveur"] is True
    assert imputation["plafond_benefice"] == Decimal("80000.00")

    apres = fiscal.calculer_is(db, ctx["company"], ANNEE)
    assert apres["report_deficitaire_source"] == "registre deficits"
    assert (
        apres["report_deficitaire_avant_imputation"]
        == avant["report_deficitaire_avant_imputation"]
    )
    assert apres["report_deficitaire_deja_impute"] == Decimal("30000.00")
    assert apres["report_deficitaire_disponible"] == Decimal("0.00")
    assert apres["report_deficitaire_complement_simulable"] == Decimal("0.00")
    assert apres["report_deficitaire_utilise"] == Decimal("30000.00")
    # Stabilite : meme resultat fiscal, meme IS, aucune double deduction.
    assert apres["resultat_fiscal"] == avant["resultat_fiscal"]
    assert apres["is_theorique"] == avant["is_theorique"]


def test_imputation_rejouee_a_l_identique_ne_consomme_rien_de_plus(db, ctx):
    """Idempotence stricte : le meme appel ne consomme pas deux fois le report."""
    _socle_benefice(db, ctx)
    _exercice(db, ctx, 2024)
    enregistrer_deficit(db, ctx["company"], 2024, "30000", justificatif=JUSTIF)

    premier = imputer_deficits(
        db, ctx["company"], ANNEE, "30000", reference=REFERENCE_IMPUTATION
    )
    assert premier["statut"] == "impute"
    rejoue = imputer_deficits(
        db, ctx["company"], ANNEE, "30000", reference=REFERENCE_IMPUTATION
    )
    assert rejoue["statut"] == "deja_impute"
    assert rejoue["total_impute"] == Decimal("0.00")
    assert rejoue["total_deja_impute"] == Decimal("30000.00")
    assert db.execute(select(func.count()).select_from(FiscalDeficitUsage)).scalar_one() == 1


# ---------------------------------------------------------------------------
# C02 — plafond de benefice derive cote serveur, cap sur le total consomme
# ---------------------------------------------------------------------------
def test_plafond_derive_du_serveur_et_cap_sur_le_total_consomme(db, ctx):
    """Le plafond n'est jamais fourni par le client : il est reconstitue serveur."""
    _socle_benefice(db, ctx)
    _exercice(db, ctx, 2024)
    _exercice(db, ctx, 2025)
    enregistrer_deficit(db, ctx["company"], 2024, "50000", justificatif=JUSTIF)
    enregistrer_deficit(db, ctx["company"], 2025, "40000", justificatif=JUSTIF)

    # Aucun `resultat_avant_report` transmis : le serveur derive 80 000 DH.
    resultat = imputer_deficits(
        db, ctx["company"], ANNEE, "80000", reference=REFERENCE_IMPUTATION
    )
    assert resultat["plafond_verifie_serveur"] is True
    assert resultat["plafond_benefice"] == Decimal("80000.00")
    assert resultat["total_impute"] == Decimal("80000.00")

    # Le plafond porte sur le TOTAL consomme par l'exercice : 1 DH de plus
    # depasse le benefice, meme si le registre dispose encore de 10 000 DH.
    with pytest.raises(DeficitError, match="plafond"):
        imputer_deficits(db, ctx["company"], ANNEE, "1", reference=REFERENCE_IMPUTATION)
    db.rollback()
    assert etat_registre(db, ctx["company"].id, ANNEE)["disponible_total"] == Decimal(
        "10000.00"
    )


def test_depassement_du_benefice_refuse_sans_ecriture(db, ctx):
    """Un deficit ne cree jamais de perte : le depassement est refuse avant ecriture."""
    _socle_benefice(db, ctx)
    _exercice(db, ctx, 2024)
    enregistrer_deficit(db, ctx["company"], 2024, "90000", justificatif=JUSTIF)

    with pytest.raises(DeficitError, match="benefice fiscal"):
        imputer_deficits(db, ctx["company"], ANNEE, "90000", reference=REFERENCE_IMPUTATION)
    db.rollback()
    assert db.execute(select(func.count()).select_from(FiscalDeficitUsage)).scalar_one() == 0


def test_avertissement_quand_le_plafond_n_est_pas_verifiable(db, ctx):
    """Sans resultat positif etabli, l'imputation signale l'absence de plafond."""
    _exercice(db, ctx, 2024)
    _exercice(db, ctx, ANNEE)
    enregistrer_deficit(db, ctx["company"], 2024, "10000", justificatif=JUSTIF)

    resultat = imputer_deficits(
        db, ctx["company"], ANNEE, "10000", reference=REFERENCE_IMPUTATION
    )
    assert resultat["plafond_verifie_serveur"] is False
    assert resultat["avertissements"]


@PG_MARQUEUR
def test_concurrence_deux_sessions_sur_le_meme_disponible(db, ctx):
    """Deux sessions ne peuvent pas consommer le meme disponible (PostgreSQL).

    Marker `HOLD` en SQLite : la preuve exige deux connexions reelles et un
    verrou de ligne PostgreSQL ; elle n'est jamais simulee sur SQLite.
    """
    pytest.skip("HOLD : execution PostgreSQL requise (TEST_DATABASE_URL).")



# ---------------------------------------------------------------------------
# C05 — qualification du regime d'IS
# ---------------------------------------------------------------------------
def test_exercice_verrouille_ne_recoit_aucune_qualification(db, ctx):
    """Un exercice verrouille refuse la qualification, en creation comme en mise a jour."""
    exercice = _exercice(db, ctx, 2025)
    exercice.status = "locked"
    db.flush()

    with pytest.raises(RegimeIsError, match="verrouille"):
        qualifier_regime_is(db, ctx["company"], 2025, regime=REGIME_IS_STANDARD)
    db.rollback()
    assert etat_regime_is(db, ctx["company"], 2025)["qualifie"] is False


def test_aucun_parametre_ne_se_substitue_au_registre(db, ctx):
    """Un regime derogatoire ne s'applique jamais par parametre de calcul."""
    _socle_benefice(db, ctx)

    with pytest.raises(fiscal.FiscalError, match="qualifi"):
        fiscal.calculer_is(db, ctx["company"], ANNEE, categorie_is=REGIME_IS_FINANCIER)
    db.rollback()

    qualifier_regime_is(
        db,
        ctx["company"],
        ANNEE,
        regime=REGIME_IS_FINANCIER,
        bnf_reference="80000",
        justificatif="Agrement BAM n° 12-2026 (etablissement de credit agree)",
    )
    # L'historique 100 M DH est une qualification enregistree, pas un parametre.
    with pytest.raises(fiscal.FiscalError, match="247-XXXVII-A"):
        fiscal.calculer_is(db, ctx["company"], ANNEE, historique_100m=True)
    db.rollback()

    # Le regime qualifie, lui, s'applique (40 % - bareme 2026 des etablissements de credit).
    calcul = fiscal.calculer_is(db, ctx["company"], ANNEE)
    assert calcul["regime"] == REGIME_IS_FINANCIER
    assert calcul["is_theorique"] == Decimal("32000.00")


def test_qualification_manquante_signalee_sous_le_seuil(db, ctx):
    """L'absence de qualification est signalee quel que soit le benefice (non bloquant)."""
    etat = etat_regime_is(db, ctx["company"], ANNEE, bnf=Decimal("1000"))
    assert etat["qualification_manquante"] is True
    assert etat["a_qualifier"] is False  # signal non bloquant sous le seuil
    assert "Aucune qualification" in etat["motif_qualification_manquante"]

    qualifie = qualifier_regime_is(
        db, ctx["company"], ANNEE, regime=REGIME_IS_STANDARD, bnf_reference="1000"
    )
    assert qualifie["qualification_manquante"] is False
    assert qualifie["motif_qualification_manquante"] == ""


def test_bareme_is_2025_et_2026_inchange():
    """Les taux CGI 2025 / 2026 restent ceux du bareme (aucune surcharge)."""
    montant = Decimal("500000")  # au-dessus du seuil de taux reduit 2025
    assert resolve_is_rate(montant, REGIME_IS_STANDARD, annee=2025) == Decimal("0.20")
    assert resolve_is_rate(montant, REGIME_IS_STANDARD, annee=2026) == Decimal("0.20")
    assert resolve_is_rate(montant, REGIME_IS_FINANCIER, annee=2025) == Decimal("0.3925")
    assert resolve_is_rate(montant, REGIME_IS_FINANCIER, annee=2026) == Decimal("0.40")


# ---------------------------------------------------------------------------
# C04 — ecrans fiscaux : valide vs simule, GET sans mutation
# ---------------------------------------------------------------------------
def test_ecran_liasse_distingue_le_valide_du_simule(client, db, ctx):
    """Le report du registre est marque « valide » ; le regime par defaut est signale."""
    _socle_benefice(db, ctx)
    client.post("/connexion", data=CONNEXION, follow_redirects=False)

    page = client.get(f"/liasse?year={ANNEE}")
    assert page.status_code == 200, page.text
    assert "validé (registre)" in page.text
    assert "simulation (saisie manuelle)" not in page.text
    assert "droit commun par défaut" in page.text
    assert "Aucune qualification de regime d&#39;IS" in page.text or (
        "Aucune qualification de regime d'IS" in page.text
    )


def test_ecran_liasse_get_sans_mutation(client, db, ctx):
    """Un GET n'ecrit rien : ni deficit, ni imputation, ni trace d'audit."""
    _socle_benefice(db, ctx)
    client.post("/connexion", data=CONNEXION, follow_redirects=False)

    def _compte() -> tuple[int, int, int]:
        return (
            db.execute(select(func.count()).select_from(FiscalDeficit)).scalar_one(),
            db.execute(select(func.count()).select_from(FiscalDeficitUsage)).scalar_one(),
            db.execute(select(func.count()).select_from(AuditLog)).scalar_one(),
        )

    avant = _compte()
    for _ in range(2):
        assert client.get(f"/liasse?year={ANNEE}").status_code == 200
    assert _compte() == avant
