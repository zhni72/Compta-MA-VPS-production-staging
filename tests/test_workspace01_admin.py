"""Contrôles d'administration organisationnelle, sans base ni SMTP externes."""
import pytest
from sqlalchemy import select
from app.models import User, AuditLog, OrganizationMembership
from app.core.workspace_policy import effective_roles, accessible_company_ids, is_platform_admin
from app.services.workspace_admin import set_membership, replace_company_roles, managed_organizations, organization_members, WorkspaceDenied
from app.services.sessions import is_privileged
from test_workspace01_integration_review import db


def test_org_scope_and_revocation(db):
    set_membership(db,2,1,1,active=True,org_admin=True)
    set_membership(db,2,1,3,active=True)
    replace_company_roles(db,1,1,1,3,['COMPTABLE'])
    assert effective_roles(db,3,1)=={'COMPTABLE'}
    assert not effective_roles(db,3,2)
    assert [o.id for o in managed_organizations(db,1)]==[1]
    assert is_privileged(db.get(User,1))
    assert not is_platform_admin(db,1)
    replace_company_roles(db,1,1,1,3,[])
    assert accessible_company_ids(db,3)==set()
    replace_company_roles(db,1,1,1,3,['LECTEUR'])
    set_membership(db,2,1,3,active=False)
    assert accessible_company_ids(db,3)==set()
    assert db.execute(select(AuditLog).where(AuditLog.action=='WORKSPACE_ROLES_SET')).scalars().all()
    assert {a.organization_id for a in db.execute(select(AuditLog)).scalars()}=={1}


def test_forbidden_grants(db):
    set_membership(db,2,1,1,active=True,org_admin=True)
    set_membership(db,2,1,3,active=True)
    for action in [lambda: replace_company_roles(db,1,1,2,3,['LECTEUR']),
                   lambda: replace_company_roles(db,1,2,2,3,['LECTEUR']),
                   lambda: replace_company_roles(db,1,1,1,3,['ADMIN']),
                   lambda: replace_company_roles(db,1,1,1,1,['COMPTABLE']),
                   lambda: replace_company_roles(db,1,1,1,2,['COMPTABLE']),
                   lambda: set_membership(db,1,1,3,active=True,org_admin=True),
                   lambda: organization_members(db,1,2)]:
        with pytest.raises(WorkspaceDenied): action()
    assert not accessible_company_ids(db,3)
    assert effective_roles(db,1,1)=={'ADMIN'}
    assert effective_roles(db,2,2)=={'COMPTABLE'}


def test_delegated_admin_without_business_access(db):
    set_membership(db,2,1,3,active=True,org_admin=True)
    assert not accessible_company_ids(db,3)
    assert not is_platform_admin(db,3)
    assert is_privileged(db.get(User,3))
    assert [o.id for o in managed_organizations(db,3)]==[1]


def test_web_scope_csrf_and_reauthentication(db,monkeypatch):
    from app.core.config import settings
    from app.core.security import decode_token, hash_password
    from app.services.sessions import create_session
    from app.services import totp
    from app.models import UserTotp
    from app.main import app
    from app.db.session import get_db
    from app.web.deps import csrf_token_for_jti
    from fastapi.testclient import TestClient
    import secrets
    password=secrets.token_urlsafe(24)
    actor=db.get(User,1); actor.password_hash=hash_password(password)
    set_membership(db,2,1,1,active=True,org_admin=True)
    set_membership(db,2,1,3,active=True)
    factor=totp.generate_secret()
    db.add(UserTotp(user_id=1,secret_encrypted=totp.encrypt_secret(factor),enabled=True,last_counter=-1))
    db.commit()
    token=create_session(db,actor,mfa_passed=True)
    csrf=csrf_token_for_jti(decode_token(token)['jti'])
    app.dependency_overrides[get_db]=lambda:db
    try:
        with TestClient(app) as c:
            c.cookies.set('compta_session',token)
            r=c.get('/parametres/espaces'); assert r.status_code==200
            assert 'c@example.test' in r.text and 'b@example.test' not in r.text
            path='/parametres/espaces/1/membres/3/roles'
            data={'company_id':'1','codes':'LECTEUR','reauth_password':password,'reauth_code':totp.code_at(factor,totp.current_counter())}
            assert c.post(path,data=data,follow_redirects=False).status_code==403
            assert c.post(path,data={**data,'reauth_password':'invalid'},headers={'X-CSRF-Token':csrf},follow_redirects=False).status_code==403
            assert c.post(path,data=data,headers={'X-CSRF-Token':csrf},follow_redirects=False).status_code==303
            assert effective_roles(db,3,1)=={'LECTEUR'}
            assert c.post(path,data=data,headers={'X-CSRF-Token':csrf},follow_redirects=False).status_code==403
            assert c.get('/parametres/utilisateurs',follow_redirects=False).status_code==403
    finally:
        app.dependency_overrides.clear()


def test_admin_without_folder_lands_on_management(db):
    from app.core.security import hash_password
    from app.services.sessions import create_session
    from app.main import app
    from app.db.session import get_db
    from fastapi.testclient import TestClient
    import secrets
    target=db.get(User,3)
    target.password_hash=hash_password(secrets.token_urlsafe(24))
    set_membership(db,2,1,3,active=True,org_admin=True)
    db.commit()
    token=create_session(db,target,mfa_passed=True)
    app.dependency_overrides[get_db]=lambda:db
    try:
        with TestClient(app) as c:
            c.cookies.set('compta_session',token)
            r=c.get('/',follow_redirects=False)
            assert r.status_code==200 and 'Tableau de bord professionnel' in r.text and 'Gérer mes organisations' in r.text
            assert c.get('/parametres/espaces').status_code==200
            assert c.get('/factures?type=achat',follow_redirects=False).status_code==403
    finally:
        app.dependency_overrides.clear()
