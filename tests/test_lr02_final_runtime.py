"""Recette différentielle sur archive Git complète, jamais une base réelle."""
from datetime import date
from decimal import Decimal
import importlib
import pytest
from sqlalchemy import create_engine, inspect, select
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models import Company, User
from app.models.fiscal_evidence import FiscalEvidence
from app.services import edi_tva, edi_dts, vat
from app.services.fiscal_evidence_store import evidence_summary
from test_lr02_tva_dts import fictif, state, salarie, bulletin
from test_lr_final_consistency import isolated

def test_fiscal_values_null(db, fictif):
    before=state(db)
    r=vat.vat_return(db,fictif.id,date(2026,1,1),date(2026,1,31))
    assert r["tva_a_payer"] is None and r["credit_tva_a_reporter"] is None
    assert r["montant_a_declarer"] is None and not r["depot_autorise"]
    assert r["solde_comptable_positif"] == r["solde_comptable_negatif_absolu"] == Decimal(0)
    assert state(db)==before

def test_low_level_export_guard():
    with pytest.raises(edi_tva.EdiTvaError,match="LR02-TVA"):
        edi_tva.build_rd_xml(identifiant_fiscal="1234567",annee=2026,periode=1,regime=1,lignes=[])
    with pytest.raises(edi_dts.DtsError,match="LR02-DTS"):
        edi_dts.build_dts_xml({},forcer=True)

def test_evidence_isolated(db, isolated):
    from app.db import seed
    client,admin,company,*_=isolated
    other=seed.create_company(db,"AUTRE FICTIF",2026)
    r=FiscalEvidence(company_id=company.id,kind="tva_regime",subject_id=company.id,
       valid_from=date(2026,1,1),valid_to=date(2026,12,31),reference="TEST",
       sha256="a"*64,recorded_by=admin.id,legal_reference="TEST",
       payload={"exigibilite":"encaissement","periodicite":"mensuel"})
    db.add(r);db.flush()
    start,end=date(2026,1,1),date(2026,1,31)
    a=evidence_summary(db,company.id,start,end,"tva_");b=evidence_summary(db,other.id,start,end,"tva_")
    assert a["pieces_valides_structure"]==1 and a["regime_documente"]
    assert b["pieces_valides_structure"]==0 and b["regime_documente"] is None
    assert not a["qualification_reglementaire"]

def test_migration_additive_isolated():
    # Isolated schema with minimal FK targets; not a full migration-chain test.
    engine=create_engine("sqlite://")
    from pathlib import Path
    from importlib.util import spec_from_file_location, module_from_spec
    path=Path(__file__).resolve().parents[1]/"alembic/versions/lr02a20261217_fiscal_evidence.py"
    spec=spec_from_file_location("lr02_migration",path);mod=module_from_spec(spec);spec.loader.exec_module(mod)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE companies (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO companies VALUES (1)")
        conn.exec_driver_sql("INSERT INTO users VALUES (1)")
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            assert "fiscal_evidence" in inspect(conn).get_table_names()
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM fiscal_evidence").scalar_one()==0
            mod.downgrade()
        assert conn.exec_driver_sql("SELECT id FROM companies").scalar_one()==1
        assert conn.exec_driver_sql("SELECT id FROM users").scalar_one()==1
    engine.dispose()

def test_dts_hold_route_before_data(db, isolated):
    from app.web.deps import SESSION_COOKIE
    client,admin,company,*_=isolated
    headers={"Authorization":"Bearer "+client.cookies.get(SESSION_COOKIE)}
    for path in ("/api/payroll/dts/2026/xml","/api/payroll/dts/2026/validation-xsd"):
        r=client.get(path,headers=headers)
        assert r.status_code==400 and "LR02-DTS" in r.text and "attachment" not in r.headers.get("content-disposition","")
