"""Tests LAC-DEMO-02 : dataset DEMO naturel + multi-utilisateur.

Base SQLite en memoire (fixture ``db``) sauf la simultaneite (fichier
temporaire). L'oracle attendu est lu dans le fixture statique
``tests/fixtures/demo_oracle_2025_2026.json`` (independant du seed).
"""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import create_access_token, decode_token, verify_password
from app.db import demo_seed
from app.db.base import Base
from app.models import AuditLog, Company, Entry, FiscalYear, Invoice, User
from app.services import accounting as accounting_service
from app.services import reporting as reporting_service

ORACLE = demo_seed.load_oracle(Path(__file__).parent / "fixtures" / "demo_oracle_2025_2026.json")

MARQUEURS_OK = {
    "LACOMPTA_ENV": "demo",
    "DEMO_SEED_ENABLED": "true",
    "DEMO_INSTANCE_ID": "lacompta-demo",
}


@pytest.fixture()
def mots_de_passe() -> dict[str, str]:
    """Mots de passe ephemeres (tests uniquement, jamais versionnes)."""
    return demo_seed.generate_ephemeral_passwords()


@pytest.fixture()
def demo(db: Session, mots_de_passe: dict[str, str]) -> dict:
    """Dataset DEMO complet en memoire."""
    result = demo_seed.seed_demo(db, mots_de_passe, verify=True)
    result["mots_de_passe"] = mots_de_passe
    return result


def _moteurs_reset(db: Session) -> tuple[Session, object, bool]:
    """Session et moteur d'execution du reset DEMO (+ indicateur d'isolement).

    Sous PostgreSQL, le role `compta_ma_test_runner` n'a volontairement
    aucun droit DDL (PG5B : moindre privilege) : le reset destructif
    (drop_all / create_all) ne peut pas s'executer sur le bind partage.
    Il s'execute alors sur une base SQLite dediee (drop / create / seed
    reels, memes assertions — meme pattern que
    `test_acces_simultane_meme_dossier`), et la validite du DDL Postgres
    est controlee par compilation (`_ddl_postgres_valide`, sans execution,
    sans privilege). Sur SQLite (defaut), le bind courant est conserve :
    comportement inchange.
    """
    if not os.environ.get("TEST_DATABASE_URL"):
        return db, db.get_bind(), False
    memoire = create_engine("sqlite://")
    Base.metadata.create_all(memoire)
    session = sessionmaker(bind=memoire, autoflush=False, expire_on_commit=False)()
    return session, memoire, True


def _ddl_postgres_valide() -> None:
    """Compile chaque DROP / CREATE TABLE du modele pour le dialecte Postgres.

    Sans execution ni privilege : garantit que `reset_demo_database` reste
    applicable a PostgreSQL (base DEMO reelle), meme quand le reset destructif
    s'execute sur SQLite dedie faute de droits DDL du role de test.
    """
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable, DropTable

    dialecte = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        str(DropTable(table).compile(dialect=dialecte))
        str(CreateTable(table).compile(dialect=dialecte))


def _liberer_reset(session: Session, moteur: object, isole: bool) -> None:
    """Ferme les ressources du reset isole (sans effet sur le bind partage)."""
    if not isole:
        return
    session.close()
    moteur.dispose()  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 1. Garde-fou : trois marqueurs DEMO (6 cas imposes)
# ---------------------------------------------------------------------------

