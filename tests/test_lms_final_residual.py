"""Contrats résiduels, sans DB cible ni envoi réel."""
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text, select
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.core.config import settings
from app.core.password_policy import minimum_password_length, validate_new_password
from app.services.sessions import create_session, validate_session, MustEnrollMfa
from app.core.security import decode_token
from app.models.training import TrainingProgram, TrainingSpace, TrainingMember, TrainingSessionProgram
from app.services import lms, training as tr
from app.db.seed import create_user


def test_password_policy_and_enrollment_gate(db, ctx, monkeypatch):
    monkeypatch.setenv("LACOMPTA_ENV","demo")
    monkeypatch.setenv("DEMO_INSTANCE_ID","lacompta-demo")
    monkeypatch.setattr(settings,"mfa_required_all",True)
    assert minimum_password_length() == 8
    assert validate_new_password("z9Qv!p7") and not validate_new_password("z9Qv!p7R")
    assert validate_new_password("password")
    token = create_session(db,ctx["user"],mfa_passed=False)
    with pytest.raises(MustEnrollMfa):
        validate_session(db,decode_token(token))
    monkeypatch.setattr(settings,"mfa_required_all",False)
    assert minimum_password_length() == 15
    monkeypatch.setattr(settings,"mfa_required_all",True)
    monkeypatch.delenv("DEMO_INSTANCE_ID")
    assert minimum_password_length() == 15


def test_catalogue_sql_pagination_100(db, ctx, monkeypatch):
    monkeypatch.setattr(settings,"environment","test")
    for i in range(100):
        lms.create_program(db,ctx["user"].id,f"Catalogue test {i:03d}")
    db.flush()
    first,total = lms.list_programs(db,1,20,"Catalogue test")
    last,total2 = lms.list_programs(db,5,20,"Catalogue test")
    assert total == total2 == 100 and len(first) == len(last) == 20
    assert not {p.id for p in first}.intersection(p.id for p in last)


def test_version_binding_and_delegate_scope(db,ctx,monkeypatch):
    monkeypatch.setattr(settings,"environment","test")
    admin=ctx["user"]
    trainer=create_user(db,"delegate-final@example.test","secret",roles=())
    learner=create_user(db,"learner-final@example.test","secret",roles=())
    socle=tr.create_space(db,admin.id,"Socle","group")
    tr.enroll(db,admin.id,socle.id,learner.id)
    tr.grant_delegation(db,admin.id,trainer.id)
    p=lms.create_program(db,admin.id,"Programme")
    v=lms.create_draft(db,admin.id,p.id)
    lms.add_module(db,admin.id,v.id,"Cours")
    lms.publish_draft(db,admin.id,v.id)
    s,_,_=lms.create_session_from_program(db,trainer.id,p.id,"Session")
    assert s.max_learners==6 and s.draft and s.responsible_trainer_id==trainer.id
    with pytest.raises(lms.LmsDenied):
        lms.enroll_participant(db,trainer.id,s.id,learner.id,p.id)
    lms.enroll_participant(db,trainer.id,s.id,email=learner.email)
    assert db.get(TrainingMember,(s.id,learner.id)) is not None
    children=list(db.scalars(select(TrainingSpace).where(TrainingSpace.parent_group_id==s.id)))
    assert len(children)==1 and lms.session_version(db,children[0]).id==v.id
    assert db.get(TrainingSessionProgram,s.id).version_id==v.id


def test_migration_tr03c_sqlite_fk_and_history():
    path=next((Path(__file__).resolve().parents[1]/"alembic"/"versions").glob("tr03c*.py"))
    spec=importlib.util.spec_from_file_location("academy_tr03c",path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine=create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=ON"))
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE training_spaces (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(text("INSERT INTO users VALUES (1)"))
        conn.execute(text("INSERT INTO training_spaces VALUES (7,'historique')"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        assert conn.execute(text("SELECT name FROM training_spaces WHERE id=7")).scalar_one()=="historique"
        conn.execute(text("INSERT INTO training_programs (id,organization_id,name,created_by,created_at) VALUES (1,0,'P',1,CURRENT_TIMESTAMP)"))
        for n in (1,2,3):
            conn.execute(text("INSERT INTO training_program_versions (id,program_id,organization_id,version_number,is_current) VALUES (:n,1,0,:n,0)"),{"n":n})
        conn.execute(text("INSERT INTO training_session_programs VALUES (7,1)"))
        assert conn.execute(text("PRAGMA foreign_key_check")).all()==[]
    engine.dispose()
