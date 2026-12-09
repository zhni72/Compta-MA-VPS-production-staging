"""Tests LAC-DEMO-04-CONSOLIDATED : lot unique de mise en conformite DEMO.

Couvre ANO-DEMO-001 a 010 : periodicite et echeances TVA, bilan CGNC web,
CPC detaille, ESG/CAF, ETIC (mouvements, amortissements, informations),
tableau de financement, protection du role Lecture seule et identification
DEMO. Les valeurs DEMO 2026 sont celles de la recette (oracle statique).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db import demo_seed
from app.db.seed import create_user, get_or_create_fiscal_year
from app.models.declaration import (
    DECLARATION_SOUMISE,
    DECLARATION_TVA,
    TaxDeclaration,
)
from app.services import closing as closing_service
from app.services import etats_synthese as synthese
from app.services import reporting
from app.services.accounting import (
    AccountingError,
    create_entry,
    get_fiscal_year,
    get_journal,
    validate_entry,
)
from app.services.vat import (
    STATUT_ECHEANCE_A_VENIR,
    STATUT_ECHEANCE_AUJOURDHUI,
    STATUT_ECHEANCE_DECLAREE,
    STATUT_ECHEANCE_EN_RETARD,
    VAT_CLASSIC_FILING_DAY,
    VAT_MODE_CLASSIQUE,
    current_vat_period,
    libelle_statut_echeance_tva,
    prochaine_echeance_tva,
    sources_echeance_tva,
    statut_echeance_tva,
    vat_deadline,
)

pytestmark = pytest.mark.usefixtures("ctx")

ORACLE = demo_seed.load_oracle(
    Path(__file__).parent / "fixtures" / "demo_oracle_2025_2026.json"
)

DEBUT_2026 = date(2026, 1, 1)
FIN_2026 = date(2026, 12, 31)


def _ecriture(db, ctx, lignes, libelle, jour=None, annee=None):
    company = ctx["company"]
    exercice = (
        get_or_create_fiscal_year(db, company, annee)
        if annee is not None
        else get_fiscal_year(db, company.id, ctx["year"])
    )
    entry = create_entry(
        db,
        company_id=company.id,
        fiscal_year=exercice,
        journal=get_journal(db, company.id, "OD"),
        entry_date=jour or date(2026, 6, 30),
        label=libelle,
        lines=lignes,
    )
    return validate_entry(db, entry, user_id=ctx["user"].id)


def _connecter(client, email="admin@test.ma", password="MotDePasse123"):
    reponse = client.post(
        "/connexion", data={"email": email, "password": password},
        follow_redirects=False,
    )
    assert reponse.status_code == 303, reponse.text
    return client


# ---------------------------------------------------------------------------
# ANO-DEMO-001 / 002 : periodicite TVA selon le regime + echeances
# ---------------------------------------------------------------------------
class TestTvaPeriodesEtEcheances:
    def test_periode_mensuelle_pour_dossier_mensuel(self):
        debut, fin, libelle, mois, trimestre = current_vat_period(
            "mensuel", 2026, today=date(2026, 11, 29)
        )
        assert (debut, fin) == (date(2026, 11, 1), date(2026, 11, 30))
        assert libelle == "mois 11/2026"
        assert (mois, trimestre) == ("11", "")

    def test_periode_trimestrielle_pour_dossier_trimestriel(self):
        debut, fin, libelle, mois, trimestre = current_vat_period(
            "trimestriel", 2026, today=date(2026, 11, 29)
        )
        assert (debut, fin) == (date(2026, 10, 1), date(2026, 12, 31))
        assert libelle == "T4 2026"
        assert (mois, trimestre) == ("", "4")

    def test_regime_inconnu_replie_sur_trimestriel(self):
        _d, _f, libelle, mois, trimestre = current_vat_period(
            "contradictoire", 2026, today=date(2026, 5, 10)
        )
        assert libelle == "T2 2026"
        assert (mois, trimestre) == ("", "2")

    def test_echeance_teledeclaration_fin_du_mois_suivant(self):
        # R01 : CGI 2026 art. 110/111 : depot et telepaiement avant
        # l'expiration du mois suivant (correction de l'ancien "20").
        assert vat_deadline(date(2026, 11, 30)) == date(2026, 12, 31)
        assert vat_deadline(date(2026, 12, 31)) == date(2027, 1, 31)
        assert vat_deadline(date(2026, 3, 31)) == date(2026, 4, 30)

    def test_echeance_classique_au_20(self):
        assert VAT_CLASSIC_FILING_DAY == 20
        assert vat_deadline(date(2026, 11, 30), mode=VAT_MODE_CLASSIQUE) == date(
            2026, 12, 20
        )
        assert vat_deadline(date(2026, 12, 31), mode=VAT_MODE_CLASSIQUE) == date(
            2027, 1, 20
        )

    def test_echeance_cas_limites(self):
        # Fevrier, bissextile, changement de trimestre et d'annee (R01).
        assert vat_deadline(date(2026, 1, 31)) == date(2026, 2, 28)
        assert vat_deadline(date(2024, 1, 31)) == date(2024, 2, 29)
        assert vat_deadline(date(2026, 2, 28)) == date(2026, 3, 31)
        assert vat_deadline(date(2026, 6, 30)) == date(2026, 7, 31)
        assert vat_deadline(date(2026, 9, 30)) == date(2026, 10, 31)
        assert vat_deadline(date(2026, 12, 31)) == date(2027, 1, 31)
        assert vat_deadline(date(2026, 1, 31), mode=VAT_MODE_CLASSIQUE) == date(
            2026, 2, 20
        )

    def test_mode_invalide_refuse(self):
        from app.services.accounting import AccountingError

        with pytest.raises(AccountingError, match="Mode de depot invalide"):
            vat_deadline(date(2026, 3, 31), mode="pigeon")

    def test_sources_echeances_par_exercice(self):
        sources_2026 = sources_echeance_tva(2026)
        assert any("art. 110" in s["source"] for s in sources_2026)
        assert any("art. 111" in s["source"] for s in sources_2026)
        assert sources_echeance_tva(2027) == []

    def test_prochaine_echeance_sans_declaration(self, db):
        echeance = prochaine_echeance_tva(
            db, 1, "mensuel", 2026, today=date(2026, 11, 29)
        )
        assert echeance["periode"] == "2026-01"
        assert echeance["echeance"] == date(2026, 2, 28)
        assert echeance["declaree"] is False
        assert echeance["en_retard"] is True

    def test_prochaine_echeance_saute_les_periodes_declarees(self, db, ctx):
        db.add(
            TaxDeclaration(
                company_id=ctx["company"].id,
                type=DECLARATION_TVA,
                periode="2026-01",
                statut=DECLARATION_SOUMISE,
            )
        )
        db.flush()
        echeance = prochaine_echeance_tva(
            db, ctx["company"].id, "mensuel", 2026, today=date(2026, 11, 29)
        )
        assert echeance["periode"] == "2026-02"
        assert echeance["echeance"] == date(2026, 3, 31)

    def test_prochaine_echeance_trimestrielle(self, db, ctx):
        echeance = prochaine_echeance_tva(
            db, ctx["company"].id, "trimestriel", 2026, today=date(2026, 11, 29)
        )
        assert echeance["periode"] == "2026-T1"
        assert echeance["echeance"] == date(2026, 4, 30)

    def test_echeance_depassee_signalee_en_retard_au_05_12_2026(self, db):
        # Date de reference de la recette : le 05/12/2026, l'echeance du
        # 28/02/2026 (periode 01/2026, regime mensuel) est passee et non
        # declaree. Elle ne doit jamais etre presentee comme « a venir ».
        echeance = prochaine_echeance_tva(
            db, 1, "mensuel", 2026, today=date(2026, 12, 5)
        )
        assert echeance["periode"] == "2026-01"
        assert echeance["echeance"] == date(2026, 2, 28)
        assert echeance["statut"] == STATUT_ECHEANCE_EN_RETARD
        assert echeance["libelle_statut"] == "En retard"
        assert echeance["en_retard"] is True

    def test_classification_des_echeances_tva(self):
        jour = date(2026, 12, 5)
        assert (
            statut_echeance_tva(date(2026, 2, 28), jour, declaree=False)
            == STATUT_ECHEANCE_EN_RETARD
        )
        assert (
            statut_echeance_tva(date(2026, 12, 5), jour, declaree=False)
            == STATUT_ECHEANCE_AUJOURDHUI
        )
        assert (
            statut_echeance_tva(date(2026, 12, 31), jour, declaree=False)
            == STATUT_ECHEANCE_A_VENIR
        )
        assert (
            statut_echeance_tva(date(2026, 2, 28), jour, declaree=True)
            == STATUT_ECHEANCE_DECLAREE
        )
        assert libelle_statut_echeance_tva(STATUT_ECHEANCE_A_VENIR) == "A venir"
        assert libelle_statut_echeance_tva("inconnu") == "inconnu"

    def test_tableau_de_bord_suit_le_regime_du_dossier(self, db, ctx, client):
        ctx["company"].vat_regime = "mensuel"
        db.commit()
        _connecter(client)
        page = client.get("/")
        assert page.status_code == 200
        assert "régime mensuel" in page.text


# ---------------------------------------------------------------------------
# ANO-DEMO-003 : bilan web CGNC (moteur unique brut / amortissements / net)
# ---------------------------------------------------------------------------
class TestBilanWebCgnc:
    def _dossier_amorti(self, db, ctx):
        _ecriture(
            db, ctx,
            [
                {"account_number": "5141", "debit": "100000"},
                {"account_number": "1111", "credit": "100000"},
            ],
            "Capital",
        )
        _ecriture(
            db, ctx,
            [
                {"account_number": "2340", "debit": "60000"},
                {"account_number": "5141", "credit": "60000"},
            ],
            "Acquisition",
        )
        _ecriture(
            db, ctx,
            [
                {"account_number": "6193", "debit": "12000"},
                {"account_number": "2834", "credit": "12000"},
            ],
            "Dotation",
        )

    def test_2834_en_deduction_jamais_au_passif(self, db, ctx):
        self._dossier_amorti(db, ctx)
        bilan = synthese.bilan_normal(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        comptes_passif = {
            c["compte"] for poste in bilan["passif"] for c in poste["comptes"]
        }
        assert "2834" not in comptes_passif
        assert bilan["total_deductions"] == Decimal("12000.00")
        assert bilan["equilibre"] is True

    def test_bilan_simplifie_conserve_sa_semantique(self, db, ctx):
        # Le moteur simplifie (controles de cloture) classe par signe : c'est
        # ce comportement qui imposait la bascule de l'ecran vers bilan_normal.
        self._dossier_amorti(db, ctx)
        simplifie = reporting.balance_sheet(
            db, ctx["company"].id, DEBUT_2026, FIN_2026
        )
        assert "2834" in {l["account_number"] for l in simplifie["passif"]}

    def test_page_bilan_avec_comparatif_n_moins_1(self, db, ctx, client):
        # Exercice N-1 reellement mouvemente : la colonne comparative est
        # renseignee et chaque total general n'apparait qu'une seule fois.
        _ecriture(
            db, ctx,
            [
                {"account_number": "5141", "debit": "80000"},
                {"account_number": "1111", "credit": "80000"},
            ],
            "Capital 2025", jour=date(2025, 6, 30), annee=2025,
        )
        self._dossier_amorti(db, ctx)
        _connecter(client)
        page = client.get("/etats/bilan?year=2026")
        assert page.status_code == 200
        assert page.text.count("TOTAL GÉNÉRAL ACTIF (I + II + III)") == 1
        assert page.text.count("TOTAL GÉNÉRAL PASSIF (I + II + III)") == 1
        assert "Comparatif exercice 2025" in page.text

    def test_cgnc01_pdf_synthese_et_detail_distincts(self, db, ctx, monkeypatch):
        from app.services import pdf_documents as pdf
        self._dossier_amorti(db, ctx)
        documents = []
        def capture(document):
            documents.append(document)
            return b"%PDF-test"
        monkeypatch.setattr(pdf, "rendre_pdf", capture)
        pdf.pdf_bilan_synthese(db, ctx["company"], 2026)
        pdf.pdf_bilan_detaille(db, ctx["company"], 2026)
        assert len(documents) == 2
        titres_synthese = [t.titre for t in documents[0].tableaux]
        titres_interne = [t.titre for t in documents[1].tableaux]
        assert len(titres_synthese) == 4
        assert len(titres_interne) == 4
        assert not any("DETAILLE" in t for t in titres_synthese)
        assert not any("MODELE NORMAL" in t for t in titres_interne)

    def test_page_bilan_presente_brut_amortissements_net(self, client):
        _connecter(client)
        page = client.get("/etats/bilan?year=2026")
        assert page.status_code == 200
        assert "TOTAL ACTIF BRUT" in page.text
        assert "TOTAL AMORTISSEMENTS ET PROVISIONS" in page.text
        assert "TOTAL PASSIF + RÉSULTAT" in page.text

    def test_bilan_deduit_provisions_circulant_et_tresorerie(self, db, ctx):
        # R05 (CGNC) : 39x et 59x en deduction de l'actif, jamais au passif.
        _ecriture(db, ctx, [
            {"account_number": "5141", "debit": "50000"},
            {"account_number": "1111", "credit": "50000"},
        ], "Capital")
        _ecriture(db, ctx, [
            {"account_number": "61961", "debit": "2000"},
            {"account_number": "3911", "credit": "2000"},
        ], "Provision stocks")
        _ecriture(db, ctx, [
            {"account_number": "61964", "debit": "1000"},
            {"account_number": "3942", "credit": "1000"},
        ], "Provision creances")
        _ecriture(db, ctx, [
            {"account_number": "6394", "debit": "800"},
            {"account_number": "3950", "credit": "800"},
        ], "Provision TVP")
        _ecriture(db, ctx, [
            {"account_number": "6196", "debit": "300"},
            {"account_number": "5900", "credit": "300"},
        ], "Provision tresorerie")
        bilan = synthese.bilan_normal(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        assert bilan["total_deductions"] == Decimal("4100.00")
        assert bilan["actif_net"] == Decimal("45900.00")
        assert bilan["equilibre"] is True
        comptes_passif = {
            c["compte"] for poste in bilan["passif"] for c in poste["comptes"]
        }
        assert comptes_passif.isdisjoint({"3911", "3942", "3950", "5900"})

    # -- Presentation reglementaire (modele normal CGNC) --------------------
    def _ligne(self, lignes, prefixe):
        return next(l for l in lignes if l["libelle"].startswith(prefixe))

    def test_tableau_actif_reglementaire_brut_amort_net(self, db, ctx):
        self._dossier_amorti(db, ctx)
        bilan = synthese.bilan_normal(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        immobilisations = self._ligne(
            bilan["actif_reglementaire"], "Immobilisations corporelles"
        )
        assert immobilisations["brut"] == Decimal("60000.00")
        assert immobilisations["amortissements"] == Decimal("12000.00")
        assert immobilisations["net"] == Decimal("48000.00")
        total = bilan["actif_reglementaire"][-1]
        assert total["libelle"] == "TOTAL GENERAL ACTIF (I + II + III)"
        assert total["brut"] == Decimal("100000.00")
        assert total["amortissements"] == Decimal("12000.00")
        assert total["net"] == Decimal("88000.00")
        assert total["net"] == bilan["total_actif_net_reglementaire"] == bilan["actif_net"]

    def test_tableau_passif_reglementaire_egale_actif_net(self, db, ctx):
        self._dossier_amorti(db, ctx)
        bilan = synthese.bilan_normal(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        total = bilan["passif_reglementaire"][-1]
        assert total["libelle"] == "TOTAL GENERAL PASSIF"
        assert total["montant"] == bilan["actif_net"]
        assert total["montant"] == bilan["total_general_passif"]
        assert bilan["total_capitaux_propres"] == Decimal("88000.00")
        # La perte de l'exercice figure explicitement au passif (signe -).
        resultat = self._ligne(bilan["passif_reglementaire"], "RESULTAT NET DE L'EXERCICE")
        assert resultat["montant"] == Decimal("-12000.00")

    def test_comparatif_non_disponible_sans_mouvement_n_moins_1(self, db, ctx):
        # Aucune donnee inventee : sans mouvement sur l'exercice precedent, les
        # colonnes N-1 restent vides et une mention explicite est produite.
        self._dossier_amorti(db, ctx)
        bilan = synthese.bilan_normal(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        assert bilan["comparatif"]["disponible"] is False
        assert bilan["comparatif"]["exercice"] == 2025
        assert "aucun mouvement" in bilan["comparatif"]["mention"]
        assert all(
            l["net_precedent"] is None for l in bilan["actif_reglementaire"]
        )
        assert all(
            l["montant_precedent"] is None for l in bilan["passif_reglementaire"]
        )

    def test_deficit_119x_conserve_au_passif_sans_compensation(self, db, ctx):
        # Non-compensation CGNC : un report deficitaire (119x debiteur) reste au
        # passif en diminution des capitaux propres, jamais bascule a l'actif.
        _ecriture(db, ctx, [
            {"account_number": "1191", "debit": "30000"},
            {"account_number": "5141", "debit": "20000"},
            {"account_number": "1111", "credit": "50000"},
        ], "Report deficitaire")
        bilan = synthese.bilan_normal(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        assert bilan["total_capitaux_propres"] == Decimal("20000.00")
        comptes_passif = {
            c["compte"] for poste in bilan["passif"] for c in poste["comptes"]
        }
        assert "1191" in comptes_passif
        report = self._ligne(
            bilan["passif_reglementaire"],
            "Solde 119 non justifie - a rapprocher",
        )
        assert report["montant"] == Decimal("-30000.00")
        assert bilan["controles"]["solde_119_a_justifier"] == Decimal("-30000.00")
        assert bilan["actif_net"] == bilan["total_general_passif"]
        assert bilan["controles"]["amortissements_au_passif"] == []


# ---------------------------------------------------------------------------
# ANO-DEMO-005 / 006 : CPC detaille + CAF
# ---------------------------------------------------------------------------
class TestCpcDetailleEtCaf:
    def _dossier_gestion(self, db, ctx):
        _ecriture(
            db, ctx,
            [
                {"account_number": "3421", "debit": "120000"},
                {"account_number": "7111", "credit": "100000"},
                {"account_number": "4455", "credit": "20000"},
            ],
            "Ventes",
        )
        _ecriture(
            db, ctx,
            [
                {"account_number": "6111", "debit": "40000"},
                {"account_number": "34552", "debit": "8000"},
                {"account_number": "4411", "credit": "48000"},
            ],
            "Achats",
        )
        _ecriture(
            db, ctx,
            [
                {"account_number": "6193", "debit": "5000"},
                {"account_number": "2834", "credit": "5000"},
            ],
            "Dotation",
        )
        _ecriture(
            db, ctx,
            [
                {"account_number": "6701", "debit": "10000"},
                {"account_number": "4453", "credit": "10000"},
            ],
            "IS",
        )

    def test_cpc_avant_impot_impot_et_net(self, db, ctx):
        self._dossier_gestion(db, ctx)
        cpc = synthese.cpc_detaille(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        assert cpc["total_produits"] == Decimal("100000.00")
        assert cpc["total_charges"] == Decimal("55000.00")
        assert cpc["resultat_net"] == Decimal("45000.00")
        assert cpc["impot_sur_resultats"] == Decimal("10000.00")
        assert cpc["resultat_avant_impot"] == Decimal("55000.00")
        assert cpc["resultat"] == cpc["resultat_net"]
        assert cpc["comparatif_n_1"] is None
        assert "precedent" in (cpc["mention_comparatif"] or "")

    def test_cpc_comparatif_n_1(self, db, ctx):
        self._dossier_gestion(db, ctx)
        _ecriture(
            db, ctx,
            [
                {"account_number": "3421", "debit": "60000"},
                {"account_number": "7111", "credit": "50000"},
                {"account_number": "4455", "credit": "10000"},
            ],
            "Ventes N-1",
            jour=date(2025, 6, 30),
            annee=2025,
        )
        cpc = synthese.cpc_detaille(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        assert cpc["comparatif_n_1"]["exercice"] == 2025
        assert cpc["comparatif_n_1"]["total_produits"] == Decimal("50000.00")
        assert cpc["comparatif_n_1"]["resultat_net"] == Decimal("50000.00")

    def test_caf_methode_additive(self, db, ctx):
        self._dossier_gestion(db, ctx)
        caf = synthese.capacite_autofinancement(
            db, ctx["company"].id, DEBUT_2026, FIN_2026
        )
        assert caf["resultat_net"] == Decimal("45000.00")
        assert caf["dotations"] == Decimal("5000.00")
        assert caf["reprises"] == Decimal("0.00")
        assert caf["caf"] == Decimal("50000.00")
        assert caf["distributions"] == Decimal("0.00")
        assert caf["autofinancement"] == Decimal("50000.00")
        assert len(caf["retraitements"]) == 5

    def test_autofinancement_deduit_les_dividendes_4465(self, db, ctx):
        self._dossier_gestion(db, ctx)
        # Dividendes preleves sur les resultats en instance (CGNC 1181, R02).
        _ecriture(
            db, ctx,
            [
                {"account_number": "1181", "debit": "3000"},
                {"account_number": "4465", "credit": "3000"},
            ],
            "Dividendes",
        )
        caf = synthese.capacite_autofinancement(
            db, ctx["company"].id, DEBUT_2026, FIN_2026
        )
        assert caf["distributions"] == Decimal("3000.00")
        assert caf["autofinancement"] == Decimal("47000.00")

    def test_caf_exclut_circulant_transferts_reprend_subventions(self, db, ctx):
        # R05 (CGNC) : hors CAF les dotations/reprises circulant et tresorerie
        # (6196, 6394, 65957, 65963, 7196, 7394, 75957, 75963) et les
        # transferts (7197/7397/7597) ; reprises sur subventions (7577)
        # retranchees. Base : RN 45000, dotations 5000.
        self._dossier_gestion(db, ctx)
        _ecriture(db, ctx, [
            {"account_number": "61961", "debit": "2000"},
            {"account_number": "3911", "credit": "2000"},
        ], "Provision stocks")
        _ecriture(db, ctx, [
            {"account_number": "3911", "debit": "500"},
            {"account_number": "7196", "credit": "500"},
        ], "Reprise provision stocks")
        _ecriture(db, ctx, [
            {"account_number": "2111", "debit": "3000"},
            {"account_number": "71976", "credit": "3000"},
        ], "Transfert de charges")
        _ecriture(db, ctx, [
            {"account_number": "1319", "debit": "1500"},
            {"account_number": "7577", "credit": "1500"},
        ], "Subvention viree au CPC")
        _ecriture(db, ctx, [
            {"account_number": "6394", "debit": "800"},
            {"account_number": "3950", "credit": "800"},
        ], "Provision TVP")
        _ecriture(db, ctx, [
            {"account_number": "3950", "debit": "200"},
            {"account_number": "7394", "credit": "200"},
        ], "Reprise provision TVP")
        _ecriture(db, ctx, [
            {"account_number": "65957", "debit": "600"},
            {"account_number": "4508", "credit": "600"},
        ], "Provision momentanee")
        _ecriture(db, ctx, [
            {"account_number": "4508", "debit": "100"},
            {"account_number": "75957", "credit": "100"},
        ], "Reprise provision momentanee")
        _ecriture(db, ctx, [
            {"account_number": "65963", "debit": "400"},
            {"account_number": "3911", "credit": "400"},
        ], "Provision circulant NC")
        _ecriture(db, ctx, [
            {"account_number": "3911", "debit": "50"},
            {"account_number": "75963", "credit": "50"},
        ], "Reprise provision circulant NC")
        caf = synthese.capacite_autofinancement(
            db, ctx["company"].id, DEBUT_2026, FIN_2026
        )
        assert caf["resultat_net"] == Decimal("46550.00")
        assert caf["dotations"] == Decimal("5000.00")
        assert caf["reprises"] == Decimal("1500.00")
        assert caf["dotations_exclues"] == Decimal("3800.00")
        assert caf["reprises_exclues"] == Decimal("3850.00")
        assert caf["caf"] == Decimal("50050.00")
        assert caf["autofinancement"] == Decimal("50050.00")

    def test_pages_cpc_et_esg(self, client):
        _connecter(client)
        cpc = client.get("/etats/cpc?year=2026")
        assert cpc.status_code == 200
        assert "Résultat avant impôt" in cpc.text
        assert "Comparatif" in cpc.text
        esg = client.get("/etats/esg?year=2026")
        assert esg.status_code == 200
        assert "autofinancement" in esg.text.lower()

    def test_pdf_cpc_esg_concordent_avec_services(self, db, ctx):
        # R05 : memes moteurs, memes montants au centime (PDF = ecran).
        from io import BytesIO

        from pypdf import PdfReader

        from app.services import pdf_documents as docs

        self._dossier_gestion(db, ctx)
        cpc = synthese.cpc_detaille(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        contenu_cpc = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(BytesIO(
                docs.pdf_cpc(db, ctx["company"], 2026))).pages
        )
        assert docs.format_montant(cpc["resultat_avant_impot"]) in contenu_cpc
        assert docs.format_montant(cpc["impot_sur_resultats"]) in contenu_cpc
        assert "COMPARATIF" in contenu_cpc
        esg = synthese.etat_soldes_gestion(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        caf = synthese.capacite_autofinancement(
            db, ctx["company"].id, DEBUT_2026, FIN_2026, esg=esg
        )
        contenu_esg = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(BytesIO(
                docs.pdf_esg(db, ctx["company"], 2026))).pages
        )
        assert docs.format_montant(caf["caf"]) in contenu_esg
        assert docs.format_montant(caf["autofinancement"]) in contenu_esg
        assert "AUTOFINANCEMENT" in contenu_esg


# ---------------------------------------------------------------------------
# ANO-DEMO-007 / 008 / 009 : ETIC
# ---------------------------------------------------------------------------
class TestEtic:
    def test_dix_notes_et_mouvements_amortissements(self, db, ctx):
        _ecriture(
            db, ctx,
            [
                {"account_number": "6193", "debit": "1500"},
                {"account_number": "2834", "credit": "1500"},
            ],
            "Dotation",
        )
        etic = synthese.notes_etic(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        assert len(etic["notes"]) == 10
        note4 = next(n for n in etic["notes"] if n["numero"] == 4)
        assert "mouvements" in note4
        assert note4["mouvements"]["total"] == Decimal("1500.00")
        note2 = next(n for n in etic["notes"] if n["numero"] == 2)
        assert note2["total"] == Decimal("0.00")
        assert note2["lignes"][-1][1] == "Ecart fiches / comptabilite"
        assert note2["lignes"][-1][2] == Decimal("0.00")

    def test_aucune_mention_module_a_venir(self, db, ctx):
        etic = synthese.notes_etic(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        textes = []
        for note in etic["notes"]:
            textes.append(note["titre"])
            textes.extend(str(ligne) for ligne in note["lignes"])
            textes.append(note.get("commentaire") or "")
        textes.extend(f"{i} {o}" for i, o in etic["indisponibles"])
        textes.extend(f"{i} {o}" for i, o in etic["disponibles"])
        assert not any("venir" in texte for texte in textes)
        assert any("P1.4" in texte for texte in textes)
        assert any("P1.3" in texte for texte in textes)
        assert etic["indisponibles"]

    def test_pdf_etic_concorde_avec_service(self, db, ctx):
        # R05 : mouvements d'amortissements et statuts dans le PDF.
        from io import BytesIO

        from pypdf import PdfReader

        from app.services import pdf_documents as docs

        _ecriture(db, ctx, [
            {"account_number": "6193", "debit": "1500"},
            {"account_number": "2834", "credit": "1500"},
        ], "Dotation")
        etic = synthese.notes_etic(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        note4 = next(n for n in etic["notes"] if n["numero"] == 4)
        contenu = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(BytesIO(
                docs.pdf_etic(db, ctx["company"], 2026))).pages
        )
        assert "Mouvements des amortissements" in contenu
        assert docs.format_montant(note4["mouvements"]["total"]) in contenu
        assert "INFORMATIONS NON DISPONIBLES" in contenu
        assert "venir" not in contenu

    def test_note_10_distingue_l_instance_1181(self, db, ctx):
        _ecriture(
            db, ctx,
            [
                {"account_number": "5141", "debit": "75900"},
                {"account_number": "1181", "credit": "75900"},
            ],
            "Instance",
        )
        etic = synthese.notes_etic(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        note10 = next(n for n in etic["notes"] if n["numero"] == 10)
        lignes = {libelle: montant for libelle, montant in note10["lignes"]}
        assert lignes["dont resultats en instance d'affectation (1181/1189, CGNC)"] == Decimal(
            "75900.00"
        )


# ---------------------------------------------------------------------------
# R02 : virement 1191/1199 vers 1181/1189 (CGNC, non-affectation)
# ---------------------------------------------------------------------------
class TestVirementNonAffecte:
    def _cloture_2025(self, db, ctx, lignes_2025):
        get_or_create_fiscal_year(db, ctx["company"], 2025)
        if lignes_2025:
            _ecriture(db, ctx, lignes_2025, "Resultat 2025",
                      jour=date(2025, 6, 30), annee=2025)
        return closing_service.cloturer_exercice(
            db, ctx["company"], 2025, user_id=ctx["user"].id,
            generer_ouverture=True,
        )

    def _soldes_2026(self, db, ctx):
        return {
            l["account_number"]: l["solde"]
            for l in reporting.movements(db, ctx["company"].id, DEBUT_2026, FIN_2026)
        }

    def test_virement_benefice_1191_vers_1181(self, db, ctx):
        self._cloture_2025(db, ctx, [
            {"account_number": "5141", "debit": "1200"},
            {"account_number": "7111", "credit": "1000"},
            {"account_number": "4455", "credit": "200"},
        ])
        resultat = closing_service.virer_resultat_non_affecte(
            db, ctx["company"], 2026, user_id=ctx["user"].id
        )
        assert resultat["montant"] == Decimal("1000.00")
        assert resultat["sens"] == "benefice"
        assert resultat["reference"] == "VIR-2026-1181"
        soldes = self._soldes_2026(db, ctx)
        assert soldes["1181"] == Decimal("-1000.00")
        assert soldes.get("1191", Decimal("0")) == Decimal("0")

    def test_virement_perte_1199_vers_1189(self, db, ctx):
        self._cloture_2025(db, ctx, [
            {"account_number": "6111", "debit": "500"},
            {"account_number": "5141", "credit": "500"},
        ])
        resultat = closing_service.virer_resultat_non_affecte(
            db, ctx["company"], 2026, user_id=ctx["user"].id
        )
        assert resultat["montant"] == Decimal("500.00")
        assert resultat["sens"] == "perte"
        soldes = self._soldes_2026(db, ctx)
        assert soldes["1189"] == Decimal("500.00")
        assert soldes.get("1199", Decimal("0")) == Decimal("0")

    def test_refuse_si_n1_ouvert(self, db, ctx):
        get_or_create_fiscal_year(db, ctx["company"], 2025)
        with pytest.raises(AccountingError, match="encore ouvert"):
            closing_service.virer_resultat_non_affecte(db, ctx["company"], 2026)

    def test_refuse_si_n1_absent(self, db, ctx):
        with pytest.raises(AccountingError, match="n'existe pas"):
            closing_service.virer_resultat_non_affecte(db, ctx["company"], 2026)

    def test_refuse_si_rien_a_virer(self, db, ctx):
        self._cloture_2025(db, ctx, [])
        with pytest.raises(AccountingError, match="aucun solde"):
            closing_service.virer_resultat_non_affecte(db, ctx["company"], 2026)

    def test_refuse_doublon(self, db, ctx):
        self._cloture_2025(db, ctx, [
            {"account_number": "5141", "debit": "1200"},
            {"account_number": "7111", "credit": "1000"},
            {"account_number": "4455", "credit": "200"},
        ])
        closing_service.virer_resultat_non_affecte(db, ctx["company"], 2026)
        with pytest.raises(AccountingError, match="aucun solde"):
            closing_service.virer_resultat_non_affecte(db, ctx["company"], 2026)
        _ecriture(db, ctx, [
            {"account_number": "5141", "debit": "100"},
            {"account_number": "1191", "credit": "100"},
        ], "Reprise manuelle")
        with pytest.raises(AccountingError, match="existe deja"):
            closing_service.virer_resultat_non_affecte(db, ctx["company"], 2026)

    def test_refuse_soldes_incoherents(self, db, ctx):
        self._cloture_2025(db, ctx, [])
        _ecriture(db, ctx, [
            {"account_number": "5141", "debit": "100"},
            {"account_number": "1191", "credit": "100"},
        ], "Report manuel")
        _ecriture(db, ctx, [
            {"account_number": "1199", "debit": "50"},
            {"account_number": "5141", "credit": "50"},
        ], "Report manuel contradictoire")
        with pytest.raises(AccountingError, match="incoherente"):
            closing_service.virer_resultat_non_affecte(db, ctx["company"], 2026)


# ---------------------------------------------------------------------------
# ANO-DEMO-010 : tableau de financement CGNC
# ---------------------------------------------------------------------------
class TestFinancement:
    def test_coherence_masses_et_mention_creation(self, db, ctx):
        _ecriture(
            db, ctx,
            [
                {"account_number": "5141", "debit": "100000"},
                {"account_number": "1111", "credit": "100000"},
            ],
            "Capital",
        )
        financement = synthese.tableau_financement(db, ctx["company"].id, 2026)
        assert financement["coherent"] is True
        assert financement["ecart_tn"] == Decimal("0.00")
        assert (
            financement["delta_tresorerie"]
            == financement["delta_fonds_roulement"] - financement["delta_bfr"]
        )
        assert "creation" in financement["mention"]

    def test_ecran_et_pdf_financement(self, client):
        _connecter(client)
        ecran = client.get("/etats/financement?year=2026")
        assert ecran.status_code == 200
        assert "Financement" in ecran.text
        pdf = client.get("/etats/financement/pdf?year=2026")
        assert pdf.status_code == 200
        assert pdf.content.startswith(b"%PDF")

    def test_financement_avec_cession_coherent(self, db, ctx):
        # R05 : cycle reel complet (fiche P1.2 comptabilisee, dotation, cession
        # avec plus-value) : l'ecart masses/flux reste nul, TN verifiee.
        from app.services import assets as assets_service

        _ecriture(db, ctx, [
            {"account_number": "5141", "debit": "100000"},
            {"account_number": "1111", "credit": "100000"},
        ], "Capital")
        bien = assets_service.creer_immobilisation(
            db, company=ctx["company"], label="Machine test",
            account_number="2340", acquisition_date=date(2026, 1, 10),
            valeur_origine="60000", duree_annees=5,
            service_date=date(2026, 1, 10), comptabiliser=True,
            compte_contrepartie="4411", user_id=ctx["user"].id,
        )
        assets_service.comptabiliser_dotation(
            db, bien, 2026, user_id=ctx["user"].id,
            date_ecriture=date(2026, 12, 31),
        )
        assets_service.ceder_immobilisation(
            db, bien, date_cession=date(2026, 9, 15), prix="50000",
            tva_taux="0", regulariser_tva=False, user_id=ctx["user"].id,
        )
        financement = synthese.tableau_financement(db, ctx["company"].id, 2026)
        assert financement["ecart_fr_masses_flux"] == Decimal("0.00")
        assert financement["coherent"] is True
        ressources = dict(financement["lignes_ressources"])
        assert ressources["Cessions d'immobilisations (prix de cession)"] == Decimal(
            "50000.00"
        )

    def test_financement_pdf_concorde_avec_service(self, db, ctx):
        from io import BytesIO

        from pypdf import PdfReader

        from app.services import pdf_documents as docs

        _ecriture(db, ctx, [
            {"account_number": "5141", "debit": "100000"},
            {"account_number": "1111", "credit": "100000"},
        ], "Capital")
        financement = synthese.tableau_financement(db, ctx["company"].id, 2026)
        contenu = "\n".join(
            page.extract_text() or ""
            for page in PdfReader(BytesIO(
                docs.pdf_financement(db, ctx["company"], 2026))).pages
        )
        assert docs.format_montant(financement["total_ressources"]) in contenu
        assert docs.format_montant(financement["total_emplois"]) in contenu
        assert docs.format_montant(financement["delta_tresorerie"]) in contenu
        assert "Autofinancement" in contenu
        assert "BESOIN DE FINANCEMENT GLOBAL" in contenu


# ---------------------------------------------------------------------------
# Securite : role Lecture seule sans ecriture (routes directes comprises)
# ---------------------------------------------------------------------------
# Inventaire exhaustif des routes d'ecriture web (R03) : 30 routes a garde
# `exiger_ecriture` (403) + 3 actions factures a refus par redirection
# (303 + level=error) + 10 routes a garde renforcee historique (403).
# Toute nouvelle route POST non protegee fait echouer l'inventaire.
ROUTES_LECTEUR_403 = [
    ("/tiers/nouveau", {"kind": "client", "name": "X"}),
    ("/factures/nouvelle", {"invoice_type": "vente"}),
    ("/ecritures/nouvelle", {}),
    ("/ecritures/999999/valider", {}),
    ("/ecritures/999999/extourner", {}),
    ("/comptes/nouveau", {"number": "9999"}),
    ("/immobilisations/nouvelle", {}),
    ("/immobilisations/dotations", {}),
    ("/immobilisations/X/doter", {}),
    ("/immobilisations/X/ceder", {}),
    ("/immobilisations/X/rebut", {}),
    ("/rapprochement/importer", {}),
    ("/rapprochement/999/auto", {}),
    ("/rapprochement/lignes/999/rapprocher", {}),
    ("/rapprochement/lignes/999/de-rapprocher", {}),
    ("/stocks/article", {"reference": "X"}),
    ("/stocks/X/mouvement", {}),
    ("/stocks/stock-final", {}),
    ("/greffe/dossier", {}),
    ("/greffe/999/pieces/generer", {}),
    ("/greffe/999/pieces", {}),
    ("/greffe/999/pieces/X/supprimer", {}),
    ("/greffe/999/etat", {"etat": "X"}),
    ("/greffe/999/paiement", {}),
    ("/greffe/999/certificat", {}),
    ("/greffe/999/amende", {}),
    ("/paie/salarie", {}),
    ("/paie/preparer", {}),
    ("/paie/valider", {}),
    ("/paie/payer", {}),
    ("/parametres/societe", {"name": "X"}),
    ("/parametres/exercices/nouveau", {"year": "2027"}),
    ("/parametres/exercices/2027/closed", {}),
    ("/parametres/utilisateurs", {"email": "x@y.ma", "password": "MotDePasse123"}),
    ("/audit/sceller", {}),
    ("/parametres/exercices/2027/cloturer", {}),
    ("/parametres/exercices/2027/verrouiller", {"motif": "motif de test trace"}),
    ("/parametres/verrous/999/deverrouiller", {"motif": "motif de test trace"}),
    ("/liasse/enregistrer", {"year": "2026"}),
    ("/liasse/depot", {"year": "2026"}),
]
class TestLectureSeuleSansEcriture:
    def _lecteur(self, db, ctx, email="demo04.lecteur@test.ma"):
        create_user(
            db, email, "MotDePasse123", full_name=email,
            roles=("LECTEUR",), company=ctx["company"],
        )
        db.commit()
        return email

    def _instantane(self, db, ctx):
        from sqlalchemy import func, select

        from app.models import (
            Asset,
            Employee,
            Entry,
            GreffeDeposit,
            Invoice,
            PayrollRun,
            StockItem,
            StockMovement,
            TaxDeclaration,
            ThirdParty,
            User,
        )

        modeles = (ThirdParty, Invoice, Entry, Asset, StockItem, StockMovement,
                   GreffeDeposit, Employee, PayrollRun, TaxDeclaration, User)
        return {
            modele.__name__: db.execute(
                select(func.count()).select_from(modele)
            ).scalar_one()
            for modele in modeles
        }

    def test_inventaire_ecriture_web_protege(self):
        # R03 : chaque route d'ecriture web porte la garde (dependance ou
        # garde renforcee historique en ligne) ; une route oubliee echoue ici.
        import inspect

        from app.main import app
        from app.web.deps import exiger_ecriture

        sans_garde = []
        for route in app.routes:
            methodes = set(getattr(route, "methods", None) or set())
            if not methodes & {"POST", "PUT", "PATCH", "DELETE"}:
                continue
            chemin = getattr(route, "path", "")
            if chemin.startswith("/api") or chemin in (
                "/connexion", "/deconnexion", "/demande-acces", "/verifier-email", "/invitation",
                "/mot-de-passe-oublie", "/reinitialiser", "/mfa/enroler/autoriser",
                "/mfa/enroler/confirmer", "/mfa/codes/renouveler", "/mfa/verifier",
                "/mfa/recuperation", "/mfa/desactiver", "/sessions/{jti}/revoquer",
            ):
                continue
            dependances = getattr(getattr(route, "dependant", None), "dependencies", [])
            if any(getattr(d, "call", None) is exiger_ecriture or "exiger_action.<locals>.dependency" in getattr(getattr(d, "call", None), "__qualname__", "") for d in dependances):
                continue
            source = inspect.getsource(getattr(route, "endpoint"))
            if "role_codes" in source:
                continue
            sans_garde.append(f"{sorted(methodes)} {chemin}")
        assert sans_garde == []

    def test_inventaire_ecriture_api_protege(self):
        # R03 : chaque route d'ecriture API exige ses roles (aucun contournement).
        from app.main import app

        sans_garde = []
        for route in app.routes:
            methodes = set(getattr(route, "methods", None) or set())
            if not methodes & {"POST", "PUT", "PATCH", "DELETE"}:
                continue
            chemin = getattr(route, "path", "")
            if not chemin.startswith("/api") or chemin in (
                "/api/auth/token", "/api/auth/mfa/verify", "/api/auth/mfa/recover",
            ):
                continue
            dependances = getattr(getattr(route, "dependant", None), "dependencies", [])
            if any("require_roles" in getattr(getattr(d, "call", None), "__qualname__", "")
                   for d in dependances):
                continue
            sans_garde.append(f"{sorted(methodes)} {chemin}")
        assert sans_garde == []

    @pytest.mark.parametrize("route,donnees", ROUTES_LECTEUR_403)
    def test_lecteur_refuse_403(self, db, ctx, client, route, donnees):
        self._lecteur(db, ctx)
        _connecter(client, "demo04.lecteur@test.ma")
        reponse = client.post(route, data=donnees, follow_redirects=False)
        assert reponse.status_code == 403, f"{route} -> {reponse.status_code}"

    def _facture_brouillon(self, db, ctx):
        from datetime import date as _date

        from app.services import invoicing as _facturation
        from app.services import parties as _tiers

        partenaire = _tiers.create_third_party(
            db, company=ctx["company"], kind="client", name="Client Refus",
            ice="012345678000077",
        )
        facture = _facturation.create_invoice(
            db, company=ctx["company"], invoice_type="vente", partner=partenaire,
            invoice_date=_date(2026, 6, 15),
            lines=[{"designation": "Prestation", "quantity": 1,
                    "unit_price": 1000, "vat_rate": 20}],
        )
        db.commit()
        return facture

    @pytest.mark.parametrize(
        "action,donnees",
        [("valider", {}), ("regler", {"amount": "100"}), ("annuler", {"reason": "test"})],
    )
    def test_lecteur_refuse_redirection_erreur(self, db, ctx, client, action, donnees):
        # Facture existante : le refus provient du role, pas de la recherche.
        self._lecteur(db, ctx)
        facture = self._facture_brouillon(db, ctx)
        _connecter(client, "demo04.lecteur@test.ma")
        reponse = client.post(f"/factures/{facture.id}/{action}", data=donnees,
                              follow_redirects=False)
        assert reponse.status_code == 403, f"{action} -> {reponse.status_code}"
        db.refresh(facture)
        assert facture.status == "draft"

    def test_lecteur_balayage_sans_effet_de_bord(self, db, ctx, client):
        self._lecteur(db, ctx)
        facture = self._facture_brouillon(db, ctx)
        _connecter(client, "demo04.lecteur@test.ma")
        avant = self._instantane(db, ctx)
        for route, donnees in ROUTES_LECTEUR_403:
            reponse = client.post(route, data=donnees, follow_redirects=False)
            assert reponse.status_code == 403, f"{route} -> {reponse.status_code}"
        for action, donnees in (("valider", {}), ("regler", {"amount": "100"}),
                                ("annuler", {"reason": "test"})):
            reponse = client.post(f"/factures/{facture.id}/{action}", data=donnees,
                                  follow_redirects=False)
            assert reponse.status_code == 403, f"{action} -> {reponse.status_code}"
        assert self._instantane(db, ctx) == avant
        db.refresh(facture)
        assert facture.status == "draft"

    def test_lecteur_conserve_la_lecture(self, db, ctx, client):
        self._lecteur(db, ctx)
        _connecter(client, "demo04.lecteur@test.ma")
        for url in ("/", "/etats/bilan", "/etats/cpc", "/etats/esg", "/etats/etic",
                    "/etats/financement", "/tva", "/etats/balance"):
            reponse = client.get(url)
            assert reponse.status_code == 200, f"{url} -> {reponse.status_code}"

    def test_roles_redacteurs_conservent_l_ecriture(self, db, ctx, client):
        for email, role in (("demo04.comptable@test.ma", "COMPTABLE"),
                            ("demo04.caissier@test.ma", "CAISSIER"),
                            ("demo04.commercial@test.ma", "COMMERCIAL")):
            create_user(db, email, "MotDePasse123", full_name=email,
                        roles=(role,), company=ctx["company"])
        db.commit()
        for email in ("demo04.comptable@test.ma", "demo04.caissier@test.ma",
                      "demo04.commercial@test.ma"):
            _connecter(client, email)
            reponse = client.post(
                "/tiers/nouveau",
                data={"kind": "client", "name": f"Client {email}",
                      "ice": "012345678000099"},
                follow_redirects=False,
            )
            assert reponse.status_code == 303, f"{email} -> {reponse.status_code}"

    def test_gardes_renforcees_preservees(self, db, ctx, client):
        # Les routes sensibles restent reservees (pas d'autorisation excessive).
        create_user(db, "demo04.comptable2@test.ma", "MotDePasse123",
                    full_name="c", roles=("COMPTABLE",), company=ctx["company"])
        db.commit()
        _connecter(client, "demo04.comptable2@test.ma")
        for route, donnees in (("/parametres/exercices/2027/cloturer", {}),
                               ("/parametres/utilisateurs",
                                {"email": "x@y.ma", "password": "MotDePasse123"}),
                               ("/parametres/societe", {"name": "X"})):
            reponse = client.post(route, data=donnees, follow_redirects=False)
            assert reponse.status_code == 403, f"{route} -> {reponse.status_code}"

    def test_lecteur_refuse_api(self, db, ctx, client):
        # Pas de contournement par l'API REST (JSON 403, gardes historiques).
        create_user(db, "demo04.lecteurapi@test.ma", "MotDePasse123",
                    full_name="l", roles=("LECTEUR",), company=ctx["company"])
        db.commit()
        jeton = client.post(
            "/api/auth/token",
            data={"username": "demo04.lecteurapi@test.ma", "password": "MotDePasse123"},
        )
        assert jeton.status_code == 200, jeton.text
        entetes = {"Authorization": f"Bearer {jeton.json()['access_token']}"}
        for route in ("/api/invoices", "/api/entries"):
            reponse = client.post(route, headers=entetes, json={})
            assert reponse.status_code == 403, f"{route} -> {reponse.status_code}"

    def test_routes_cloturer_verrouiller_atteintes(self, db, ctx, client):
        # R03 : les routes dediees ne sont plus masquees par /{year}/{statut}
        # (boutons "Cloturer + a-nouveaux" et "Verrouiller" de l'ecran).
        from urllib.parse import unquote_plus

        _connecter(client)
        reponse = client.post("/parametres/exercices/2026/cloturer",
                              data={}, follow_redirects=False)
        assert reponse.status_code == 303, reponse.text
        # Message du handler dedie (parenthese), pas du generique /{statut}.
        assert "clôturé (résultat" in unquote_plus(reponse.headers.get("location", ""))
        reponse = client.post("/parametres/exercices/2026/verrouiller",
                              data={"motif": "motif de verrou trace"},
                              follow_redirects=False)
        assert reponse.status_code == 303, reponse.text
        assert "Statut invalide" not in reponse.headers.get("location", "")


# ---------------------------------------------------------------------------
# Identite DEMO + page de connexion
# ---------------------------------------------------------------------------
class TestIdentiteDemo:
    def test_is_demo_fail_closed(self, monkeypatch):
        monkeypatch.delenv("LACOMPTA_ENV", raising=False)
        monkeypatch.delenv("DEMO_INSTANCE_ID", raising=False)
        assert settings.is_demo is False
        monkeypatch.setenv("LACOMPTA_ENV", "demo")
        assert settings.is_demo is False
        monkeypatch.setenv("DEMO_INSTANCE_ID", "lacompta-demo")
        assert settings.is_demo is True

    def test_aucune_mention_demo_par_defaut(self, client):
        _connecter(client)
        page = client.get("/")
        assert "demo-banner" not in page.text
        assert "LACOMPTA.MA" not in page.text

    def test_bandeau_demo_permanent(self, client, monkeypatch):
        monkeypatch.setenv("LACOMPTA_ENV", "demo")
        monkeypatch.setenv("DEMO_INSTANCE_ID", "lacompta-demo")
        _connecter(client)
        page = client.get("/")
        assert "demo-banner" in page.text
        assert "LACOMPTA.MA" in page.text
        assert "fictives" in page.text

    def test_connexion_sans_instructions_techniques(self, client):
        page = client.get("/connexion")
        assert page.status_code == 200
        assert "python -m app.db.seed" not in page.text
        assert "Se connecter" in page.text


# ---------------------------------------------------------------------------
# Recette DEMO 2026 : valeurs de controle de la mission (oracle independant)
# ---------------------------------------------------------------------------
@pytest.fixture()
def demo04(db: Session) -> dict:
    """Dataset DEMO complet en memoire (verifie par l'oracle statique)."""
    return demo_seed.seed_demo(db, demo_seed.generate_ephemeral_passwords(), verify=True)


@pytest.mark.usefixtures("demo04")
class TestRecetteDemo2026:
    def test_bilan_brut_net_et_total(self, db: Session, demo04):
        company_id = demo04["company_id"]
        bilan = synthese.bilan_normal(db, company_id, DEBUT_2026, FIN_2026)
        brut_23 = next(
            p["solde"] for p in bilan["actif"] if p["racine"] == "23"
        )
        assert brut_23 == Decimal("90000.00")
        assert bilan["total_deductions"] == Decimal("27000.00")
        assert brut_23 - bilan["total_deductions"] == Decimal("63000.00")
        assert bilan["actif_net"] == Decimal("441580.00")
        assert bilan["total_passif_avec_resultat"] == Decimal("441580.00")
        assert bilan["total_capitaux_propres"] == Decimal("305740.00")
        assert bilan["equilibre"] is True
        comptes_passif = {
            c["compte"] for poste in bilan["passif"] for c in poste["comptes"]
        }
        assert "2834" not in comptes_passif

    def test_1181_instance_et_resultat_courant_distincts(self, db: Session, demo04):
        company_id = demo04["company_id"]
        lignes = {
            l["account_number"]: l["solde"]
            for l in reporting.movements(db, company_id, DEBUT_2026, FIN_2026)
        }
        # R02 : resultat 2025 non affecte vire en 1181, 1191 solde.
        assert lignes["1181"] == Decimal("-75900.00")
        assert lignes.get("1191", Decimal("0")) == Decimal("0")
        cpc = reporting.income_statement(db, company_id, DEBUT_2026, FIN_2026)
        assert cpc["resultat"] == Decimal("79840.00")
        etic = synthese.notes_etic(db, company_id, DEBUT_2026, FIN_2026)
        note10 = next(n for n in etic["notes"] if n["numero"] == 10)
        lignes10 = {libelle: montant for libelle, montant in note10["lignes"]}
        assert lignes10[
            "dont resultats en instance d'affectation (1181/1189, CGNC)"
        ] == Decimal("75900.00")

    def test_virement_1181_tracable_sans_affectation(self, db: Session, demo04):
        # R02 : cloture 2025, AN2025 (reference), 2026 ouvert jamais rouvert,
        # virement VIR-2026-1181 equilibre, aucune decision d'affectation.
        from sqlalchemy import select

        from app.models import AuditLog, Entry, FiscalYear

        company_id = demo04["company_id"]
        statuts = {
            r.year: r.status
            for r in db.execute(
                select(FiscalYear).where(FiscalYear.company_id == company_id)
            ).scalars().all()
        }
        assert statuts == {2025: "closed", 2026: "open"}
        ouverture = db.execute(
            select(Entry).where(
                Entry.company_id == company_id, Entry.reference == "AN2025"
            )
        ).scalar_one()
        assert ouverture.entry_date == date(2026, 1, 1)
        assert ouverture.is_balanced
        virement = db.execute(
            select(Entry).where(
                Entry.company_id == company_id, Entry.reference == "VIR-2026-1181"
            )
        ).scalar_one()
        assert virement.entry_date == date(2026, 1, 2)
        assert virement.is_balanced
        assert virement.status == "validated"
        assert {l.account_number for l in virement.lines} == {"1191", "1181"}
        reouvertures = db.execute(
            select(AuditLog).where(
                AuditLog.company_id == company_id,
                AuditLog.action == "FISCAL_YEAR_REOPENED",
            )
        ).scalars().all()
        assert reouvertures == []
        mouvements_2026 = {
            l["account_number"]
            for l in reporting.movements(db, company_id, DEBUT_2026, FIN_2026)
        }
        # Aucune reserve, distribution, RAN ou dividende decide.
        assert mouvements_2026.isdisjoint({"1119", "1140", "1161", "4465"})

    def test_esg_soldes_et_caf(self, db: Session, demo04):
        company_id = demo04["company_id"]
        esg = synthese.etat_soldes_gestion(db, company_id, DEBUT_2026, FIN_2026)
        assert esg["marge_brute"] == Decimal("329000.00")
        assert esg["valeur_ajoutee"] == Decimal("287600.00")
        assert esg["ebe"] == Decimal("114800.00")
        assert esg["resultat_exploitation"] == Decimal("99800.00")
        assert esg["resultat_courant"] == Decimal("99800.00")
        assert esg["resultat_net"] == Decimal("79840.00")
        assert esg["coherent_avec_cpc"] is True
        caf = synthese.capacite_autofinancement(
            db, company_id, DEBUT_2026, FIN_2026, esg=esg
        )
        assert caf["caf"] == Decimal("94840.00")
        assert caf["autofinancement"] == Decimal("94840.00")

    def test_etic_immobilisations_sans_doublons(self, db: Session, demo04):
        company_id = demo04["company_id"]
        etic = synthese.notes_etic(db, company_id, DEBUT_2026, FIN_2026)
        note2 = next(n for n in etic["notes"] if n["numero"] == 2)
        montants = {ligne[1]: ligne[2] for ligne in note2["lignes"]}
        assert montants["Valeur brute d'ouverture au 01/01/2026"] == Decimal("60000.00")
        assert note2["total"] == Decimal("90000.00")
        codes = [ligne[0] for ligne in note2["lignes"] if ligne[0].strip()]
        assert sorted(codes) == ["IMM-002"]
        assert montants["Ecart fiches / comptabilite"] == Decimal("0.00")

    def test_etic_amortissements_mouvements(self, db: Session, demo04):
        company_id = demo04["company_id"]
        etic = synthese.notes_etic(db, company_id, DEBUT_2026, FIN_2026)
        note4 = next(n for n in etic["notes"] if n["numero"] == 4)
        mouv = {ligne[0]: ligne[1] for ligne in note4["mouvements"]["lignes"]}
        assert mouv["Amortissements cumules d'ouverture au 01/01/2026 (28x)"] == Decimal(
            "12000.00"
        )
        assert mouv["Dotations de l'exercice constatees (619x)"] == Decimal("15000.00")
        assert note4["mouvements"]["total"] == Decimal("27000.00")
        assert mouv["Ecart calcul / comptabilite"] == Decimal("0.00")

    def test_cpc_detaille_et_comparatif(self, db: Session, demo04):
        company_id = demo04["company_id"]
        cpc = synthese.cpc_detaille(db, company_id, DEBUT_2026, FIN_2026)
        assert cpc["resultat_avant_impot"] == Decimal("99800.00")
        assert cpc["impot_sur_resultats"] == Decimal("19960.00")
        assert cpc["resultat_net"] == Decimal("79840.00")
        assert cpc["comparatif_n_1"]["exercice"] == 2025
        assert cpc["comparatif_n_1"]["resultat_net"] == Decimal("75900.00")

    def test_financement_coherent(self, db: Session, demo04):
        company_id = demo04["company_id"]
        financement = synthese.tableau_financement(db, company_id, 2026)
        assert financement["coherent"] is True
        assert (
            financement["delta_tresorerie"]
            == financement["delta_fonds_roulement"] - financement["delta_bfr"]
        )
        assert financement["ecart_fr_masses_flux"] == Decimal("0.00")

    def test_regime_tva_mensuel_coherent(self, db: Session, demo04):
        from app.models import Company

        company = db.get(Company, demo04["company_id"])
        assert company.vat_regime == "mensuel"
        _d, _f, libelle, mois, trimestre = current_vat_period(
            company.vat_regime, 2026, today=date(2026, 11, 29)
        )
        assert libelle == "mois 11/2026"
        assert (mois, trimestre) == ("11", "")