class TestGardeFou:
    def test_aucun_marqueur_refuse(self):
        with pytest.raises(demo_seed.DemoGuardError):
            demo_seed.ensure_demo_environment({})

    def test_seul_lacompta_env_refuse(self):
        with pytest.raises(demo_seed.DemoGuardError):
            demo_seed.ensure_demo_environment({"LACOMPTA_ENV": "demo"})

    @pytest.mark.parametrize(
        "env",
        [
            {"LACOMPTA_ENV": "demo", "DEMO_SEED_ENABLED": "true"},
            {"LACOMPTA_ENV": "demo", "DEMO_INSTANCE_ID": "lacompta-demo"},
            {"DEMO_SEED_ENABLED": "true", "DEMO_INSTANCE_ID": "lacompta-demo"},
        ],
    )
    def test_deux_marqueurs_sur_trois_refuse(self, env):
        with pytest.raises(demo_seed.DemoGuardError):
            demo_seed.ensure_demo_environment(env)

    def test_mauvais_instance_id_refuse(self):
        with pytest.raises(demo_seed.DemoGuardError):
            demo_seed.ensure_demo_environment({
                "LACOMPTA_ENV": "demo", "DEMO_SEED_ENABLED": "true",
                "DEMO_INSTANCE_ID": "prod-1",
            })

    def test_trois_marqueurs_autorise(self):
        demo_seed.ensure_demo_environment(dict(MARQUEURS_OK))

    def test_environment_production_autorise_avec_marqueurs(self):
        # Stack DEMO durcie comme PROD : ENVIRONMENT=production volontaire.
        demo_seed.ensure_demo_environment({
            **MARQUEURS_OK, "ENVIRONMENT": "production"})
        # Le nom de la base ne prouve rien (meme compta_ma en DEMO isolee).
        engine = demo_seed.get_demo_engine(
            "postgresql+psycopg://demo:xxx@demo:5432/compta_ma",
            {**MARQUEURS_OK, "ENVIRONMENT": "production"},
        )
        engine.dispose()

    def test_reset_refuse_sans_marqueurs(self, monkeypatch):
        monkeypatch.delenv("LACOMPTA_ENV", raising=False)
        monkeypatch.delenv("DEMO_SEED_ENABLED", raising=False)
        monkeypatch.delenv("DEMO_INSTANCE_ID", raising=False)
        engine = create_engine("sqlite://")
        try:
            with pytest.raises(demo_seed.DemoGuardError):
                demo_seed.reset_demo_database(engine)
        finally:
            engine.dispose()

    def test_reset_autorise_avec_marqueurs(self, db: Session, monkeypatch):
        for var, valeur in MARQUEURS_OK.items():
            monkeypatch.setenv(var, valeur)
        session, moteur, isole = _moteurs_reset(db)
        try:
            demo_seed.reset_demo_database(moteur)
            if isole:
                _ddl_postgres_valide()
        finally:
            _liberer_reset(session, moteur, isole)


# ---------------------------------------------------------------------------
# 2-6. Dataset naturel, oracle independant, IS, paie, TVA
# ---------------------------------------------------------------------------

