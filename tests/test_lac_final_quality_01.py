"""LAC-FINAL-QUALITY-01 — journal d'audit pagine, ETIC sans total mixte, a-nouveaux prouves.

Chaque test verrouille une regle de la passe qualite finale :

- **Journal d'audit** : la pagination est **serveur**, stable (aucune ligne perdue
  ni dupliquee entre deux pages), bornee (page hors limites ramenee dans les
  bornes reelles, taille de page hors liste ramenee au defaut) et partage
  **exactement** les criteres de l'ecran, du comptage et de l'export CSV.
- **ETIC note 4** : un stock (amortissements cumules 28x/29x, bilan) et un flux
  (dotations 619x, CPC) ne sont jamais additionnes dans un meme total ; chacun a
  son sous-total et le total est nomme.
- **A-nouveaux** : « non applicable » (premier exercice) n'est affirme que si
  **aucun mouvement anterieur a l'exercice** n'existe ; sinon l'etat reste
  « absente » (a generer), donc une action, pas une certification de completude.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from html import unescape

from app.core.audit import log_action
from app.db.seed import get_or_create_fiscal_year
from app.models import Entry
from app.services import audit_trail as piste
from app.services import closing as cloture
from app.services import etats_synthese
from app.services.accounting import create_entry, get_journal

CONNEXION = {"email": "admin@test.ma", "password": "MotDePasse123"}
ANNEE = 2026
ACTION = "TEST_QUALITE_01"


# ---------------------------------------------------------------------------
# Outils communs
# ---------------------------------------------------------------------------
def _journal_test(db, ctx, nombre: int, *, action: str = ACTION) -> None:
    """Ecrit ``nombre`` entrees d'audit horodatees dans l'ordre, puis valide."""
    for index in range(nombre):
        log_action(
            db,
            action,
            "test_objet",
            entity_id=index,
            user_id=ctx["user"].id,
            company_id=ctx["company"].id,
            # « nom » est une donnee personnelle : elle doit ressortir masquee.
            payload={"index": index, "nom": "Belyazid"},
        )
    db.commit()


def _ecriture(db, ctx, lignes: list[dict], *, jour: date, label: str):
    """Passe une ecriture validee dans l'exercice de test."""
    exercice = get_or_create_fiscal_year(db, ctx["company"], jour.year)
    ecriture = create_entry(
        db,
        company_id=ctx["company"].id,
        fiscal_year=exercice,
        journal=get_journal(db, ctx["company"].id, "OD"),
        entry_date=jour,
        label=label,
        lines=lignes,
        validate=True,
    )
    db.commit()
    return ecriture


def _connecter(client) -> None:
    client.post("/connexion", data=CONNEXION, follow_redirects=False)



# ---------------------------------------------------------------------------
# Journal d'audit — pagination serveur et criteres partages
# ---------------------------------------------------------------------------
def test_journal_audit_pagination_sans_ligne_perdue_ni_dupliquee(db, ctx):
    """Les pages successives couvrent le journal une fois et une seule."""
    _journal_test(db, ctx, 60)
    company_id = ctx["company"].id

    page1 = piste.page_journal(db, page=1, par_page=25, company_id=company_id, action=ACTION)
    page2 = piste.page_journal(db, page=2, par_page=25, company_id=company_id, action=ACTION)
    page3 = piste.page_journal(db, page=3, par_page=25, company_id=company_id, action=ACTION)

    assert page1["total"] == page2["total"] == page3["total"] == 60
    assert page1["nb_pages"] == 3
    assert (page1["debut"], page1["fin"]) == (1, 25)
    assert (page2["debut"], page2["fin"]) == (26, 50)
    assert (page3["debut"], page3["fin"]) == (51, 60)
    assert page1["precedente"] is None and page1["suivante"] == 2
    assert page3["suivante"] is None and page3["precedente"] == 2

    identifiants = [entree.id for page in (page1, page2, page3) for entree in page["lignes"]]
    assert len(identifiants) == 60
    assert len(set(identifiants)) == 60


def test_journal_audit_page_et_taille_hors_bornes_sont_ramenees(db, ctx):
    """Aucune page vide trompeuse : page et taille sont bornees aux valeurs reelles."""
    _journal_test(db, ctx, 12)

    hors_page = piste.page_journal(
        db, page=99, par_page=25, company_id=ctx["company"].id, action=ACTION
    )
    assert hors_page["page"] == 1
    assert len(hors_page["lignes"]) == 12
    assert hors_page["suivante"] is None

    hors_taille = piste.page_journal(
        db, page=1, par_page=7, company_id=ctx["company"].id, action=ACTION
    )
    assert hors_taille["par_page"] == piste.PAGE_JOURNAL_DEFAUT
    assert hors_taille["total"] == 12


