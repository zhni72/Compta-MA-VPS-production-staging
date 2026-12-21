"""Differential requirements only: traceability, two candidates, existing free-text contract."""
from datetime import date
import secrets
import pytest
from sqlalchemy import select, func
from app.core.config import settings
from app.db.seed import create_user
from app.models import Entry, FiscalYear, Journal
from app.models.training import TrainingSubmissionEntry
from app.services import training as tr
from app.services.accounting import create_entry


def test_structured_training_evidence(db, ctx, monkeypatch):
    monkeypatch.setattr(settings, 'environment', 'test')
    admin = ctx['user']
    def person(name):
        return create_user(db, name+'@training03.example.test', secrets.token_urlsafe(24), full_name=name, roles=())
    teacher, a, b, other_teacher = [person(x) for x in ('Formateur03', 'Stagiaire03A', 'Stagiaire03B', 'Formateur03Bis')]
    group = tr.create_space(db, admin.id, 'Groupe premium', 'group', trainer_id=teacher.id)
    tr.enroll(db, admin.id, group.id, other_teacher.id, 'trainer')
    for u in (a,b):
        tr.enroll(db, admin.id, group.id, u.id, 'learner')
    task = tr.add_task(db, teacher.id, group.id, 'Apport fictif', 'Saisie 5141/1111', 'entry', 2026)
    # Dossier individuel provisionné automatiquement à l'affectation : aucune preuve avant saisie.
    ca = tr.learner_case(db, group, a.id)
    cb = tr.learner_case(db, group, b.id)
    assert ca.parent_group_id == group.id and cb.parent_group_id == group.id and ca.company_id != cb.company_id
    assert tr.eligible_entries(db, group, task, a.id)[1] == []
    with pytest.raises(tr.TrainingDenied):
        tr.add_task(db, teacher.id, group.id, 'Année absente', 'Consigne', 'entry', 2099)
    # Rattrapage explicite : même moteur unique, idempotent, aucun doublon.
    assert tr.distribute_case(db, teacher.id, group.id, a.id, 'Cas A').id == ca.id
    assert tr.distribute_case(db, teacher.id, group.id, b.id, 'Cas B').id == cb.id

    def entry(case, author, year=2026, validate=True, label='Apport'):
        fy = db.scalar(select(FiscalYear).where(FiscalYear.company_id==case.company_id,FiscalYear.year==year))
        journal = db.scalar(select(Journal).where(Journal.company_id==case.company_id,Journal.code=='BQ'))
        return create_entry(db, company_id=case.company_id, fiscal_year=fy, journal=journal,
            entry_date=date(year,12,20), label=label, lines=[
                {'account_number':'5141','debit':1000,'credit':0},
                {'account_number':'1111','debit':0,'credit':1000}],
            created_by=author.id, validate=validate)
    ea = entry(ca,a,label='Preuve privée A')
    eb = entry(cb,b,label='Preuve privée B')
    old = entry(ca,a,2025)
    draft = entry(ca,a,validate=False)
    collective = entry(group,a)
    assert [e.id for e in tr.eligible_entries(db,group,task,a.id)[1]] == [ea.id]
    for rejected in ([], [eb.id], [old.id], [draft.id], [collective.id], [ea.id,ea.id]):
        with pytest.raises(tr.TrainingDenied):
            tr.submit(db,a.id,group.id,task.id,'Refus',rejected)
    sa = tr.submit(db,a.id,group.id,task.id,'Remise A',[ea.id])
    sb = tr.submit(db,b.id,group.id,task.id,'Remise B',[eb.id])
    assert db.scalar(select(func.count()).select_from(TrainingSubmissionEntry)) == 2
    assert [e.id for e in tr.submission_evidence(db,group,task,sa,teacher.id,'trainer')] == [ea.id]
    with pytest.raises(tr.TrainingDenied):
        tr.submission_evidence(db,group,task,sb,a.id,'learner')
    with pytest.raises(tr.TrainingDenied):
        tr.review(db,other_teacher.id,group.id,task.id,a.id,20,'Non autorisé')
    tr.review(db,teacher.id,group.id,task.id,a.id,20,'Excellent')
    assert sa.score == 20 and sb.score is None
    assert [x.user_id for x in tr.task_view(db,a.id,group.id)[3]] == [a.id]
    # The legacy default remains entirely unlinked and accepts free text.
    historical = tr.add_task(db,teacher.id,group.id,'Devoir libre','Consigne')
    h = tr.submit(db,a.id,group.id,historical.id,'Réponse libre')
    tr.review(db,teacher.id,group.id,historical.id,a.id,18,'Conservé')
    assert h.score==18 and tr.submission_evidence(db,group,historical,h,a.id,'learner')==[]
    assert db.scalar(select(func.count()).select_from(TrainingSubmissionEntry))==2

    # New trainer/learner views and task-context authorization over the real HTTP routes.
    from fastapi.testclient import TestClient
    from app.main import app
    from app.db.session import get_db
    from app.services.sessions import create_session
    from app.core.security import decode_token
    from app.web.deps import csrf_token_for_jti, SESSION_COOKIE
    monkeypatch.setattr(settings,'mfa_required_privileged',False)
    monkeypatch.setattr(settings,'mfa_required_all',False)
    monkeypatch.setattr(settings,'secret_key',secrets.token_urlsafe(48))
    next_task = tr.add_task(db,teacher.id,group.id,'Nouveau devoir','Consignes','entry',2026)
    db.commit()
    old_overrides=app.dependency_overrides.copy()
    app.dependency_overrides[get_db]=lambda:db
    try:
        with TestClient(app) as client:
            token=create_session(db,a,mfa_passed=True)
            client.cookies.set(SESSION_COOKIE,token)
            r=client.get(f'/formation/{group.id}')
            assert r.status_code==200 and 'Preuve privée A' in r.text
            assert 'Preuve privée B' not in r.text and 'Stagiaire03B' not in r.text
            csrf=csrf_token_for_jti(decode_token(token)['jti'])
            r=client.post(f'/formation/{group.id}/devoirs/{next_task.id}/travailler',
                data={'csrf_token':csrf},follow_redirects=False)
            assert r.status_code==303 and r.headers['location'].startswith('/ecritures?date_from=2026')
            assert client.cookies.get('compta_company')==str(ca.company_id)
            client.cookies.clear()
            client.cookies.set(SESSION_COOKIE,create_session(db,teacher,mfa_passed=True))
            r=client.get(f'/formation/{group.id}')
            assert r.status_code==200 and 'Preuve privée B' in r.text
            assert 'Stagiaire03A' in r.text and 'Stagiaire03B' in r.text and '20/20' in r.text
            assert f'DEV-{task.id:06d}' in r.text
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old_overrides)