class TestDatasetDemo:
    def test_oracle_pass(self, demo):
        assert demo["oracle"]["statut"] == "PASS"
        assert all(c["statut"] == "PASS" for c in demo["oracle"]["controles"])

    def test_oracle_independant_du_seed(self, demo, db: Session):
        # Valeurs attendues lues du fixture statique (jamais du module seed).
        assert ORACLE["oracle_2025"]["total_debit"] == "1544580.00"
        assert ORACLE["oracle_2025"]["resultat_net"] == "75900.00"
        # R02 (correction reglementaire justifiee CGNC 118/119) : 2129380.00 +
        # 75900.00 (OD VIR-2026-1181, D1191/C1181) = 2205280.00. Seuls les
        # totaux debit/credit evoluent ; resultat, bilan et banque inchanges.
        assert ORACLE["oracle_2026"]["total_debit"] == "2205280.00"
        assert ORACLE["oracle_2026"]["resultat_net"] == "79840.00"
        assert ORACLE["immobilisations"]["IMM-002"]["dotation_2026_prorata"] == "3000.00"
        assert ORACLE["amortissements_cumul_2834_2026"] == "27000.00"
        company_id = demo["company_id"]
        for year in (2025, 2026):
            attendu = ORACLE[f"oracle_{year}"]
            debut, fin = date(year, 1, 1), date(year, 12, 31)
            balance = reporting_service.balance_generale(db, company_id, debut, fin)
            assert balance["total_debit"] == Decimal(attendu["total_debit"])
            assert balance["total_credit"] == Decimal(attendu["total_credit"])
            cpc = reporting_service.income_statement(db, company_id, debut, fin)
            assert cpc["resultat"] == Decimal(attendu["resultat_net"])
            from app.services import etats_synthese as etats_service

            bilan = etats_service.bilan_normal(db, company_id, debut, fin)
            assert bilan["actif_net"] == Decimal(attendu["total_actif"])
            assert bilan["total_passif_avec_resultat"] == Decimal(
                attendu["total_passif_avec_resultat"])

    def test_decomposition_resultat_naturelle(self, demo, db: Session):
        company_id = demo["company_id"]
        for year, ca, impot, paie in (
            (2025, "360000.00", "16100.00", "144000.00"),
            (2026, "432000.00", "19960.00", "172800.00"),
        ):
            lignes = {l["account_number"]: l["solde"] for l in
                      reporting_service.movements(
                          db, company_id, date(year, 1, 1), date(year, 12, 31))}
            assert -lignes["7111"] == Decimal(ca)
            assert lignes["6701"] == Decimal(impot)
            assert lignes["61711"] == Decimal(paie)

    def test_is_moteur_reference(self, demo):
        # Le moteur fiscal est la reference : 2025 = 17,5 % (bareme DGI),
        # 2026 = 20 %. Impot comptabilise = impot_du moteur, sans ecart.
        assert demo["stats_2025"]["is_2025"]["base_avant_is"] == "92000.00"
        assert demo["stats_2025"]["is_2025"]["impot"] == "16100.00"
        assert demo["stats_2025"]["is_2025"]["moteur_fiscal"]["impot_du"] == "16100.00"
        assert demo["stats_2026"]["is_2026"]["base_avant_is"] == "99800.00"
        assert demo["stats_2026"]["is_2026"]["impot"] == "19960.00"
        assert demo["stats_2026"]["is_2026"]["moteur_fiscal"]["impot_du"] == "19960.00"

    def test_aucune_od_calibration_ni_compensation(self, demo, db: Session):
        rows = db.execute(
            select(Entry).where(
                Entry.company_id == demo["company_id"],
                (Entry.label.ilike("%calibr%"))
                | (Entry.label.ilike("%complement%"))
                | (Entry.reference.ilike("%CALIB%"))
                | (Entry.reference.ilike("%CPLT%")),
            )
        ).scalars().all()
        assert rows == []

    def test_imm002_et_2834(self, demo, db: Session):
        from app.services import assets as assets_service

        company_id = demo["company_id"]
        immo2 = assets_service.get_asset(db, company_id, "IMM-002")
        assert immo2.valeur_origine == Decimal("30000.00")
        assert str(immo2.acquisition_date) == "2026-07-01"
        assert str(immo2.service_date) == "2026-07-01"
        assert assets_service.dotation_exercice(immo2, 2026) == Decimal("3000.00")
        assert demo_seed._solde_compte(
            db, company_id, "2834", date(2026, 1, 1), date(2026, 12, 31)
        ) == Decimal("-27000.00")

    def test_tva_tableau_qualifie(self, demo, db: Session):
        company_id = demo["company_id"]

        def solde(numero, year):
            return demo_seed._solde_compte(
                db, company_id, numero, date(year, 1, 1), date(year, 12, 31))

        # 2025 : collectee 72 000 ; recup. 24 000 (charges) + 12 000 (immos).
        assert solde("4455", 2025) == Decimal("-72000.00")
        assert solde("34552", 2025) == Decimal("24000.00")
        assert solde("34551", 2025) == Decimal("12000.00")
        # 2026 : reprise compensee (4456 solde) puis nouveaux flux.
        assert solde("4456", 2026) == Decimal("0.00")
        assert solde("4455", 2026) == Decimal("-86400.00")
        assert solde("34552", 2026) == Decimal("26880.00")
        assert solde("34551", 2026) == Decimal("6000.00")
        # Ecriture de reprise/compensation janvier 2026 (72 000).
        reprise = db.execute(
            select(Entry).where(
                Entry.company_id == company_id, Entry.reference == "TVA-2025")
        ).scalar_one()
        assert reprise.total_debit == Decimal("72000.00")

    def test_paie_gl_et_dettes(self, demo, db: Session):
        company_id = demo["company_id"]
        assert demo_seed._solde_compte(
            db, company_id, "4441", date(2025, 1, 1), date(2025, 12, 31)
        ) == Decimal("-12000.00")
        assert demo_seed._solde_compte(
            db, company_id, "4441", date(2026, 1, 1), date(2026, 12, 31)
        ) == Decimal("-14400.00")

    def test_dossier_paie_isole_et_dts(self, demo, db: Session):
        from app.models import PayrollRun, Payslip
        from app.services import edi_dts as edi_dts

        paie_id = demo["dossier_paie"]["company_id"]
        assert paie_id != demo["company_id"]
        runs = db.execute(
            select(PayrollRun).where(PayrollRun.company_id == paie_id)
        ).scalars().all()
        assert len(runs) == 24
        assert all(r.statut == "paye" for r in runs)
        bulletins = db.execute(
            select(Payslip).join(PayrollRun).where(PayrollRun.company_id == paie_id)
        ).scalars().all()
        assert len(bulletins) == 48
        company = db.get(Company, paie_id)
        dts = edi_dts.construire_dts(db, company, 2026)
        assert edi_dts.controles_bloquants(dts.get("controles", [])) == []
        # Le dossier oracle ne contient aucun bulletin (pas de pollution).
        principaux = db.execute(
            select(PayrollRun).where(PayrollRun.company_id == demo["company_id"])
        ).scalars().all()
        assert principaux == []

    def test_reset_idempotent(self, db: Session, mots_de_passe, monkeypatch):
        for var, valeur in MARQUEURS_OK.items():
            monkeypatch.setenv(var, valeur)
        session, moteur, isole = _moteurs_reset(db)
        try:
            first = demo_seed.seed_demo(session, mots_de_passe, verify=True)
            demo_seed.reset_demo_database(moteur)
            second = demo_seed.seed_demo(session, mots_de_passe, verify=True)
            assert first["oracle"]["controles"] == second["oracle"]["controles"]
            if isole:
                _ddl_postgres_valide()
        finally:
            _liberer_reset(session, moteur, isole)

    def test_exercices_distincts_et_statuts(self, demo, db: Session):
        rows = db.execute(
            select(FiscalYear).where(FiscalYear.company_id == demo["company_id"])
        ).scalars().all()
        assert {r.year: r.status for r in rows} == {2025: "closed", 2026: "open"}

    def test_pas_de_service_externe(self, db: Session, mots_de_passe, monkeypatch):
        import socket

        def _refuse(*args, **kwargs):
            raise AssertionError("acces reseau interdit pendant le seed DEMO")

        monkeypatch.setattr(socket, "socket", _refuse)
        demo_seed.seed_demo(db, mots_de_passe, verify=True)


