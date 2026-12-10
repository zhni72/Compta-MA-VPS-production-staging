"""Environnement DEMO / FORMATION reproductible 2025-2026 (LAC-DEMO-02).

Dataset fictif strictement separe de la production, genere UNIQUEMENT par les
services metier reels (facturation, paie, stocks, immobilisations, cloture).
Le resultat provient des operations : AUCUNE ecriture de calibration,
AUCUN complement artificiel (ni IS, ni paie, ni total).

Scenario comptable naturel (montants HT) :
- 2025 : CA 360 000 (dont comptant TPE 120 000), achats 96 000, loyers 24 000,
  paie 144 000, autres charges 12 000, dotations 12 000, stock final 20 000,
  IS moteur de 92 000 = 16 100 (17,5 %), RN 75 900 ;
- 2026 : CA 432 000 (dont comptant 150 000), achats 108 000 (dont comptant
  40 000), loyers 26 400, paie 172 800, autres charges 15 000, dotations
  15 000 (IMM-001 12 000 + IMM-002 prorata 3 000), stock 25 000,
  IS moteur de 99 800 = 19 960, RN 79 840.

Garde-fou : trois marqueurs DEMO simultanes (le nom de la base et la valeur
d'ENVIRONMENT ne prouvent rien ; ENVIRONMENT=production est autorise pour
rester proche du runtime PROD) :
    LACOMPTA_ENV=demo, DEMO_SEED_ENABLED=true, DEMO_INSTANCE_ID=lacompta-demo

Mots de passe : un par compte via variables d'environnement (jamais en Git,
jamais affiches) ; absence en DEMO reelle = REFUS.

Utilisation :
    LACOMPTA_ENV=demo DEMO_SEED_ENABLED=true DEMO_INSTANCE_ID=lacompta-demo \\
      DEMO_ADMIN1_PASSWORD=... ... python -m app.db.demo_seed --reset
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.audit import log_action
from app.core.rates_ma import money
from app.db import seed as seed_module
from app.db.base import Base
from app.models import (
    ENTRY_STATUS_VALIDATED,
    Company,
    Entry,
    FiscalYear,
    Invoice,
    ThirdParty,
)
from app.services import accounting as accounting_service
from app.services import assets as assets_service
from app.services import closing as closing_service
from app.services import etats_synthese as etats_service
from app.services import fiscal_liasse as fiscal_service
from app.services import invoicing as invoicing_service
from app.services import parties as parties_service
from app.services import payroll as payroll_service
from app.services import reporting as reporting_service
from app.services import stocks as stocks_service

# ---------------------------------------------------------------------------
# Constantes DEMO
# ---------------------------------------------------------------------------

DEMO_COMPANY_NAME = "SOCIETE RECETTE MAROC SARL AU"
DEMO_PAIE_COMPANY_NAME = "SOCIETE DEMO PAIE SARL (fictive)"
DEMO_DATABASE_URL_ENV_VAR = "DEMO_DATABASE_URL"

BASE_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DEMO_DATABASE_URL = f"sqlite:///{(BASE_DIR / 'compta_ma_demo.db').as_posix()}"
ORACLE_PATH = BASE_DIR / "tests" / "fixtures" / "demo_oracle_2025_2026.json"

# Garde-fou : trois marqueurs exclusivement DEMO (simultanes, exacts).
DEMO_GUARD_MARKERS = (
    ("LACOMPTA_ENV", "demo"),
    ("DEMO_SEED_ENABLED", "true"),
    ("DEMO_INSTANCE_ID", "lacompta-demo"),
)

DEMO_COMPANY_FIELDS = {
    "legal_form": "SARL AU",
    "ice": "999000000000001",
    "fiscal_id": "9999999",
    "rc": "DEMO-RC-999001",
    "patente": "DEMO-PAT-999001",
    "cnss_number": "9990001",
    "address": "123 avenue de la Formation (adresse fictive)",
    "city": "Casablanca",
    "phone": "+212600000001",
    "email": "demo@lacompta.ma",
    "vat_regime": "mensuel",
    "require_ice": True,
}

DEMO_PAIE_COMPANY_FIELDS = {
    **DEMO_COMPANY_FIELDS,
    "ice": "999000000000002",
    "fiscal_id": "9999998",
    "rc": "DEMO-RC-999002",
    "email": "demo-paie@lacompta.ma",
}

# Comptes pedagogiques : (email, nom, roles, variable de mot de passe).
DEMO_USERS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("demo.admin1@lacompta.ma", "Demo Admin 1 (formation)", ("ADMIN",),
     "DEMO_ADMIN1_PASSWORD"),
    ("demo.admin2@lacompta.ma", "Demo Admin 2 (formation)", ("ADMIN",),
     "DEMO_ADMIN2_PASSWORD"),
    ("demo.comptable1@lacompta.ma", "Demo Comptable 1 (formation)", ("COMPTABLE",),
     "DEMO_COMPTABLE1_PASSWORD"),
    ("demo.comptable2@lacompta.ma", "Demo Comptable 2 (formation)", ("COMPTABLE",),
     "DEMO_COMPTABLE2_PASSWORD"),
    ("demo.lecture@lacompta.ma", "Demo Lecture (formation)", ("LECTEUR",),
     "DEMO_LECTURE_PASSWORD"),
)


class DemoGuardError(RuntimeError):
    """Refus d'execution du seed DEMO (garde-fou)."""


# ---------------------------------------------------------------------------
# Garde-fou (trois marqueurs DEMO ; ENVIRONMENT et nom de base ignores)
# ---------------------------------------------------------------------------

def ensure_demo_environment(env: dict[str, str] | None = None) -> None:
    """Exige les trois marqueurs DEMO simultanes, sinon REFUS immediat.

    Aucune lecture destructive, suppression, creation metier ni transaction
    destructive ne doit avoir lieu avant cet appel. ``ENVIRONMENT`` (y compris
    ``production``) et le nom de la base ne sont jamais des preuves.
    """
    environ = env if env is not None else os.environ
    for variable, attendu in DEMO_GUARD_MARKERS:
        if environ.get(variable) != attendu:
            raise DemoGuardError(
                f"REFUS : {variable}={environ.get(variable)!r} "
                f"(exige : {attendu!r}). Seed DEMO interdit sans les trois "
                "marqueurs LACOMPTA_ENV=demo, DEMO_SEED_ENABLED=true, "
                "DEMO_INSTANCE_ID=lacompta-demo."
            )