def test_journal_audit_meme_perimetre_ecran_compte_export(db, ctx):
    """Un seul jeu de criteres : ce qui est compte est ce qui est exporte."""
    _journal_test(db, ctx, 30)
    _journal_test(db, ctx, 5, action="AUTRE_ACTION_01")
    company_id = ctx["company"].id

    total = piste.compte_journal(db, company_id=company_id, action=ACTION)
    assert total == 30
    assert piste.compte_journal(db, company_id=company_id) == 35

    csv_filtre = piste.export_journal_csv(db, company_id=company_id, action=ACTION)
    lignes = csv_filtre.lstrip("\ufeff").splitlines()
    assert len(lignes) == total + 1  # en-tete + une ligne par entree
    assert "AUTRE_ACTION_01" not in csv_filtre
    # Minimisation loi 09-08 : la donnee personnelle n'est pas exportee en clair.
    assert "Belyazid" not in csv_filtre
    assert piste.MASQUE in csv_filtre


def test_ecran_audit_pagine_et_exporte_le_perimetre_filtre(client, db, ctx):
    """`/audit` pagine cote serveur et `/audit/export` reprend les memes filtres."""
    _journal_test(db, ctx, 30)
    _connecter(client)

    page = client.get(f"/audit?action={ACTION}&par_page=25&page=2")
    assert page.status_code == 200, page.text[:300]
    assert "Entrées 26 à 30 sur 30" in page.text
    assert "page 2 / 2" in page.text
    assert "Belyazid" not in page.text

    export = client.get(f"/audit/export?action={ACTION}")
    assert export.status_code == 200, export.text[:300]
    assert export.headers["content-type"].startswith("text/csv")
    assert len(export.text.lstrip("\ufeff").splitlines()) == 31
    assert "Belyazid" not in export.text
    assert piste.MASQUE in export.text


# ---------------------------------------------------------------------------
# ETIC — un stock n'est jamais additionne a un flux
# ---------------------------------------------------------------------------
def _note(etic: dict, numero: int) -> dict:
    return next(note for note in etic["notes"] if note["numero"] == numero)


def _dotation(db, ctx) -> None:
    """Dotation de l'exercice : charge 6193 au debit, amortissement 2811 au credit."""
    _ecriture(
        db,
        ctx,
        [
            {"account_number": "6193", "debit": Decimal("1000"), "credit": Decimal("0")},
            {"account_number": "2811", "debit": Decimal("0"), "credit": Decimal("1000")},
        ],
        jour=date(ANNEE, 6, 30),
        label="Dotation amortissement",
    )


def test_etic_note_4_separe_amortissements_cumules_et_dotations(db, ctx):
    """Note 4 : total = stock au bilan (28x/29x), dotations (619x) en sous-total."""
    _dotation(db, ctx)

    etic = etats_synthese.notes_etic(
        db, ctx["company"].id, date(ANNEE, 1, 1), date(ANNEE, 12, 31)
    )
    note = _note(etic, 4)

    total_mixte = sum((ligne[2] for ligne in note["lignes"]), Decimal("0"))
    sous_totaux = dict(note["sous_totaux"])

    assert Decimal(str(note["total"])) == Decimal("-1000")  # stock crediteur seul
    assert Decimal(str(note["total"])) != Decimal(str(total_mixte))  # 0 si melange
    assert note["total_libelle"] == "Total amortissements cumules (stock bilan)"
    assert Decimal(
        str(sous_totaux["Amortissements cumules (28x) — stock au bilan"])
    ) == Decimal("-1000")
    assert Decimal(
        str(sous_totaux["Dotations aux amortissements (6191/6192/6193) — flux du CPC"])
    ) == Decimal("1000")
    assert sous_totaux["Provisions pour depreciation des immobilisations (29x)"] == 0
    assert sous_totaux["Autres dotations 619x — hors amortissements"] == 0
    # Le commentaire est rendu en texte simple : aucun markdown ne doit rester.
    assert "**" not in (note["commentaire"] or "")


def test_ecran_etic_affiche_sous_totaux_nommes_et_note_unique(client, db, ctx):
    """L'ecran ETIC nomme le total et marque « (suite) » le tableau de mouvements."""
    _dotation(db, ctx)
    _connecter(client)

    page = client.get(f"/etats/etic?year={ANNEE}")
    assert page.status_code == 200, page.text[:300]
    # Jinja2 echappe les apostrophes (`&#39;`) : on compare le texte restitue.
    texte = unescape(page.text)
    assert "Total amortissements cumules (stock bilan)" in texte
    assert "Dotations aux amortissements (6191/6192/6193) — flux du CPC" in texte
    assert "Amortissements, provisions et dotations de l'exercice (suite)" in texte
    # Le tableau de mouvements complete la note 4, il n'en cree pas une seconde.
    assert texte.count("Note 4 —") == 2
    assert "**" not in texte