# ---------------------------------------------------------------------------
# 7. EDI / liasse : moteur existant execute sur DEMO
# ---------------------------------------------------------------------------

class TestEdiLiasse:
    def test_releve_deductions_tva(self, demo, db: Session):
        from app.services import edi_tva as edi_tva

        company = db.get(Company, demo["company_id"])
        releve = edi_tva.collect_rd_lines(
            db, company, date(2025, 1, 1), date(2025, 12, 31))
        assert releve["totaux"]["nb_lignes"] == 3
        assert releve["totaux"]["mht"] == Decimal("120000.00")
        assert releve["totaux"]["tva"] == Decimal("24000.00")
        assert releve["anomalies"] == []
        xml = edi_tva.build_rd_xml(
            identifiant_fiscal=company.fiscal_id, annee=2025, periode=12,
            regime=1, lignes=releve["lignes"], declarant_nom=company.name)
        assert "<DeclarationReleveDeduction>" in xml

    def test_liasse_gap_fonctionnel_existant(self, demo, db: Session):
        # GAP FONCTIONNEL EXISTANT - NON CREE PAR LAC-DEMO-02 : la table de
        # correspondance codeEdi<->rubrique ne contient qu'une ligne d'exemple,
        # le moteur ne produit aucun tableau alimente (0 tableau, 0 cellule,
        # pas de XML). Donnees sources presentes et coherentes.
        from app.services import liasse_edi as liasse_edi

        company = db.get(Company, demo["company_id"])
        liasse = liasse_edi.construire_liasse(db, company, 2025)
        assert liasse["nb_tableaux"] == 0
        assert liasse["nb_cellules"] == 0
        assert liasse["resultat_fiscal"] == Decimal("92000.00")


