"""Nouvelle politique : anciennes méthodes retirées, assistance et MFA préservés."""
from app.core.config import settings
from app.models import RecoveryCode, UserTotp
from app.services import totp
from test_lac_iam_rbac_manual_01 import sample, login, web_post, csrf


def test_legacy_codes_web_api_denied(db,sample,monkeypatch):
    client,a,b,users,password=sample
    reader=users['LECTEUR']
    monkeypatch.setattr(settings,'mfa_required_all',True)
    login(client,reader,password)
    assert client.get('/mfa/enroler').status_code==200
    secret=totp.decrypt_secret(db.get(UserTotp,reader.id).secret_encrypted)
    counter=totp.current_counter()
    assert web_post(client,'/mfa/enroler/confirmer',{'code':totp.code_at(secret,counter)}).status_code==303
    old=totp.generate_recovery_codes(1)[0]
    db.add(RecoveryCode(user_id=reader.id,code_hash=totp.hash_recovery_code(old)))
    db.commit()
    assert web_post(client,'/mfa/codes/renouveler',{'password':password,'code':'000000'}).status_code==404
    assert web_post(client,'/deconnexion').status_code==303
    login(client,reader,password)
    assert client.get('/mfa/recuperation',follow_redirects=False).status_code==404
    assert web_post(client,'/mfa/recuperation',{'code':old,'next':'/'}).status_code==404
    assert client.cookies.get('compta_session') is None
    response=client.post('/api/auth/token',data={'username':reader.email,'password':password})
    assert response.status_code==200 and response.json()['mfa_required']
    response=client.post('/api/auth/mfa/recover',json={'mfa_token':response.json()['mfa_token'],'recovery_code':old})
    assert response.status_code==404
    assert db.query(RecoveryCode).filter_by(user_id=reader.id,used_at=None).count()==1
    monkeypatch.setattr(totp,'current_counter',lambda now=None:counter+1)
    assert web_post(client,'/mfa/verifier',{'code':totp.code_at(secret,counter+1),'next':'/'}).status_code==303
    assert client.get('/mon-compte').status_code==200
    assert client.get('/parametres/utilisateurs',follow_redirects=False).status_code==403


def test_public_assistance(sample,monkeypatch):
    client,a,b,users,password=sample
    monkeypatch.setattr(settings,'support_email','support@example.test')
    page=client.get('/assistance')
    assert page.status_code==200 and 'mailto:support@example.test' in page.text
    assert 'no-store' in page.headers['cache-control']
    assert all(u.email not in page.text for u in users.values())
    assert 'href="/assistance"' in client.get('/connexion').text
    monkeypatch.setattr(settings,'support_email',None)
    page=client.get('/assistance')
    assert 'mailto:' not in page.text and settings.admin_notification_email not in page.text
    assert client.get('/mon-compte',follow_redirects=False).status_code==303


def test_recovery_admin_requires_new_enrollment(db,sample,monkeypatch):
    import re
    from datetime import datetime, timezone
    from app.models import EmailOutbox
    from app.services.sessions import create_session, list_active_sessions
    from app.services.mfa_recovery import pending_authorization, enrollment_secret
    client,a,b,users,password=sample
    admin,reader=users['ADMIN'],users['LECTEUR']
    from app.models.workspace import PlatformAdminAssignment
    db.add(PlatformAdminAssignment(user_id=admin.id))
    db.commit()
    monkeypatch.setattr(settings,'mfa_required_all',True)
    secrets={u.id:totp.generate_secret() for u in (admin,reader)}
    for u in (admin,reader):
        db.add(UserTotp(user_id=u.id,secret_encrypted=totp.encrypt_secret(secrets[u.id]),enabled=True,confirmed_at=datetime.now(timezone.utc).replace(tzinfo=None),last_counter=-1))
    db.commit()
    create_session(db,reader,mfa_passed=True)
    db.add(RecoveryCode(user_id=reader.id,code_hash=totp.hash_recovery_code('old-test-code')))
    db.commit()
    counter=totp.current_counter()
    monkeypatch.setattr(totp,'current_counter',lambda now=None:counter)
    login(client,admin,password)
    assert web_post(client,'/mfa/verifier',{'code':totp.code_at(secrets[admin.id],counter),'next':'/'}).status_code==303
    monkeypatch.setattr(totp,'current_counter',lambda now=None:counter+1)
    r=web_post(client,f'/parametres/utilisateurs/{reader.id}/reinitialiser-mfa',{'reauth_password':password,'reauth_code':totp.code_at(secrets[admin.id],counter+1),'motif':'Identite verifiee, telephone perdu'})
    assert r.status_code==200
    authorization=re.search(r'<p class="code"[^>]*>([^<]+)</p>',r.text).group(1).strip()
    assert pending_authorization(db,reader.id) is not None
    assert not list_active_sessions(db,reader.id)
    assert db.query(RecoveryCode).filter_by(user_id=reader.id).count()==0
    notification=db.query(EmailOutbox).filter_by(to_email=reader.email,kind='sensible').one()
    assert authorization not in notification.body_text and authorization not in (notification.body_html or '')
    client.cookies.clear()
    login(client,reader,password)
    assert client.get('/',follow_redirects=False).headers['location']=='/mfa/enroler'
    assert 'data:image/png;base64,' not in client.get('/mfa/enroler').text
    assert client.get('/mfa/qr.png').status_code==409
    assert web_post(client,'/mfa/enroler/autoriser',{'code':'incorrect'}).status_code==303
    assert pending_authorization(db,reader.id) is not None
    assert web_post(client,'/mfa/enroler/autoriser',{'code':authorization}).status_code==303
    assert pending_authorization(db,reader.id) is None
    secret=enrollment_secret(db,reader.id)
    assert secret and secret!=secrets[reader.id]
    assert 'data:image/png;base64,' in client.get('/mfa/enroler').text
    assert web_post(client,'/mfa/enroler/autoriser',{'code':authorization}).status_code==303
    assert enrollment_secret(db,reader.id)==secret
    assert web_post(client,'/mfa/enroler/confirmer',{'code':totp.code_at(secret,counter+1)}).status_code==303
    assert client.get('/mon-compte').status_code==200
    assert client.get('/parametres/utilisateurs',follow_redirects=False).status_code==403


def test_legacy_cleanup_preserves_totp_and_session(db,sample):
    from datetime import datetime, timezone
    from app.models import AuditLog
    from app.services.mfa_recovery import retire_legacy_recovery_codes
    from app.services.sessions import create_session, list_active_sessions
    client,a,b,users,password=sample
    reader=users['LECTEUR']
    secret=totp.generate_secret()
    encrypted=totp.encrypt_secret(secret)
    db.add(UserTotp(user_id=reader.id,secret_encrypted=encrypted,enabled=True,last_counter=-1))
    db.add(RecoveryCode(user_id=reader.id,code_hash=totp.hash_recovery_code('fixture-old-code')))
    db.add(RecoveryCode(user_id=reader.id,code_hash=totp.hash_recovery_code('fixture-used-code'),used_at=datetime.now(timezone.utc).replace(tzinfo=None)))
    db.commit()
    create_session(db,reader,mfa_passed=True)
    assert retire_legacy_recovery_codes(db)==2
    db.commit()
    assert db.query(RecoveryCode).count()==0
    assert db.get(UserTotp,reader.id).secret_encrypted==encrypted
    assert len(list_active_sessions(db,reader.id))==1
    assert db.query(AuditLog).filter_by(action='MFA_LEGACY_CODES_RETIRED').count()==1
    assert retire_legacy_recovery_codes(db)==0
    db.rollback()