# ---------------------------------------------------------------------------
# A-nouveaux — « non applicable » doit rester demontrable
# ---------------------------------------------------------------------------
def test_a_nouveaux_non_applicable_seulement_sans_mouvement_anterieur(db, ctx):
    """Un mouvement anterieur (dossier repris) rend le controle necessaire."""
    societe = ctx["company"]
    exercice = get_or_create_fiscal_year(db, societe, ANNEE)
    db.commit()

    premier = cloture.etat_a_nouveaux(db, societe, ANNEE)
    assert premier["code"] == cloture.ETAT_ANOUVEAUX_NON_APPLICABLE
    assert premier["precedent"]["existe"] is False

    # Dossier repris : une ecriture anterieure au 01/01 existe sans ligne
    # `fiscal_years` pour l'exercice precedent (soldes d'ouverture importes).
    db.add(
        Entry(
            company_id=societe.id,
            fiscal_year_id=exercice.id,
            journal_id=get_journal(db, societe.id, "OD").id,
            entry_date=date(ANNEE - 1, 12, 31),
            label="Reprise de soldes",
            status="draft",
        )
    )
    db.commit()

    repris = cloture.etat_a_nouveaux(db, societe, ANNEE)
    assert repris["code"] == cloture.ETAT_ANOUVEAUX_NON_APPLICABLE
    # Une écriture validée antérieure change la qualification, pas un brouillon.
    ancienne = db.query(Entry).filter_by(company_id=societe.id, label="Reprise de soldes").one()
    from app.models import ENTRY_STATUS_VALIDATED
    ancienne.status = ENTRY_STATUS_VALIDATED
    db.commit()
    repris = cloture.etat_a_nouveaux(db, societe, ANNEE)
    assert repris["code"] == cloture.ETAT_ANOUVEAUX_ABSENTE
    assert repris["bloquant"] is False
    # L'affirmation n'est plus une certification de completude : elle demande une
    # action tracee (generer les a-nouveaux depuis Exercices).
    assert "mouvements" in repris["explication"]
    assert "Generez les a-nouveaux" in repris["explication"]



def test_qualite_audit_recherche_et_masquage_recursif(db, ctx):
    import json
    log_action(db, ACTION, "Test", entity_id=1, company_id=ctx["company"].id,
               user_id=ctx["user"].id, payload={"details":[{"token":"dummy", "nom":"SYNTHETIQUE-PRIVATE-02", "montant":100}], "texte":"SYNTHETIQUE-PRIVATE-03"})
    db.commit()
    filtres = {"company_id":ctx["company"].id, "action":ACTION}
    assert piste.compte_journal(db, **filtres, search="SYNTHETIQUE-PRIVATE") == 0
    assert piste.compte_journal(db, **filtres, search=ACTION) == 1
    csv = piste.export_journal_csv(db, **filtres)
    assert "SYNTHETIQUE-PRIVATE" not in csv and piste.MASQUE in csv and "dummy" not in csv
    assert piste.anonymiser_payload("SYNTHETIQUE-PRIVATE") == piste.MASQUE
    assert json.loads(piste.anonymiser_payload('{"details":[{"montant":100}]}'))["details"][0]["montant"] == 100


def test_etic_distinction_provisions_non_nulles(db, ctx, monkeypatch):
    _dotation(db, ctx)
    original = etats_synthese.movements

    def mouvements_avec_provisions(*args, **kwargs):
        lignes = original(*args, **kwargs)
        if kwargs.get("prefix") is None:
            lignes = list(lignes) + [
                {"account_number": "2930", "label": "Provision test", "solde": Decimal("-300"), "account_class": 2, "debit": Decimal("0"), "credit": Decimal("300")},
                {"account_number": "6195", "label": "Dotation provision test", "solde": Decimal("300"), "account_class": 6, "debit": Decimal("300"), "credit": Decimal("0")},
            ]
        return lignes

    monkeypatch.setattr(etats_synthese, "movements", mouvements_avec_provisions)
    note = _note(etats_synthese.notes_etic(db, ctx["company"].id, date(ANNEE, 1, 1), date(ANNEE, 12, 31)), 4)
    subtotaux = dict(note["sous_totaux"])
    assert note["total"] == Decimal("-1000")
    assert subtotaux["Provisions pour depreciation des immobilisations (29x)"] == Decimal("-300")
    assert subtotaux["Autres dotations 619x — hors amortissements"] == Decimal("300")
    assert note["mouvements"]["total"] == Decimal("1000")


def test_ouverture_absente_affichage_non_applicable(client, db, ctx):
    get_or_create_fiscal_year(db, ctx["company"], ANNEE)
    db.commit()
    _connecter(client)
    page = client.get(f"/parametres/a-nouveaux?year={ANNEE}")
    assert page.status_code == 200
    import re
    texte = unescape(page.text)
    assert re.search(r'class="label">Equilibre</div>\s*<div class="value">Non applicable</div>', texte)
    assert re.search(r'class="label">Scellee</div>\s*<div class="value">Non applicable</div>', texte)