# ---------------------------------------------------------------------------
# 8. Mots de passe : un par compte, jamais en Git
# ---------------------------------------------------------------------------

class TestMotsDePasse:
    def test_resolve_exige_les_cinq(self):
        env = {
            "DEMO_ADMIN1_PASSWORD": "Mot-de-passe-formation-01!",
            "DEMO_ADMIN2_PASSWORD": "Mot-de-passe-formation-02!",
            "DEMO_COMPTABLE1_PASSWORD": "Mot-de-passe-formation-03!",
            "DEMO_COMPTABLE2_PASSWORD": "Mot-de-passe-formation-04!",
        }
        with pytest.raises(demo_seed.DemoGuardError):
            demo_seed.resolve_demo_passwords(env)

    def test_resolve_refuse_mot_de_passe_court(self):
        env = {
            "DEMO_ADMIN1_PASSWORD": "court",
            "DEMO_ADMIN2_PASSWORD": "Mot-de-passe-formation-02!",
            "DEMO_COMPTABLE1_PASSWORD": "Mot-de-passe-formation-03!",
            "DEMO_COMPTABLE2_PASSWORD": "Mot-de-passe-formation-04!",
            "DEMO_LECTURE_PASSWORD": "Mot-de-passe-formation-05!",
        }
        with pytest.raises(demo_seed.DemoGuardError):
            demo_seed.resolve_demo_passwords(env)

    def test_ephemeres_distincts(self):
        mots = demo_seed.generate_ephemeral_passwords()
        assert len(mots) == 5
        assert len(set(mots.values())) == 5
        assert all(len(v) >= 12 for v in mots.values())

    def test_seed_users_refuse_si_manquant(self, db: Session):
        company = Company(name="x")
        db.add(company)
        db.flush()
        with pytest.raises(demo_seed.DemoGuardError):
            demo_seed.seed_demo_users(db, company, {})
        db.rollback()


# ---------------------------------------------------------------------------
# 9. Multi-utilisateur (conserve, rejoue dans la suite)
# ---------------------------------------------------------------------------