def resolve_demo_database_url(env: dict[str, str] | None = None) -> str:
    """URL de la base DEMO (defaut sqlite local ; le nom ne prouve rien)."""
    environ = env if env is not None else os.environ
    return (
        environ.get(DEMO_DATABASE_URL_ENV_VAR) or DEFAULT_DEMO_DATABASE_URL
    )


def get_demo_engine(
    database_url: str | None = None, env: dict[str, str] | None = None
) -> Engine:
    """Moteur sur la base DEMO (garde-fou applique d'abord)."""
    ensure_demo_environment(env)
    environ = env if env is not None else os.environ
    url = database_url or resolve_demo_database_url(environ)
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    return create_engine(url, future=True, pool_pre_ping=True, connect_args=connect_args)


def reset_demo_database(
    engine: Engine, env: dict[str, str] | None = None
) -> None:
    """Supprime et recree le schema DEMO (garde-fou re-applique)."""
    ensure_demo_environment(env)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


# ---------------------------------------------------------------------------
# Mots de passe (un par compte, jamais en Git, jamais affiches)
# ---------------------------------------------------------------------------

def resolve_demo_passwords(env: dict[str, str] | None = None) -> dict[str, str]:
    """Lit les 5 mots de passe DEMO depuis l'environnement (DEMO reelle).

    Absence ou faiblesse (< 12 caracteres) d'un mot de passe requis = REFUS.
    """
    environ = env if env is not None else os.environ
    passwords: dict[str, str] = {}
    for email, _nom, _roles, variable in DEMO_USERS:
        value = (environ.get(variable) or "").strip()
        if not value:
            raise DemoGuardError(
                f"REFUS : {variable} absent (mot de passe de {email} requis "
                "en DEMO reelle, hors depot)."
            )
        if len(value) < 12:
            raise DemoGuardError(
                f"REFUS : {variable} doit comporter au moins 12 caracteres."
            )
        passwords[email] = value
    return passwords


def generate_ephemeral_passwords() -> dict[str, str]:
    """Mots de passe ephemeres (tests automatises uniquement, jamais logges)."""
    return {
        email: f"Demo-Eph-{secrets.token_urlsafe(16)}!"
        for email, _nom, _roles, _var in DEMO_USERS
    }


