"""Use the real pedagogical service and routes, without accounting seed files."""
import secrets
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app.core.config import settings
from app.db.base import Base
from app.db.seed import create_user, seed_roles
from app.db.session import get_db
from app.services import training as tr
from app.services.sessions import create_session
from app.core.security import decode_token
from app.web.deps import SESSION_COOKIE, csrf_token_for_jti
from app.main import app


def test_training_queue_and_learner_scope(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread':False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(settings,'mfa_required_all',False)
    monkeypatch.setattr(settings,'mfa_required_privileged',False)
    monkeypatch.setattr(settings,'environment','test')
    monkeypatch.setattr(settings,'secret_key',secrets.token_urlsafe(48))
    from app import main
    monkeypatch.setattr(main,'session_scope',factory)
    with factory() as db:
        seed_roles(db)
        def user(email, name, admin=False):
            return create_user(db,email,secrets.token_urlsafe(24),full_name=name,roles=(),is_superadmin=admin)
        admin=user('admin-ws04@example.test','Admin',True)
        teacher=user('trainer-ws04@example.test','Formateur')
        a=user('a-ws04@example.test','Stagiaire A')
        b=user('b-ws04@example.test','Stagiaire B')
        space=tr.create_space(db,admin.id,'Formation WS04','group',trainer_id=teacher.id)
        tr.enroll(db,admin.id,space.id,a.id,'learner')
        tr.enroll(db,admin.id,space.id,b.id,'learner')
        task=tr.add_task(db,teacher.id,space.id,'Devoir test','Consigne')
        tr.submit(db,a.id,space.id,task.id,'Reponse privee A')
        tr.submit(db,b.id,space.id,task.id,'Reponse privee B')
        tr.review(db,teacher.id,space.id,task.id,b.id,15,'Correction B')
        db.commit()
        url=f'/formation/{space.id}'
        review_url=f'{url}/devoirs/{task.id}/remises/{a.id}/evaluation'
        teacher_token=create_session(db,teacher,mfa_passed=True)
        a_token=create_session(db,a,mfa_passed=True)
    def dependency():
        with factory() as db:
            yield db
    old=app.dependency_overrides.copy()
    app.dependency_overrides[get_db]=dependency
    try:
        with TestClient(app) as client:
            client.cookies.set(SESSION_COOKIE,teacher_token)
            home=client.get('/formation')
            assert home.status_code==200 and 'À corriger : 1' in home.text and 'Reponse privee A' not in home.text
            r=client.get(url)
            assert r.status_code==200, r.text
            assert 'Corrections à effectuer' in r.text and 'Évaluations terminées' in r.text
            assert r.text.count(f'action="{review_url}"')==1
            assert 'Correction B' in r.text and 'Reponse privee A' in r.text
            csrf=csrf_token_for_jti(decode_token(teacher_token)['jti'])
            r=client.post(review_url,data={'score':17,'feedback':'Correction A','csrf_token':csrf},follow_redirects=False)
            assert r.status_code==303
            r=client.get(url)
            assert 'Aucune remise en attente de correction.' in r.text
            assert f'action="{review_url}"' not in r.text
            client.cookies.clear()
            client.cookies.set(SESSION_COOKIE,a_token)
            home=client.get('/formation')
            assert home.status_code==200 and 'À remettre : 0' in home.text and 'Reponse privee B' not in home.text
            r=client.get(url)
            assert r.status_code==200 and 'Note : 17/20' in r.text
            assert 'Reponse privee B' not in r.text and 'Correction B' not in r.text
            assert 'Corrections à effectuer' not in r.text
            csrf=csrf_token_for_jti(decode_token(a_token)['jti'])
            assert client.post(review_url,data={'score':20,'feedback':'Interdit','csrf_token':csrf},follow_redirects=False).status_code==403
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old)
        engine.dispose()