class TestMultiUtilisateur:
    def test_cinq_comptes_distincts(self, demo, db: Session):
        users = db.execute(
            select(User).where(User.email.like("demo.%@lacompta.ma"))
        ).scalars().all()
        assert {u.email for u in users} == {
            "demo.admin1@lacompta.ma", "demo.admin2@lacompta.ma",
            "demo.comptable1@lacompta.ma", "demo.comptable2@lacompta.ma",
            "demo.lecture@lacompta.ma",
        }
        assert all(u.is_active for u in users)
        assert all(not u.is_superadmin for u in users)
        assert all(demo["company_id"] in u.company_ids for u in users)

    def test_meme_role_meme_droits(self, demo, db: Session):
        def roles(email):
            return db.execute(
                select(User).where(User.email == email)
            ).scalar_one().role_codes

        assert roles("demo.admin1@lacompta.ma") == roles("demo.admin2@lacompta.ma") == {"ADMIN"}
        assert roles("demo.comptable1@lacompta.ma") == roles(
            "demo.comptable2@lacompta.ma") == {"COMPTABLE"}
        assert roles("demo.lecture@lacompta.ma") == {"LECTEUR"}

    def test_authentification_comptes_demo(self, demo, db: Session):
        mots = demo["mots_de_passe"]
        user = db.execute(
            select(User).where(User.email == "demo.comptable1@lacompta.ma")
        ).scalar_one()
        assert verify_password(mots["demo.comptable1@lacompta.ma"], user.password_hash)
        assert not verify_password("mauvais-mot-de-passe", user.password_hash)

    def test_sessions_independantes(self, demo, db: Session):
        admin1 = db.execute(
            select(User).where(User.email == "demo.admin1@lacompta.ma")
        ).scalar_one()
        comptable1 = db.execute(
            select(User).where(User.email == "demo.comptable1@lacompta.ma")
        ).scalar_one()
        token_a = create_access_token(str(admin1.id))
        token_b = create_access_token(str(comptable1.id))
        assert token_a != token_b
        assert decode_token(token_a)["sub"] == str(admin1.id)
        assert decode_token(token_b)["sub"] == str(comptable1.id)

    def test_actions_attribuables(self, demo, db: Session):
        company_id = demo["company_id"]
        exercice = db.execute(
            select(FiscalYear).where(
                FiscalYear.company_id == company_id, FiscalYear.year == 2026)
        ).scalar_one()
        journal = accounting_service.get_journal(db, company_id, "OD")
        admin1 = db.execute(
            select(User).where(User.email == "demo.admin1@lacompta.ma")
        ).scalar_one()
        comptable2 = db.execute(
            select(User).where(User.email == "demo.comptable2@lacompta.ma")
        ).scalar_one()
        lignes = [
            {"account_number": "5161", "debit": Decimal("100"), "label": "t"},
            {"account_number": "5141", "credit": Decimal("100"), "label": "t"},
        ]
        entry_a = accounting_service.create_entry(
            db, company_id=company_id, fiscal_year=exercice, journal=journal,
            entry_date=date(2026, 6, 15), label="Brouillon A",
            lines=lignes, created_by=admin1.id,
        )
        entry_b = accounting_service.create_entry(
            db, company_id=company_id, fiscal_year=exercice, journal=journal,
            entry_date=date(2026, 6, 15), label="Brouillon B",
            lines=lignes, created_by=comptable2.id,
        )
        accounting_service.validate_entry(db, entry_a, user_id=admin1.id)
        accounting_service.validate_entry(db, entry_b, user_id=comptable2.id)
        db.flush()
        assert entry_a.created_by == admin1.id
        assert entry_b.created_by == comptable2.id
        traces = db.execute(
            select(AuditLog).where(
                AuditLog.action == "ENTRY_VALIDATED",
                AuditLog.entity_id.in_([str(entry_a.id), str(entry_b.id)]),
            )
        ).scalars().all()
        assert {t.user_id for t in traces} == {admin1.id, comptable2.id}
        assert all(t.created_at is not None for t in traces)
        db.rollback()

    def test_acces_simultane_meme_dossier(self, tmp_path):
        url = f"sqlite:///{(tmp_path / 'compta_ma_demo.db').as_posix()}"
        engine = create_engine(url, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        with factory() as db:
            result = demo_seed.seed_demo(
                db, demo_seed.generate_ephemeral_passwords(), verify=True)
        company_id = result["company_id"]
        sessions = [factory() for _ in range(4)]
        try:
            from app.models import PayrollRun, ThirdParty
            from app.services import invoicing as invoicing_service

            tiers = sessions[0].execute(
                select(ThirdParty).where(
                    ThirdParty.company_id == company_id,
                    ThirdParty.code == "CLT-DEMO-01")
            ).scalar_one()
            company = sessions[0].get(Company, company_id)
            facture = invoicing_service.create_invoice(
                sessions[0], company=company, invoice_type="vente",
                partner=tiers, invoice_date=date(2026, 6, 15),
                lines=[{"designation": "Simultane A", "quantity": 1,
                        "unit_price": Decimal("1000"), "vat_rate": Decimal("20"),
                        "account_number": "7111"}],
            )
            sessions[0].flush()
            assert facture.status == "draft"

            balance = reporting_service.balance_generale(
                sessions[1], company_id, date(2026, 1, 1), date(2026, 12, 31))
            assert balance["equilibre"]

            paie_id = result["dossier_paie"]["company_id"]
            runs = sessions[2].execute(
                select(PayrollRun).where(PayrollRun.company_id == paie_id)
            ).scalars().all()
            assert len(runs) == 24

            cpc = reporting_service.income_statement(
                sessions[3], company_id, date(2026, 1, 1), date(2026, 12, 31))
            assert cpc["resultat"] == Decimal("79840.00")
        finally:
            for session in sessions:
                session.close()
            engine.dispose()


# ---------------------------------------------------------------------------
# Concurrence sur le meme objet + protection des ecritures validees
# ---------------------------------------------------------------------------

class TestConcurrence:
    def test_validation_concurrente_refusee(self, demo, db: Session):
        company_id = demo["company_id"]
        exercice = db.execute(
            select(FiscalYear).where(
                FiscalYear.company_id == company_id, FiscalYear.year == 2026)
        ).scalar_one()
        journal = accounting_service.get_journal(db, company_id, "OD")
        admin1 = db.execute(
            select(User).where(User.email == "demo.admin1@lacompta.ma")
        ).scalar_one()
        admin2 = db.execute(
            select(User).where(User.email == "demo.admin2@lacompta.ma")
        ).scalar_one()
        lignes = [
            {"account_number": "5161", "debit": Decimal("50"), "label": "t"},
            {"account_number": "5141", "credit": Decimal("50"), "label": "t"},
        ]
        entry = accounting_service.create_entry(
            db, company_id=company_id, fiscal_year=exercice, journal=journal,
            entry_date=date(2026, 7, 1), label="Objet partage",
            lines=lignes, created_by=admin1.id,
        )
        db.flush()
        accounting_service.validate_entry(db, entry, user_id=admin1.id)
        with pytest.raises(accounting_service.EntryImmutableError):
            accounting_service.update_draft_entry(
                db, entry, label="Ecrase par B", user_id=admin2.id)
        with pytest.raises(accounting_service.EntryImmutableError):
            accounting_service.delete_draft_entry(db, entry, user_id=admin2.id)
        reversal = accounting_service.reverse_entry(
            db, entry, "correction B", reversal_date=date(2026, 7, 2),
            user_id=admin2.id)
        assert reversal.created_by == admin2.id
        assert reversal.reversed_entry_id == entry.id
        db.rollback()

    def test_facture_validee_non_modifiable_silencieusement(self, demo, db: Session):
        company_id = demo["company_id"]
        facture = db.execute(
            select(Invoice).where(
                Invoice.company_id == company_id,
                Invoice.status != "draft")
        ).scalars().first()
        assert facture is not None
        with pytest.raises(accounting_service.AccountingError):
            from app.services import invoicing as invoicing_service
            invoicing_service.validate_invoice(db, facture, user_id=None)
        db.rollback()

    def test_exercice_clos_interdit(self, demo, db: Session):
        company_id = demo["company_id"]
        exercice_2025 = db.execute(
            select(FiscalYear).where(
                FiscalYear.company_id == company_id, FiscalYear.year == 2025)
        ).scalar_one()
        journal = accounting_service.get_journal(db, company_id, "OD")
        with pytest.raises(accounting_service.FiscalYearClosedError):
            accounting_service.create_entry(
                db, company_id=company_id, fiscal_year=exercice_2025,
                journal=journal, entry_date=date(2025, 12, 31),
                label="Interdit", lines=[
                    {"account_number": "5161", "debit": Decimal("1")},
                    {"account_number": "5141", "credit": Decimal("1")},
                ],
            )
        db.rollback()
