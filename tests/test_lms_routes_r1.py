"""Vérification ciblée des routes web LMS LAC-ACADEMY-CORE-01-R1 (catalogue, sessions)."""
from fastapi.testclient import TestClient
from app.main import app
from app.db.session import get_db
from app.services.sessions import create_session
from app.core.security import decode_token
from app.web.deps import csrf_token_for_jti, SESSION_COOKIE


def _client_logged_in(db, user):
    app.dependency_overrides[get_db] = lambda: db
    from app.models import UserTotp
    from app.services import totp
    from datetime import datetime
    if db.get(UserTotp,user.id) is None:
        db.add(UserTotp(user_id=user.id, secret_encrypted=totp.encrypt_secret(totp.generate_secret()), enabled=True, confirmed_at=datetime.utcnow(), last_counter=-1))
        db.commit()
    token = create_session(db, user, mfa_passed=True)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, token)
    return client, token


def test_lms_index_admin(db, ctx, monkeypatch):
    monkeypatch.setenv('LACOMPTA_ENV', 'demo')
    monkeypatch.setenv('DEMO_INSTANCE_ID', 'lacompta-demo')
    from app.core.config import settings
    monkeypatch.setattr(settings, 'environment', 'test')
    admin = ctx['user']
    client, token = _client_logged_in(db, admin)
    try:
        r = client.get('/lms', follow_redirects=False)
        assert r.status_code == 200, r.text
        assert 'Catalogue pédagogique' in r.text
    finally:
        app.dependency_overrides.clear()
        client.close()


def test_lms_index_delegue(db, ctx, monkeypatch):
    monkeypatch.setenv('LACOMPTA_ENV', 'demo')
    monkeypatch.setenv('DEMO_INSTANCE_ID', 'lacompta-demo')
    from app.core.config import settings
    monkeypatch.setattr(settings, 'environment', 'test')
    from app.db.seed import create_user, seed_roles
    seed_roles(db)
    admin = ctx['user']
    formateur = create_user(db, 'formateur-lms@example.test', 'secret', full_name='Formateur LMS', roles=('LECTEUR',))
    db.commit()
    tr = __import__('app.services.training', fromlist=['grant_delegation'])
    tr.grant_delegation(db, admin.id, formateur.id, 30)
    db.commit()
    client, token = _client_logged_in(db, formateur)
    try:
        r = client.get('/lms', follow_redirects=False)
        assert r.status_code == 200, r.text
        assert 'Catalogue pédagogique' in r.text
    finally:
        app.dependency_overrides.clear()
        client.close()


def test_lms_redirect_unauth(db, ctx):
    client = TestClient(app)
    r = client.get('/lms', follow_redirects=False)
    assert r.status_code == 303
    assert '/connexion' in r.headers.get('location', '')


def test_catalogue_refuse_identite_non_habilitee(db, ctx, monkeypatch):
    from app.core.config import settings
    from app.db.seed import create_user
    monkeypatch.setattr(settings, 'environment', 'test')
    user = create_user(db, 'etranger-lms@example.test', 'secret', roles=())
    db.commit()
    client, _ = _client_logged_in(db, user)
    try:
        assert client.get('/lms/catalogue', follow_redirects=False).status_code == 403
    finally:
        app.dependency_overrides.clear()
        client.close()
