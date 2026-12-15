"""WS04 differential acceptance: real GETs, signed notices and preference isolation."""
from datetime import datetime, timezone
import secrets
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request
from app.core.config import settings
from app.core.security import decode_token
from app.db.base import Base
from app.db.seed import create_user, seed_roles, create_company, get_or_create_fiscal_year
from app.db.session import get_db
from app.main import app
from app.services.sessions import create_session
from app.web.deps import SESSION_COOKIE, csrf_token_for_jti, format_casablanca
from app.web.notifications import notice_redirect, read_notice
from app.web.read_period import COOKIE


@pytest.fixture
def period_env(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread':False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(settings,'mfa_required_all',False)
    monkeypatch.setattr(settings,'mfa_required_privileged',False)
    monkeypatch.setattr(settings,'environment','test')
    monkeypatch.setattr(settings,'debug',True)
    monkeypatch.setattr(settings,'secret_key',secrets.token_urlsafe(48))
    from app import main
    monkeypatch.setattr(main,'session_scope',factory)
    with factory() as db:
        seed_roles(db)
        a = create_company(db,'Dossier WS04 A',2026)
        get_or_create_fiscal_year(db,a,2025)
        b = create_company(db,'Dossier WS04 B',2026)
        u = create_user(db,'period@example.test',secrets.token_urlsafe(24),roles=('COMPTABLE',),company=a)
        from app.core.workspace_policy import grant_company_roles
        grant_company_roles(db,u.id,b.id,('COMPTABLE',))
        outsider = create_user(db,'other-period@example.test',secrets.token_urlsafe(24),roles=('COMPTABLE',),company=a)
        db.commit()
        token = create_session(db,u,mfa_passed=True)
        other = create_session(db,outsider,mfa_passed=True)
        aid, bid = a.id,b.id
    def dep():
        with factory() as db:
            yield db
    old=app.dependency_overrides.copy()
    app.dependency_overrides[get_db]=dep
    try:
        with TestClient(app) as c:
            c.cookies.set(SESSION_COOKIE,token)
            yield c, token, other, aid, bid
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old)
        engine.dispose()


def test_preference_explicit_override_and_dossier_switch(period_env):
    c,token,other,aid,bid=period_env
    csrf=csrf_token_for_jti(decode_token(token)['jti'])
    assert c.post('/workspace/exercice',data={'year':2025},follow_redirects=False).status_code==403
    r=c.post('/workspace/exercice',data={'year':2025,'csrf_token':csrf},follow_redirects=False)
    assert r.status_code==303 and r.headers['location']=='/?year=2025'
    cookie=c.cookies.get(COOKIE)
    assert cookie.startswith(f'{aid}:2025:') and 'HttpOnly' in r.headers['set-cookie']
    for path in ('/etats/balance','/etats/cpc','/etats/bilan'):
        r=c.get(path)
        assert r.status_code==200, r.text[:500]
        assert 'Consultation : exercice <strong>2025</strong>' in r.text
    r=c.get('/etats/balance?year=2026')
    assert 'Consultation : exercice <strong>2026</strong>' in r.text
    assert 'Consultation : exercice <strong>2025</strong>' in c.get('/etats/balance').text
    assert c.post('/workspace/exercice',data={'year':2024,'csrf_token':csrf},follow_redirects=False).status_code==403
    # another session cannot reuse a preference, even on the same company
    c.cookies.clear(); c.cookies.set(SESSION_COOKIE,other); c.cookies.set(COOKIE,cookie)
    assert 'Consultation : exercice <strong>2026</strong>' in c.get('/etats/balance').text
    c.cookies.clear(); c.cookies.set(SESSION_COOKIE,token); c.cookies.set(COOKIE,cookie)
    r=c.post('/workspace/dossier',data={'company_id':bid,'destination':'dashboard','csrf_token':csrf},follow_redirects=False)
    assert r.status_code==303
    c.cookies.set(COOKIE,cookie)  # replay old cookie after changing dossier
    assert 'Consultation : exercice <strong>2026</strong>' in c.get('/etats/balance').text


def test_tampered_preference_and_unsigned_message(period_env):
    c,token,_,aid,_=period_env
    c.cookies.set(COOKIE,f'{aid}:2025:'+'0'*64)
    r=c.get('/etats/balance?msg=Faux%20succ%C3%A8s&level=success')
    assert r.status_code==200 and 'Consultation : exercice <strong>2026</strong>' in r.text
    assert 'Faux succès' not in r.text


def req(location):
    u=urlsplit(location)
    return Request({'type':'http','method':'GET','path':u.path,'headers':[],'query_string':u.query.encode(),'scheme':'http','server':('testserver',80)})


def test_signed_notice_message_level_path_and_expiry(monkeypatch):
    from app.web import notifications as n
    monkeypatch.setattr(n.time,'time',lambda:10000)
    loc=notice_redirect('/formation?year=2026','Devoir publié.','success').headers['location']
    assert read_notice(req(loc))==('Devoir publié.','success')
    for changed in (loc.replace('success','error'),loc.replace('/formation','/sessions'),loc.replace('Devoir','Dossier')):
        assert read_notice(req(changed))==(None,'info')
    monkeypatch.setattr(n.time,'time',lambda:10301)
    assert read_notice(req(loc))==(None,'info')


def test_casablanca_session_datetime():
    # Decret n. 2.26.530 du 25 juin 2026 : retour au GMT le 20 septembre.
    for month, expected in ((7, '15/07/2026 16:00'), (12, '15/12/2026 15:00')):
        value = datetime(2026, month, 15, 15, 0)
        assert format_casablanca(value).startswith(expected)
        assert format_casablanca(value.replace(tzinfo=timezone.utc)).startswith(expected)


def test_pdf_export_uses_selected_period(period_env, monkeypatch):
    c, token, _, _, _ = period_env
    csrf = csrf_token_for_jti(decode_token(token)['jti'])
    assert c.post('/workspace/exercice', data={'year':2025,'csrf_token':csrf},follow_redirects=False).status_code == 303
    from app.web import routes
    seen = []
    def pdf(db, company, year):
        seen.append((company.id, year))
        return b'%PDF-test'
    monkeypatch.setattr(routes.documents_pdf,'pdf_bilan_synthese',pdf)
    assert c.get('/etats/bilan/pdf').status_code == 200
    assert c.get('/etats/bilan/pdf?year=2026').status_code == 200
    assert [y for _, y in seen] == [2025,2026]
