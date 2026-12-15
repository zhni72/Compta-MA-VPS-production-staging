"""Differential security tests, no accounting reference data or SMTP required."""
from datetime import timedelta
import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.security import decode_token
from app.db.base import Base
from app.db.seed import create_user
from app.models import UserSession
from app.services.sessions import create_session, create_mfa_pending_token, _now
from app.web.deps import SESSION_COOKIE, MFA_PENDING_COOKIE
from app import main


@pytest.fixture
def refusal_env(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(main, 'session_scope', factory)
    monkeypatch.setattr(settings, 'secret_key', secrets.token_urlsafe(48))
    monkeypatch.setattr(settings, 'mfa_required_all', False)
    monkeypatch.setattr(settings, 'mfa_required_privileged', False)
    with factory() as db:
        user = create_user(db, 'ws04@example.test', secrets.token_urlsafe(24), full_name='Identite WS04 test', roles=())
        token = create_session(db, user, mfa_passed=True)
        jti = decode_token(token)['jti']
        row = db.get(UserSession, jti)
        row.last_seen_at = _now() - timedelta(minutes=2)
        db.commit()
        last_seen = row.last_seen_at
        pending = create_mfa_pending_token(user)
    with TestClient(main.app) as client:
        yield client, factory, token, jti, last_seen, pending
    engine.dispose()


@pytest.mark.parametrize('headers', [{}, {'Origin': 'https://unrelated.example.test'}])
def test_early_refusal_keeps_only_verified_identity(refusal_env, headers):
    client, factory, token, jti, last_seen, _ = refusal_env
    client.cookies.set(SESSION_COOKIE, token)
    r = client.post('/deconnexion', headers=headers, follow_redirects=False)
    assert r.status_code == 403
    assert 'Identite WS04 test' in r.text and 'id="personal-menu"' in r.text
    assert 'id="global-company"' not in r.text and 'id="nav-commerce"' not in r.text
    assert 'no-store' in r.headers['cache-control']
    with factory() as db:
        row = db.get(UserSession, jti)
        assert row.last_seen_at == last_seen and row.revoked_at is None


@pytest.mark.parametrize('state', ['forged', 'revoked', 'expired', 'pending', 'enrollment_required'])
def test_early_refusal_does_not_disclose_invalid_identity(refusal_env, monkeypatch, state):
    client, factory, token, jti, _, pending = refusal_env
    if state == 'forged':
        token = 'not-a-signed-token'
    elif state in ('revoked', 'expired'):
        with factory() as db:
            row = db.get(UserSession, jti)
            if state == 'revoked':
                row.revoked_at = _now()
            else:
                row.absolute_expires_at = _now() - timedelta(seconds=1)
            db.commit()
    elif state == 'pending':
        client.cookies.set(MFA_PENDING_COOKIE, pending)
        token = pending
    elif state == 'enrollment_required':
        monkeypatch.setattr(settings, 'mfa_required_all', True)
    client.cookies.set(SESSION_COOKIE, token)
    r = client.post('/deconnexion', follow_redirects=False)
    assert r.status_code == 403
    assert 'Identite WS04 test' not in r.text and 'id="personal-menu"' not in r.text