def load_oracle(path: Path | None = None) -> dict:
    """Charge le fixture oracle statique (contrat independant du seed)."""
    with open(path or ORACLE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


# ---------------------------------------------------------------------------
# Helpers metier (tous via les services reels de l'application)
# ---------------------------------------------------------------------------

def _ecriture(
    db: Session,
    company: Company,
    exercice: FiscalYear,
    journal_code: str,
    jour: date,
    libelle: str,
    lignes: list[dict],
    user_id: int | None = None,
    reference: str | None = None,
    source: str = "manual",
) -> Entry:
    """Ecriture equilibree creee ET validee par le service comptable reel."""
    journal = accounting_service.get_journal(db, company.id, journal_code)
    entry = accounting_service.create_entry(
        db,
        company_id=company.id,
        fiscal_year=exercice,
        journal=journal,
        entry_date=jour,
        label=libelle,
        lines=lignes,
        reference=reference,
        source=source,
        created_by=user_id,
    )
    return accounting_service.validate_entry(db, entry, user_id=user_id)


def _solde_compte(
    db: Session, company_id: int, numero: str, debut: date, fin: date
) -> Decimal:
    """Solde signe d'un compte (ou racine avec %) sur une periode (valides)."""
    lignes = reporting_service.movements(db, company_id, debut, fin, prefix=None)
    total = Decimal("0")
    for ligne in lignes:
        if ligne["account_number"] == numero or (
            numero.endswith("%")
            and ligne["account_number"].startswith(numero[:-1])
        ):
            total += ligne["solde"]
    return money(total)


def _facture_ht(
    db: Session,
    company: Company,
    type_facture: str,
    tiers: ThirdParty,
    jour: date,
    lignes_ht: list[tuple[str, Decimal, str]],
    user_id: int | None = None,
    taux_tva: str = "20",
) -> Invoice:
    """Facture (service reel) : lignes HT avec TVA, validee immediatement."""
    lignes = [
        {
            "designation": designation,
            "quantity": 1,
            "unit_price": montant,
            "vat_rate": Decimal(taux_tva),
            "account_number": compte,
        }
        for designation, montant, compte in lignes_ht
    ]
    facture = invoicing_service.create_invoice(
        db,
        company=company,
        invoice_type=type_facture,
        partner=tiers,
        invoice_date=jour,
        lines=lignes,
    )
    return invoicing_service.validate_invoice(db, facture, user_id=user_id)


def _payer(
    db: Session,
    facture,
    montant: Decimal,
    jour: date,
    user_id: int | None = None,
    method: str = "virement",
) -> None:
    """Reglement partiel ou total par le service de facturation reel."""
    if montant > 0:
        invoicing_service.register_payment(
            db, facture, amount=montant, payment_date=jour,
            method=method, user_id=user_id,
        )


def _comptabiliser_is_naturel(
    db, company, exercice, year: int, user_id
) -> dict:
    """IS de reference : impot_du du moteur fiscal applicatif (DGI).

    Le moteur lit la base au grand-livre (resultat avant IS) et applique le
    bareme de l'exercice (2025 : 17,5 % jusqu'a 300 000 DH ; 2026 : 20 %).
    Aucune compensation, aucun taux impose par le seed.
    """
    impot = money(fiscal_service.calculer_is(db, company, year)["impot_du"])
    debut, fin = date(year, 1, 1), date(year, 12, 31)
    base = reporting_service.income_statement(
        db, company.id, debut, fin)["resultat"]
    _ecriture(
        db, company, exercice, "OD", fin, f"IS {year} moteur ({impot} DH)",
        [
            {"account_number": "6701", "debit": impot, "label": f"IS {year}"},
            {"account_number": "4453", "credit": impot, "label": f"IS {year}"},
        ],
        user_id=user_id, reference=f"IS-{year}",
    )
    moteur = fiscal_service.calculer_is(db, company, year)
    return {"base_avant_is": str(base),
            "taux_moteur": str(moteur.get("taux_is_exercice", "?")),
            "impot": str(impot),
            "moteur_fiscal": {k: str(moteur.get(k)) for k in
                              ("resultat_fiscal", "impot_du",
                               "cotisation_minimale_due") if k in moteur}}


# ---------------------------------------------------------------------------
# Referentiels DEMO
# ---------------------------------------------------------------------------

def _seed_referentiels(db: Session) -> dict:
    """Plan comptable, TVA, roles + societe DEMO + exercices + journaux."""
    plan = seed_module.load_plan_comptable(db)
    rates = seed_module.seed_vat_rates(db)
    roles = seed_module.seed_roles(db)
    company = seed_module.create_company(
        db, DEMO_COMPANY_NAME, year=2025, **DEMO_COMPANY_FIELDS
    )
    exercice_2025 = accounting_service.get_fiscal_year(db, company.id, 2025)
    exercice_2026 = seed_module.get_or_create_fiscal_year(db, company, 2026)
    db.flush()
    return {
        "company": company,
        "exercice_2025": exercice_2025,
        "exercice_2026": exercice_2026,
        "comptes_crees": plan,
        "taux_tva_crees": rates,
        "roles_crees": roles,
    }


def _seed_tiers(db: Session, company: Company) -> dict:
    """Clients et fournisseurs fictifs (ICE/IF fictifs, prefixe 999)."""
    clients = [
        parties_service.create_third_party(
            db, company=company, kind="client", code="CLT-DEMO-01",
            name="Client Formation Alpha (fictif)", ice="999000000000011",
            fiscal_id="9990001", rc="DEMO-RC-999011",
            address="1 rue des Stagiaires (fictive)", city="Rabat",
            phone="+212600000011", email="alpha.fictif@example.ma",
        ),
        parties_service.create_third_party(
            db, company=company, kind="client", code="CLT-DEMO-02",
            name="Client Formation Beta (fictif)", ice="999000000000012",
            fiscal_id="9990002", rc="DEMO-RC-999012",
            address="2 rue des Stagiaires (fictive)", city="Marrakech",
            phone="+212600000012", email="beta.fictif@example.ma",
        ),
    ]
    fournisseurs = [
        parties_service.create_third_party(
            db, company=company, kind="fournisseur", code="FRN-DEMO-01",
            name="Fournisseur Formation Prima (fictif)", ice="999000000000021",
            fiscal_id="9990003", rc="DEMO-RC-999021",
            address="10 rue des Formateurs (fictive)", city="Casablanca",
            phone="+212600000021", email="prima.fictif@example.ma",
        ),
        parties_service.create_third_party(
            db, company=company, kind="fournisseur", code="FRN-DEMO-02",
            name="Fournisseur Formation Secunda (fictif)", ice="999000000000022",
            fiscal_id="9990004", rc="DEMO-RC-999022",
            address="20 rue des Formateurs (fictive)", city="Tanger",
            phone="+212600000022", email="secunda.fictif@example.ma",
        ),
        parties_service.create_third_party(
            db, company=company, kind="fournisseur", code="FRN-DEMO-IMMO",
            name="Equipements Demo (fictif)", ice="999000000000023",
            fiscal_id="9990005", rc="DEMO-RC-999023",
            address="30 rue des Formateurs (fictive)", city="Fes",
            phone="+212600000023", email="equipe.fictif@example.ma",
        ),
    ]
    db.flush()
    return {"clients": clients, "fournisseurs": fournisseurs}


def _seed_articles(db: Session, company: Company, user_id: int | None):
    """Article de marchandises suivi en CMUP (compte 3111)."""
    article = stocks_service.creer_article(
        db, company=company, reference="MARCH-A",
        label="Marchandises groupe A (formation)", stock_account="3111",
        purchase_account="6111", sale_account="7111", user_id=user_id,
    )
    db.flush()
    return article


def _ventes_comptant_mensuelles(
    db, company, exercice, year: int, montant_ht_mensuel: Decimal, user_id,
) -> None:
    """Ventes au comptant TPE (journal BQ) : D5141 / C7111 + C4455."""
    ttc = money(montant_ht_mensuel * Decimal("1.20"))
    tva = money(montant_ht_mensuel * Decimal("0.20"))
    for mois in range(1, 13):
        _ecriture(
            db, company, exercice, "BQ", date(year, mois, 15),
            f"Ventes comptant TPE {year}-{mois:02d}",
            [
                {"account_number": "5141", "debit": ttc, "label": "TPE mensuel"},
                {"account_number": "7111", "credit": montant_ht_mensuel,
                 "label": "Ventes comptant"},
                {"account_number": "4455", "credit": tva, "label": "TVA comptant"},
            ],
            user_id=user_id, source="manual",
        )


def _paie_gl_mensuelle(
    db, company, exercice, year: int, cout_mensuel: Decimal,
    mois_impayes: tuple[int, ...], user_id,
) -> None:
    """Ecriture comptable pedagogique de paie : D61711 / C4441 + versements.

    Independante du moteur de paie (qui tourne dans le dossier secondaire) :
    aucune OD de compensation, le cout mensuel est une operation directe.
    """
    for mois in range(1, 13):
        _ecriture(
            db, company, exercice, "OD", date(year, mois, 28),
            f"Paie + charges {year}-{mois:02d}",
            [
                {"account_number": "61711", "debit": cout_mensuel, "label": "Paie"},
                {"account_number": "4441", "credit": cout_mensuel, "label": "Paie"},
            ],
            user_id=user_id, source="manual",
        )
        if mois not in mois_impayes:
            jour_paiement = date(year, mois, 28) if mois < 12 else date(year, 12, 29)
            _ecriture(
                db, company, exercice, "BQ", jour_paiement,
                f"Versement paie {year}-{mois:02d}",
                [
                    {"account_number": "4441", "debit": cout_mensuel,
                     "label": "Versement paie"},
                    {"account_number": "5141", "credit": cout_mensuel,
                     "label": "Versement paie"},
                ],
                user_id=user_id, source="payment",
            )


# ---------------------------------------------------------------------------
# Exercice 2025 : CA 360 000, RN 75 900, bilan net 363 520, total 1 544 580
# ---------------------------------------------------------------------------

def _seed_exercice_2025(db, refs, user_id) -> dict:
    company = refs["company"]
    exercice = refs["exercice_2025"]
    clients = refs["tiers"]["clients"]
    fournisseurs = refs["tiers"]["fournisseurs"]
    stats: dict = {"factures": 0, "reglements": 0}

    # Capital 150 000.
    _ecriture(
        db, company, exercice, "BQ", date(2025, 1, 3), "Apport en capital DEMO",
        [
            {"account_number": "5141", "debit": Decimal("150000")},
            {"account_number": "1111", "credit": Decimal("150000")},
        ],
        user_id=user_id, reference="CAP-2025",
    )

    # IMM-001 : 60 000 + TVA 12 000 / fournisseur 72 000.
    immo1 = assets_service.creer_immobilisation(
        db, company=company, label="Materiel de formation IMM-001 (fictif)",
        account_number="2340", acquisition_date=date(2025, 1, 10),
        valeur_origine=Decimal("60000"), duree_annees=5,
        service_date=date(2025, 1, 10), tva_montant=Decimal("12000"),
        tva_compte="34551", third_party_id=fournisseurs[2].id,
        code="IMM-001", user_id=user_id, comptabiliser=True,
        compte_contrepartie=fournisseurs[2].account_number, journal_code="OD",
    )

    # Ventes a credit : HT 100 000 + 80 000 + 60 000 = 240 000.
    ventes = [
        _facture_ht(db, company, "vente", clients[0], date(2025, 3, 15),
                    [("Ventes formation lot 1", Decimal("100000"), "7111")], user_id),
        _facture_ht(db, company, "vente", clients[1], date(2025, 6, 20),
                    [("Ventes formation lot 2", Decimal("80000"), "7111")], user_id),
        _facture_ht(db, company, "vente", clients[0], date(2025, 9, 25),
                    [("Ventes formation lot 3", Decimal("60000"), "7111")], user_id),
    ]
    stats["factures"] += 3
    # Ventes comptant TPE : 12 x 10 000 HT = 120 000 (CA total 360 000).
    _ventes_comptant_mensuelles(db, company, exercice, 2025, Decimal("10000"), user_id)
    # Encaissements : 120 000 + 96 000 + 16 000 = 232 000 (clients 56 000).
    _payer(db, ventes[0], Decimal("120000"), date(2025, 5, 10), user_id)
    _payer(db, ventes[1], Decimal("96000"), date(2025, 8, 15), user_id)
    _payer(db, ventes[2], Decimal("16000"), date(2025, 11, 20), user_id)
    stats["reglements"] += 3

    # Achats : HT 56 000 + 40 000 = 96 000, soldes (115 200).
    achats = [
        _facture_ht(db, company, "achat", fournisseurs[0], date(2025, 2, 12),
                    [("Achats lot 1", Decimal("56000"), "6111")], user_id),
        _facture_ht(db, company, "achat", fournisseurs[1], date(2025, 8, 5),
                    [("Achats lot 2", Decimal("40000"), "6111")], user_id),
    ]
    stats["factures"] += 2
    _payer(db, achats[0], Decimal("67200"), date(2025, 4, 2), user_id)
    _payer(db, achats[1], Decimal("48000"), date(2025, 10, 1), user_id)
    stats["reglements"] += 2
    # Loyers 24 000 HT (6131), soldes (28 800).
    loyer = _facture_ht(db, company, "achat", fournisseurs[1], date(2025, 1, 5),
                        [("Loyers 2025", Decimal("24000"), "6131")], user_id)
    stats["factures"] += 1
    _payer(db, loyer, Decimal("28800"), date(2025, 2, 3), user_id)
    stats["reglements"] += 1
    # Equipement : 34 480 / 72 000 -> fournisseurs 37 520.
    _ecriture(
        db, company, exercice, "BQ", date(2025, 12, 5), "Paiement equipements DEMO",
        [
            {"account_number": fournisseurs[2].account_number,
             "third_party_id": fournisseurs[2].id, "debit": Decimal("34480")},
            {"account_number": "5141", "credit": Decimal("34480")},
        ],
        user_id=user_id, source="payment",
    )
    stats["reglements"] += 1

    # Autres charges 12 000 (6145, sans TVA).
    _ecriture(
        db, company, exercice, "OD", date(2025, 12, 28), "Frais telecom et divers 2025",
        [
            {"account_number": "6145", "debit": Decimal("12000")},
            {"account_number": "5141", "credit": Decimal("12000")},
        ],
        user_id=user_id,
    )

    # Paie GL : 12 x 12 000 = 144 000, decembre impaye (4441 = 12 000).
    _paie_gl_mensuelle(db, company, exercice, 2025, Decimal("12000"), (12,), user_id)

    # Dotation IMM-001 : 12 000.
    assets_service.comptabiliser_dotation(
        db, immo1, 2025, user_id=user_id, date_ecriture=date(2025, 12, 31)
    )

    # Stock final 20 000 + objets metier (mouvements + inventaire).
    _inventaire_annuel(
        db, company, exercice, refs["article"], date(2025, 12, 31),
        quantite_physique=Decimal("200"), cout_unitaire=Decimal("100"),
        ecritures=[("3111", "6114", Decimal("20000"))], user_id=user_id,
    )

    # IS moteur : 17,5 % de 92 000 = 16 100.
    stats["is_2025"] = _comptabiliser_is_naturel(db, company, exercice, 2025, user_id)
    refs["immo1"] = immo1
    return stats


def _inventaire_annuel(
    db, company, exercice, article, jour, *, quantite_physique,
    cout_unitaire, ecritures, user_id,
) -> None:
    """Mouvements valorises + inventaire (service stocks) + variations."""
    stocks_service.enregistrer_mouvement(
        db, article=article, movement_date=date(jour.year, 11, 15),
        movement_type="entree", quantity=quantite_physique,
        reason="achat", unit_cost=cout_unitaire,
        label=f"Entree stock formation {jour.year}", user_id=user_id,
    )
    stocks_service.inventaire_physique(
        db, company=company, count_date=jour,
        lignes=[{"reference": article.reference,
                 "physical_quantity": quantite_physique}],
        label=f"Inventaire formation {jour.year}", comptabiliser=False,
        user_id=user_id,
    )
    for debit, credit, montant in ecritures:
        _ecriture(
            db, company, exercice, "OD", jour,
            f"Variation stocks {jour.year} ({montant} DH)",
            [
                {"account_number": debit, "debit": montant},
                {"account_number": credit, "credit": montant},
            ],
            user_id=user_id, source="stock",
        )


# ---------------------------------------------------------------------------
# Exercice 2026 : CA 432 000, RN 79 840, bilan net 441 580, total 2 205 280
# (2 129 380 + 75 900 du virement CGNC 1191 vers 1181, R02).
# ---------------------------------------------------------------------------

def _seed_exercice_2026(db, refs, user_id) -> dict:
    company = refs["company"]
    exercice = refs["exercice_2026"]
    clients = refs["tiers"]["clients"]
    fournisseurs = refs["tiers"]["fournisseurs"]
    stats: dict = {"factures": 0, "reglements": 0}

    # Virement CGNC du resultat 2025 non affecte (R02) : l'assemblee n'ayant
    # pris aucune decision d'affectation, le solde 1191 reporte par les
    # a-nouveaux est vire au 1181 ("en instance d'affectation"), par le
    # service metier (OD equilibree, tracee, 02/01/2026). Ni distribution, ni
    # reserve, ni report a nouveau impose : les totaux sont inchanges.
    virement = closing_service.virer_resultat_non_affecte(
        db, company, 2026, user_id=user_id
    )
    stats["virement_1181"] = {
        k: str(v) for k, v in virement.items() if k != "entry_id"
    }

    # IMM-002 : 30 000 + TVA 6 000 / fournisseur 36 000, service 01/07/2026.
    immo2 = assets_service.creer_immobilisation(
        db, company=company, label="Materiel de formation IMM-002 (fictif)",
        account_number="2340", acquisition_date=date(2026, 7, 1),
        valeur_origine=Decimal("30000"), duree_annees=5,
        service_date=date(2026, 7, 1), mode="lineaire", prorata_temporis=True,
        tva_montant=Decimal("6000"), tva_compte="34551",
        third_party_id=fournisseurs[2].id, code="IMM-002", user_id=user_id,
        comptabiliser=True,
        compte_contrepartie=fournisseurs[2].account_number, journal_code="OD",
    )

    # Ventes a credit : HT 120 000 + 100 000 + 62 000 = 282 000.
    ventes = [
        _facture_ht(db, company, "vente", clients[0], date(2026, 3, 12),
                    [("Ventes 2026 lot 1", Decimal("120000"), "7111")], user_id),
        _facture_ht(db, company, "vente", clients[1], date(2026, 6, 18),
                    [("Ventes 2026 lot 2", Decimal("100000"), "7111")], user_id),
        _facture_ht(db, company, "vente", clients[0], date(2026, 10, 22),
                    [("Ventes 2026 lot 3", Decimal("62000"), "7111")], user_id),
    ]
    stats["factures"] += 3
    # Comptant TPE : 12 x 12 500 = 150 000 (CA total 432 000).
    _ventes_comptant_mensuelles(db, company, exercice, 2026, Decimal("12500"), user_id)
    # Encaissements : report 56 000 + 144 000 + 104 200 = 304 200 (solde 90 200).
    _ecriture(
        db, company, exercice, "BQ", date(2026, 1, 20), "Encaissement reports 2025",
        [
            {"account_number": "5141", "debit": Decimal("56000")},
            {"account_number": clients[0].account_number,
             "third_party_id": clients[0].id, "credit": Decimal("56000")},
        ],
        user_id=user_id, source="payment",
    )
    stats["reglements"] += 1
    _payer(db, ventes[0], Decimal("144000"), date(2026, 5, 8), user_id)
    _payer(db, ventes[1], Decimal("104200"), date(2026, 8, 14), user_id)
    stats["reglements"] += 2

    # Achats a credit : HT 40 000 + 28 000 = 68 000, soldes (81 600).
    achats = [
        _facture_ht(db, company, "achat", fournisseurs[0], date(2026, 2, 10),
                    [("Achats 2026 lot 1", Decimal("40000"), "6111")], user_id),
        _facture_ht(db, company, "achat", fournisseurs[1], date(2026, 9, 8),
                    [("Achats 2026 lot 2", Decimal("28000"), "6111")], user_id),
    ]
    stats["factures"] += 2
    _payer(db, achats[0], Decimal("48000"), date(2026, 4, 3), user_id)
    _payer(db, achats[1], Decimal("33600"), date(2026, 10, 20), user_id)
    stats["reglements"] += 2
    # Achats au comptant : 4 x 10 000 HT = 40 000 (achats totaux 108 000).
    for mois in (3, 6, 9, 12):
        _ecriture(
            db, company, exercice, "BQ", date(2026, mois, 10),
            f"Achats comptant 2026-{mois:02d}",
            [
                {"account_number": "6111", "debit": Decimal("10000")},
                {"account_number": "34552", "debit": Decimal("2000")},
                {"account_number": "5141", "credit": Decimal("12000")},
            ],
            user_id=user_id, source="manual",
        )
    # Loyers 26 400 HT : 16 600 / 31 680 -> solde 15 080.
    loyer = _facture_ht(db, company, "achat", fournisseurs[1], date(2026, 1, 5),
                        [("Loyers 2026", Decimal("26400"), "6131")], user_id)
    stats["factures"] += 1
    _payer(db, loyer, Decimal("16600"), date(2026, 3, 10), user_id)
    stats["reglements"] += 1
    # Reports 37 520 + IMM-002 36 000 soldes.
    _ecriture(
        db, company, exercice, "BQ", date(2026, 1, 25), "Paiement reports 2025",
        [
            {"account_number": fournisseurs[2].account_number,
             "third_party_id": fournisseurs[2].id, "debit": Decimal("37520")},
            {"account_number": "5141", "credit": Decimal("37520")},
        ],
        user_id=user_id, source="payment",
    )
    _ecriture(
        db, company, exercice, "BQ", date(2026, 9, 15), "Paiement IMM-002",
        [
            {"account_number": fournisseurs[2].account_number,
             "third_party_id": fournisseurs[2].id, "debit": Decimal("36000")},
            {"account_number": "5141", "credit": Decimal("36000")},
        ],
        user_id=user_id, source="payment",
    )
    stats["reglements"] += 2

    # Autres charges 15 000.
    _ecriture(
        db, company, exercice, "OD", date(2026, 12, 28), "Frais telecom et divers 2026",
        [
            {"account_number": "6145", "debit": Decimal("15000")},
            {"account_number": "5141", "credit": Decimal("15000")},
        ],
        user_id=user_id,
    )

    # Paie GL : 12 x 14 400 = 172 800 + report 12 000 regle (4441 = 14 400).
    _ecriture(
        db, company, exercice, "BQ", date(2026, 1, 10), "Versement paie 2025-12",
        [
            {"account_number": "4441", "debit": Decimal("12000")},
            {"account_number": "5141", "credit": Decimal("12000")},
        ],
        user_id=user_id, source="payment",
    )
    _paie_gl_mensuelle(db, company, exercice, 2026, Decimal("14400"), (12,), user_id)

    # Dotations : IMM-001 12 000 + IMM-002 prorata 3 000.
    assets_service.comptabiliser_dotations(db, company, 2026, user_id=user_id)

    # Stocks : annulation 20 000 + constat 25 000 + objets metier.
    _ecriture(
        db, company, exercice, "OD", date(2026, 1, 2), "Annulation stock initial 2026",
        [
            {"account_number": "6114", "debit": Decimal("20000")},
            {"account_number": "3111", "credit": Decimal("20000")},
        ],
        user_id=user_id, source="stock",
    )
    stocks_service.enregistrer_mouvement(
        db, article=refs["article"], movement_date=date(2026, 11, 20),
        movement_type="sortie", quantity=Decimal("200"),
        reason="vente", label="Sortie stock formation 2026", user_id=user_id,
    )
    stocks_service.enregistrer_mouvement(
        db, article=refs["article"], movement_date=date(2026, 11, 21),
        movement_type="entree", quantity=Decimal("250"),
        reason="achat", unit_cost=Decimal("100"),
        label="Entree stock formation 2026", user_id=user_id,
    )
    stocks_service.inventaire_physique(
        db, company=company, count_date=date(2026, 12, 31),
        lignes=[{"reference": refs["article"].reference,
                 "physical_quantity": Decimal("250")}],
        label="Inventaire formation 2026", comptabiliser=False, user_id=user_id,
    )
    _ecriture(
        db, company, exercice, "OD", date(2026, 12, 31), "Constat stock final 2026",
        [
            {"account_number": "3111", "debit": Decimal("25000")},
            {"account_number": "6114", "credit": Decimal("25000")},
        ],
        user_id=user_id, source="stock",
    )

    # Liquidation TVA 2025 (72 000 / 24 000 / 12 000 / 36 000) + versements.
    _ecriture(
        db, company, exercice, "OD", date(2026, 1, 31), "Liquidation TVA 2025",
        [
            {"account_number": "4455", "debit": Decimal("72000")},
            {"account_number": "34552", "credit": Decimal("24000")},
            {"account_number": "34551", "credit": Decimal("12000")},
            {"account_number": "4456", "credit": Decimal("36000")},
        ],
        user_id=user_id, reference="TVA-2025",
    )
    _ecriture(
        db, company, exercice, "BQ", date(2026, 2, 20), "Paiement TVA 2025",
        [
            {"account_number": "4456", "debit": Decimal("36000")},
            {"account_number": "5141", "credit": Decimal("36000")},
        ],
        user_id=user_id, source="payment",
    )
    _ecriture(
        db, company, exercice, "BQ", date(2026, 3, 31), "Paiement IS 2025",
        [
            {"account_number": "4453", "debit": Decimal("16100")},
            {"account_number": "5141", "credit": Decimal("16100")},
        ],
        user_id=user_id, source="payment",
    )

    # IS moteur : 20 % de 99 800 = 19 960.
    stats["is_2026"] = _comptabiliser_is_naturel(db, company, exercice, 2026, user_id)
    refs["immo2"] = immo2
    return stats


# ---------------------------------------------------------------------------
# Dossier secondaire : moteur de paie reel (bulletins / DTS), hors oracle
# ---------------------------------------------------------------------------

def _seed_dossier_paie(db: Session, user_id: int | None) -> dict:
    """Societe DEMO-PAIE : 2 salaries, 24 cycles reels (bulletins + DTS).

    La comptabilisation du moteur est obligatoire : pour ne jamais polluer le
    grand-livre oracle par une OD de compensation, le scenario paie/DTS tourne
    dans ce dossier secondaire isole (company_id distinct).
    """
    company = seed_module.create_company(
        db, DEMO_PAIE_COMPANY_NAME, year=2025, **DEMO_PAIE_COMPANY_FIELDS
    )
    seed_module.get_or_create_fiscal_year(db, company, 2026)
    employes = []
    for matricule, nom, brut in (
        ("PAIE-001", "Salarie Karim (fictif)", "3500"),
        ("PAIE-002", "Salariee Salma (fictive)", "4000"),
    ):
        employe = payroll_service.creer_employe(
            db, company=company, matricule=matricule, nom=nom,
            date_entree=date(2025, 1, 2), cin=f"DEMO{matricule[-3:]}",
            cnss=f"99901{matricule[-3:]}", situation_familiale="celibataire",
            type_contrat="cdi", fonction="Employe formation (fictif)",
            user_id=user_id,
        )
        payroll_service.ajouter_contrat(
            db, employe, salaire_base=Decimal(brut),
            date_effet=date(2025, 1, 2), user_id=user_id,
        )
        employes.append(employe)
    db.flush()
    for year in (2025, 2026):
        for mois in range(1, 13):
            periode = f"{year}-{mois:02d}"
            run = payroll_service.preparer_paie(
                db, company, periode, employes=employes, user_id=user_id
            )
            payroll_service.valider_paie(db, run, user_id=user_id)
            payroll_service.payer_paie(db, run, user_id=user_id)
    db.flush()
    return {"company_id": company.id, "company": company.name,
            "cycles": 24, "bulletins": 48}


# ---------------------------------------------------------------------------
# Comptes pedagogiques (un mot de passe par compte, jamais affiches)
# ---------------------------------------------------------------------------

def seed_demo_users(
    db: Session, company: Company, passwords: dict[str, str]
) -> list:
    """Cree les 5 comptes DEMO rattaches au dossier fictif.

    Exige un mot de passe par compte (dict email -> mot de passe) ; absence
    = REFUS. Deux ADMIN identiques, deux COMPTABLE identiques, un LECTEUR.
    """
    users = []
    for email, full_name, roles, _variable in DEMO_USERS:
        password = (passwords.get(email) or "").strip()
        if not password:
            raise DemoGuardError(
                f"REFUS : mot de passe manquant pour {email}."
            )
        user = seed_module.create_user(
            db, email, password, full_name=full_name, roles=roles,
            company=company, is_superadmin=False,
        )
        # Les deux comptes ADMIN prédéfinis de formation conservent leur
        # administration plateforme, sans déduire ce droit du rôle dossier.
        if "ADMIN" in roles:
            from app.models.workspace import PlatformAdminAssignment
            if db.get(PlatformAdminAssignment, user.id) is None:
                db.add(PlatformAdminAssignment(user_id=user.id))
                db.flush()
        users.append(user)
    db.flush()
    return users


# ---------------------------------------------------------------------------
# Verification de l'oracle statique (lecture seule, sans ecriture)
# ---------------------------------------------------------------------------

def verify_oracle(db: Session, company_id: int, oracle: dict | None = None) -> dict:
    """Controle le fixture oracle statique via les services de reporting.

    Lève ``DemoGuardError`` au premier ecart. Le fixture est la source unique
    des valeurs attendues (aucune valeur calculee par le seed).
    """
    oracle = oracle or load_oracle()
    result: dict = {"exercices": {}, "controles": []}

    def check(libelle: str, obtenu, attendu) -> None:
        try:
            norm_obtenu: object = money(obtenu)
            norm_attendu: object = money(attendu)
        except Exception:  # noqa: BLE001 - controle non monetaire
            norm_obtenu, norm_attendu = obtenu, attendu
        ok = norm_obtenu == norm_attendu
        result["controles"].append(
            {"controle": libelle, "obtenu": str(norm_obtenu),
             "attendu": str(norm_attendu), "statut": "PASS" if ok else "FAIL"}
        )
        if not ok:
            raise DemoGuardError(
                f"Oracle FAIL : {libelle} : {norm_obtenu} <> {norm_attendu}."
            )

    attendu_2025 = oracle["oracle_2025"]
    attendu_2026 = oracle["oracle_2026"]
    for year, attendu in ((2025, attendu_2025), (2026, attendu_2026)):
        debut, fin = date(year, 1, 1), date(year, 12, 31)
        balance = reporting_service.balance_generale(db, company_id, debut, fin)
        cpc = reporting_service.income_statement(db, company_id, debut, fin)
        bilan = etats_service.bilan_normal(db, company_id, debut, fin)
        check(f"{year} debit total", balance["total_debit"], attendu["total_debit"])
        check(f"{year} credit total", balance["total_credit"], attendu["total_credit"])
        check(f"{year} equilibre balance",
              balance["total_debit"], balance["total_credit"])
        check(f"{year} resultat net", cpc["resultat"], attendu["resultat_net"])
        check(f"{year} total actif net", bilan["actif_net"], attendu["total_actif"])
        check(f"{year} total passif net + resultat",
              bilan["total_passif_avec_resultat"],
              attendu["total_passif_avec_resultat"])
        check(f"{year} equilibre bilan net",
              bilan["actif_net"], bilan["total_passif_avec_resultat"])
        check(f"{year} coherence net/ecran", bilan["coherent_avec_ecran"], True)
        check(f"{year} stock final 3111",
              _solde_compte(db, company_id, "3111", debut, fin),
              attendu["stock_final_3111"])
        ecritures = db.execute(
            select(Entry).where(
                Entry.company_id == company_id,
                Entry.status == ENTRY_STATUS_VALIDATED,
                Entry.entry_date >= debut, Entry.entry_date <= fin,
            )
        ).scalars().all()
        check(f"{year} ecritures desequilibrees",
              len([e.id for e in ecritures if not e.is_balanced]), 0)
        brouillons = db.execute(
            select(func.count()).select_from(Entry).where(
                Entry.company_id == company_id,
                Entry.entry_date >= debut, Entry.entry_date <= fin,
                Entry.status != ENTRY_STATUS_VALIDATED,
            )
        ).scalar_one()
        check(f"{year} ecritures non validees", brouillons, 0)
        result["exercices"][year] = {
            "ecritures_validees": len(ecritures),
            "resultat_net": str(cpc["resultat"]),
        }

    # Decomposition du resultat (scenario naturel impose).
    for year, attendu in ((2025, attendu_2025), (2026, attendu_2026)):
        debut, fin = date(year, 1, 1), date(year, 12, 31)
        lignes = {l["account_number"]: l["solde"] for l in
                  reporting_service.movements(db, company_id, debut, fin)}
        ca = -lignes.get("7111", Decimal("0"))
        check(f"{year} CA HT 7111", ca, attendu["ca_ht"])
        check(f"{year} IS 6701", lignes.get("6701", Decimal("0")), attendu["is_6701"])
        check(f"{year} paie 61711", lignes.get("61711", Decimal("0")),
              attendu["paie_61711"])

    # Banque 2026 (effet marginal +2 300 du paiement IS reduit).
    check("2026 banque 5141",
          _solde_compte(db, company_id, "5141", date(2026, 1, 1), date(2026, 12, 31)),
          attendu_2026["banque_5141"])

    # A-nouveaux 2026.
    ouverture = closing_service.a_nouveaux_existent(db, company_id, 2026)
    check("a-nouveaux 2026 existent", ouverture is not None, True)
    assert ouverture is not None
    check("a-nouveaux equilibre", ouverture.total_debit, ouverture.total_credit)
    check("a-nouveaux montant", ouverture.total_debit, "375520.00")
    controle = closing_service.controle_a_nouveaux(
        db, db.get(Company, company_id), 2026)
    check("a-nouveaux scelles", bool(controle.get("scellee")), True)

    # Immobilisations.
    immo = oracle["immobilisations"]
    asset1 = assets_service.get_asset(db, company_id, "IMM-001")
    asset2 = assets_service.get_asset(db, company_id, "IMM-002")
    check("IMM-001 valeur origine", asset1.valeur_origine,
          immo["IMM-001"]["valeur_origine"])
    check("IMM-001 dotation 2025",
          assets_service.dotation_exercice(asset1, 2025),
          immo["IMM-001"]["dotation_2025"])
    check("IMM-002 valeur origine", asset2.valeur_origine,
          immo["IMM-002"]["valeur_origine"])
    check("IMM-002 dotation 2026 prorata",
          assets_service.dotation_exercice(asset2, 2026),
          immo["IMM-002"]["dotation_2026_prorata"])
    check("2834 cumul fin 2026",
          -_solde_compte(db, company_id, "2834", date(2026, 1, 1), date(2026, 12, 31)),
          oracle["amortissements_cumul_2834_2026"])

    # TVA : collectee / recuperable / reprise / soldes (tableau qualifie).
    tva = oracle["tva"]
    check("TVA 2025 collectee 4455",
          -_solde_compte(db, company_id, "4455", date(2025, 1, 1), date(2025, 12, 31)),
          tva["collectee_2025"])
    check("TVA 2025 recup. charges 34552",
          _solde_compte(db, company_id, "34552", date(2025, 1, 1), date(2025, 12, 31)),
          tva["deductible_charges_2025"])
    check("TVA 2025 recup. immos 34551",
          _solde_compte(db, company_id, "34551", date(2025, 1, 1), date(2025, 12, 31)),
          tva["deductible_immos_2025"])
    check("TVA 2026 collectee 4455 (nouveaux flux)",
          -_solde_compte(db, company_id, "4455", date(2026, 1, 1), date(2026, 12, 31)),
          tva["collectee_2026"])
    check("TVA 2026 recup. charges 34552",
          _solde_compte(db, company_id, "34552", date(2026, 1, 1), date(2026, 12, 31)),
          tva["deductible_charges_2026"])
    check("TVA 2026 recup. immos 34551",
          _solde_compte(db, company_id, "34551", date(2026, 1, 1), date(2026, 12, 31)),
          tva["deductible_immos_2026"])
    check("TVA 2026 due 4456 soldee",
          _solde_compte(db, company_id, "4456", date(2026, 1, 1), date(2026, 12, 31)),
          "0.00")

    # Aucune ecriture de calibration / compensation artificielle.
    suspects = db.execute(
        select(func.count()).select_from(Entry).where(
            Entry.company_id == company_id,
            (Entry.label.ilike("%calibr%")) | (Entry.label.ilike("%complement%"))
            | (Entry.reference.ilike("%CALIB%")) | (Entry.reference.ilike("%CPLT%")),
        )
    ).scalar_one()
    check("aucune OD de calibration/compensation", suspects, 0)

    # Statuts des exercices.
    ex2025 = db.execute(
        select(FiscalYear).where(
            FiscalYear.company_id == company_id, FiscalYear.year == 2025)
    ).scalar_one()
    ex2026 = db.execute(
        select(FiscalYear).where(
            FiscalYear.company_id == company_id, FiscalYear.year == 2026)
    ).scalar_one()
    check("exercice 2025 clos", ex2025.status, "closed")
    check("exercice 2026 ouvert", ex2026.status, "open")
    result["statut"] = "PASS"
    return result


# ---------------------------------------------------------------------------
# Seed complet + CLI
# ---------------------------------------------------------------------------

def seed_demo(
    db: Session, passwords: dict[str, str], *, verify: bool = True
) -> dict:
    """Construit le dataset DEMO complet (idempotent sur base vide)."""
    refs = _seed_referentiels(db)
    company = refs["company"]
    users = seed_demo_users(db, company, passwords)
    admin_id = users[0].id
    refs["tiers"] = _seed_tiers(db, company)
    refs["article"] = _seed_articles(db, company, admin_id)

    stats_2025 = _seed_exercice_2025(db, refs, admin_id)
    db.flush()
    cloture = closing_service.cloturer_exercice(
        db, company, 2025, user_id=admin_id, generer_ouverture=True
    )
    stats_2026 = _seed_exercice_2026(db, refs, admin_id)
    paie = _seed_dossier_paie(db, admin_id)
    # LAC-DEMO-06 : les 5 comptes formation sont affectés aux DEUX dossiers
    # fictifs (principal + paie), pour rester compatibles avec l'isolation par
    # dossier sans perdre l'accès pédagogique au dossier paie.
    paie_company = db.get(Company, paie["company_id"])
    if paie_company is not None:
        for utilisateur in users:
            if paie_company not in utilisateur.companies:
                utilisateur.companies.append(paie_company)
            from app.core.workspace_policy import grant_company_roles
            grant_company_roles(db, utilisateur.id, paie_company.id, utilisateur.role_codes)
    db.flush()
    log_action(
        db, action="DEMO_SEED_COMPLETED", entity="Company", entity_id=company.id,
        user_id=admin_id, company_id=company.id,
        payload={"exercices": [2025, 2026], "comptes": len(users)},
    )
    db.commit()
    result = {
        "company_id": company.id,
        "company": company.name,
        "utilisateurs": [u.email for u in users],
        "cloture_2025": {k: str(v) for k, v in cloture.items() if k != "a_nouveaux"},
        "stats_2025": stats_2025,
        "stats_2026": stats_2026,
        "dossier_paie": paie,
    }
    if verify:
        result["oracle"] = verify_oracle(db, company.id)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Seed DEMO / FORMATION LACOMPTA (LAC-DEMO-02)."
    )
    parser.add_argument("--reset", action="store_true",
                        help="reinitialise la base DEMO et regenere le dataset")
    parser.add_argument("--check", action="store_true",
                        help="verifie l'oracle sur la base DEMO existante (lecture seule)")
    parser.add_argument("--demo-db", default=None,
                        help="URL de la base DEMO (defaut : DEMO_DATABASE_URL ou sqlite local)")
    args = parser.parse_args()

    if not args.reset and not args.check:
        parser.error("--reset ou --check requis (aucune action par defaut).")

    # Garde-fou AVANT tout acces : trois marqueurs exiges, REFUS sinon.
    ensure_demo_environment()
    database_url = args.demo_db or resolve_demo_database_url()
    engine = get_demo_engine(database_url)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    if args.check:
        with session_factory() as db:
            company = db.execute(
                select(Company).where(Company.name == DEMO_COMPANY_NAME)
            ).scalar_one_or_none()
            if company is None:
                raise DemoGuardError("Societe DEMO absente : executez --reset d'abord.")
            result = verify_oracle(db, company.id)
        print(f"Oracle DEMO : {result['statut']} "
              f"({len(result['controles'])} controles).")
        return

    # DEMO reelle : les 5 mots de passe sont requis (jamais affiches).
    passwords = resolve_demo_passwords()
    reset_demo_database(engine)
    with session_factory() as db:
        result = seed_demo(db, passwords, verify=True)
    print(f"Base DEMO : {make_url(database_url).render_as_string(hide_password=True)}")
    print(f"Societe : {result['company']} (id {result['company_id']})")
    print(f"Dossier paie : {result['dossier_paie']['company']}")
    print(f"Comptes : {', '.join(result['utilisateurs'])} "
          "(mots de passe fournis par variables, non affiches)")
    print(f"Oracle : {result['oracle']['statut']} "
          f"({len(result['oracle']['controles'])} controles)")


if __name__ == "__main__":
    main()