def test_additive_training_migration_preserves_rows():
    import importlib.util
    from pathlib import Path
    from sqlalchemy import create_engine, text, inspect
    from sqlalchemy.exc import IntegrityError
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path=Path(__file__).resolve().parents[1]/'alembic/versions/tr03a20261220_training_evidence.py'
    spec=importlib.util.spec_from_file_location('tr03_migration',path)
    m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    engine=create_engine('sqlite://')
    with engine.begin() as conn:
        assert conn.execute(text('PRAGMA foreign_keys')).scalar()==1
        conn.execute(text('CREATE TABLE training_tasks (id INTEGER PRIMARY KEY, title VARCHAR(150) NOT NULL)'))
        conn.execute(text('CREATE TABLE training_submissions (task_id INTEGER NOT NULL REFERENCES training_tasks(id), user_id INTEGER NOT NULL, answer TEXT, score INTEGER, PRIMARY KEY (task_id,user_id))'))
        conn.execute(text('CREATE TABLE entries (id INTEGER PRIMARY KEY)'))
        conn.execute(text("INSERT INTO training_tasks VALUES (1,'FQ01')"))
        conn.execute(text("INSERT INTO training_submissions VALUES (1,7,'Historique',20)"))
        with Operations.context(MigrationContext.configure(conn)):
            m.upgrade()
        assert conn.execute(text('SELECT title,work_type,fiscal_year FROM training_tasks')).one()==('FQ01','text',None)
        assert conn.execute(text('SELECT answer,score FROM training_submissions')).one()==('Historique',20)
        assert conn.execute(text('SELECT COUNT(*) FROM training_submission_entries')).scalar()==0
        assert 'ix_training_submission_entries_entry_id' in {x['name'] for x in inspect(conn).get_indexes('training_submission_entries')}
        assert conn.execute(text('PRAGMA foreign_keys')).scalar()==1
        assert conn.execute(text('PRAGMA foreign_key_check')).all()==[]
        assert 'ck_training_task_work_type' in {x['name'] for x in inspect(conn).get_check_constraints('training_tasks')}
        # Verify protection on future writes and the new composite evidence FK.
        for invalid in ("UPDATE training_tasks SET work_type='entry' WHERE id=1",
                        "UPDATE training_tasks SET fiscal_year=2026 WHERE id=1",
                        "UPDATE training_tasks SET work_type='invalid' WHERE id=1"):
            with pytest.raises(IntegrityError):
                conn.execute(text(invalid))
        conn.execute(text("INSERT INTO training_tasks (id,title,work_type,fiscal_year) VALUES (2,'Nouveau','entry',2026)"))
        conn.execute(text("INSERT INTO entries VALUES (1)"))
        with pytest.raises(IntegrityError):
            conn.execute(text("INSERT INTO training_submission_entries VALUES (2,7,1)"))
        assert conn.execute(text('SELECT answer,score FROM training_submissions')).one()==('Historique',20)
        assert conn.execute(text('PRAGMA foreign_key_check')).all()==[]
    engine.dispose()
