"""WS03 — real service and HTTP routes; no external SMTP or production data."""
import re
import secrets
from datetime import date, timedelta
import pytest
from sqlalchemy import select
from app.core.config import settings
from app.core.security import hash_password, decode_token
from app.core.workspace_policy import accessible_company_ids, effective_roles, grant_company_roles, is_platform_admin
from app.db.seed import create_user
from app.models import AccountRequest, Company, Entry, FiscalYear, Journal, User, UserTotp, EmailOutbox, AuditLog
from app.models.workspace import Organization, OrganizationMembership, ProfessionalInvitation
from app.services import account_requests as iam, professional as pro, workspace_admin as ws, training as tr, sessions, totp
from app.web.deps import SESSION_COOKIE, COMPANY_COOKIE, csrf_token_for_jti


@pytest.fixture
def admin(db,ctx,monkeypatch):
    monkeypatch.setattr(settings,'environment','test')
    monkeypatch.setattr(settings,'mail_simulation',True)
    monkeypatch.setattr(settings,'live_signup_enabled',False)
    monkeypatch.setattr(settings,'public_formation_enabled',False)
    monkeypatch.setattr(settings,'mfa_required_all',False)
    monkeypatch.setattr(settings,'mfa_required_privileged',False)
    user=ctx['user'];pwd=secrets.token_urlsafe(24);user.password_hash=hash_password(pwd)
    secret=totp.generate_secret()
    db.add(UserTotp(user_id=user.id,secret_encrypted=totp.encrypt_secret(secret),enabled=True,last_counter=-1));db.commit()
    return user,pwd,secret


def _token(db,req):
    mail=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'invit-demande-{req.id}'))
    assert mail and req.invitation_token_hash
    token=re.search(r'/invitation\?token=([A-Za-z0-9_-]+)',mail.body_text)[1]
    assert iam.token_hash(token)==req.invitation_token_hash
    return token


def _session(db,client,user,passed=True):
    client.cookies.clear()
    token=sessions.create_session(db,user,mfa_passed=passed)
    client.cookies.set(SESSION_COOKIE,token)
    return {'X-CSRF-Token':csrf_token_for_jti(decode_token(token)['jti'])}


def _org(db,admin,name='Cabinet fictif'):
    return pro.create_organization(db,admin.id,name,'cabinet')


def _dossier(db,admin,org,name='Client fictif'):
    return pro.create_dossier(db,admin.id,org.id,name,[2025,2026],'mensuel',ice='001234567000012',fiscal_id='1234567')


def _member(db,admin,org,email='member-ws03@example.test',manager=False):
    user=create_user(db,email,secrets.token_urlsafe(24),roles=('LECTEUR',))
    ws.set_membership(db,admin.id,org.id,user.id,active=True,org_admin=manager)
    return user


def _mfa(db,user):
    factor=totp.generate_secret()
    db.add(UserTotp(user_id=user.id,secret_encrypted=totp.encrypt_secret(factor),enabled=True,last_counter=-1));db.flush()
    return factor


def test_create_org_dossier_empty_and_historical_unchanged(db,ctx,admin):
    actor,_,_=admin
    before=ctx['company'].as_dict()
    org=_org(db,actor);c=_dossier(db,actor,org)
    assert org.kind=='cabinet' and c.organization_id==org.id
    assert {x.year for x in db.scalars(select(FiscalYear).where(FiscalYear.company_id==c.id))}=={2025,2026}
    assert db.scalar(select(Journal.id).where(Journal.company_id==c.id).limit(1)) is not None
    assert db.scalar(select(Entry.id).where(Entry.company_id==c.id).limit(1)) is None
    assert ctx['company'].as_dict()==before
    assert db.get(Organization,ctx['company'].organization_id).kind=='legacy'
    assert len(list(db.scalars(select(AuditLog).where(AuditLog.organization_id==org.id))))==2
    for kwargs in [{'ice':'abc'},{'fiscal_id':'ABC'},{'years':[1999]},{'vat_regime':'bad'}]:
        values=dict(name='Autre',years=[2026],vat_regime='mensuel');values.update(kwargs)
        with pytest.raises(ws.WorkspaceDenied): pro.create_dossier(db,actor.id,org.id,**values)
    with pytest.raises(ws.WorkspaceDenied): _dossier(db,actor,org)


def test_delegation_scope_and_no_implicit_access(db,admin):
    actor,_,_=admin; a=_org(db,actor,'A');b=_org(db,actor,'B')
    manager=_member(db,actor,a,manager=True);other=_dossier(db,actor,b)
    c=_dossier(db,manager,a)
    assert not accessible_company_ids(db,manager.id)
    assert not is_platform_admin(db,manager.id)
    assert [o.id for o in ws.managed_organizations(db,manager.id)]==[a.id]
    with pytest.raises(ws.WorkspaceDenied): _dossier(db,manager,b,'Forbidden')
    with pytest.raises(ws.WorkspaceDenied): pro.archive_dossier(db,manager.id,a.id,other.id)
    member=_member(db,actor,a,'collab-ws03@example.test')
    ws.replace_company_roles(db,manager.id,a.id,c.id,member.id,['COMPTABLE'])
    assert effective_roles(db,member.id,c.id)=={'COMPTABLE'}
    assert not effective_roles(db,member.id,other.id)
    for role in ('ADMIN','EXPERT_COMPTABLE'):
        with pytest.raises(ws.WorkspaceDenied): ws.replace_company_roles(db,manager.id,a.id,c.id,member.id,[role])
    with pytest.raises(ws.WorkspaceDenied): ws.replace_company_roles(db,manager.id,a.id,c.id,manager.id,['COMPTABLE'])
    with pytest.raises(ws.WorkspaceDenied): ws.set_membership(db,manager.id,a.id,member.id,active=True,org_admin=True)


def test_private_activation_mfa_and_no_public_bypass(db,admin,client):
    actor,_,_=admin;org=_org(db,actor);c=_dossier(db,actor,org)
    req=pro.issue_invitation(db,actor.id,org.id,'new-ws03@example.test','Nouveau','Test',c.id,'COMPTABLE');token=_token(db,req);db.commit()
    assert req.kind=='professional' and not settings.live_signup_enabled
    password=secrets.token_urlsafe(24)
    r=client.post('/invitation',data={'token':token,'password':password,'password_confirm':password},follow_redirects=False)
    assert r.status_code==303 and r.headers['location'].startswith('/connexion')
    user=db.get(User,req.created_user_id)
    assert user and not user.roles and not user.companies and not user.is_superadmin and user.email_verified_at
    assert effective_roles(db,user.id,c.id)=={'COMPTABLE'}
    assert not is_platform_admin(db,user.id) and sessions.mfa_required_for(user)
    assert db.scalar(select(EmailOutbox.id).where(EmailOutbox.dedupe_key==f'activation-user-{user.id}')) is not None
    with pytest.raises(iam.AccountFlowError): iam.accepter_invitation(db,token,password_hash=hash_password(password))
    with pytest.raises(iam.AccountFlowError): iam._verifier_dossiers(db,[c.id])
    with pytest.raises(ValueError): grant_company_roles(db,user.id,c.id,['ADMIN'])
    r=client.post('/connexion',data={'email':user.email,'password':password},follow_redirects=False)
    assert r.status_code==303
    assert client.get('/',follow_redirects=False).headers['location']=='/mfa/enroler'
    page=client.get('/mfa/enroler');assert page.status_code==200 and 'data:image/png;base64,' in page.text
    secret=totp.decrypt_secret(db.get(UserTotp,user.id).secret_encrypted)
    assert client.post('/mfa/enroler/confirmer',data={'code':totp.code_at(secret,totp.current_counter())},follow_redirects=False).status_code==303
    assert client.get('/').status_code==200
    assert client.post('/mfa/desactiver',data={'password':password},follow_redirects=False).status_code==403
    assert db.get(UserTotp,user.id).enabled


def test_responsible_invite_no_company_and_private_scope_revalidation(db,admin):
    actor,_,_=admin;org=_org(db,actor);c=_dossier(db,actor,org)
    req=pro.issue_invitation(db,actor.id,org.id,'manager-ws03@example.test','Responsable','Test',org_admin=True)
    _,manager=iam.accepter_invitation(db,_token(db,req),password_hash=hash_password(secrets.token_urlsafe(24)))
    assert not accessible_company_ids(db,manager.id) and ws.may_administer_organization(db,manager.id,org.id)
    assert sessions.mfa_required_for(manager)
    for kw in [dict(org_admin=True),dict(company_id=c.id,role_code='EXPERT_COMPTABLE')]:
        with pytest.raises(ws.WorkspaceDenied): pro.issue_invitation(db,manager.id,org.id,'forbidden@example.test','X','Y',**kw)
    req2=pro.issue_invitation(db,manager.id,org.id,'pending-ws03@example.test','X','Y',c.id,'LECTEUR')
    token=_token(db,req2)
    ws.set_membership(db,actor.id,org.id,manager.id,active=False)
    with pytest.raises(iam.AccountFlowError): iam.accepter_invitation(db,token,password_hash=hash_password(secrets.token_urlsafe(24)))
    assert req2.created_user_id is None


def test_invitation_revocation_expiry_and_archival(db,admin):
    actor,_,_=admin;org=_org(db,actor);c=_dossier(db,actor,org)
    req=pro.issue_invitation(db,actor.id,org.id,'revoke-ws03@example.test','X','Y',c.id,'LECTEUR');token=_token(db,req)
    pro.revoke_invitation(db,actor.id,org.id,req.id)
    with pytest.raises(iam.AccountFlowError): iam.accepter_invitation(db,token,password_hash='not-used')
    req2=pro.issue_invitation(db,actor.id,org.id,'expired-ws03@example.test','X','Y',c.id,'LECTEUR');token2=_token(db,req2)
    req2.invitation_expires_at=iam._now()-timedelta(seconds=1);db.flush()
    with pytest.raises(iam.AccountFlowError): iam.accepter_invitation(db,token2,password_hash='not-used')
    req3=pro.issue_invitation(db,actor.id,org.id,'archived-ws03@example.test','X','Y',c.id,'LECTEUR');token3=_token(db,req3)
    pro.archive_dossier(db,actor.id,org.id,c.id)
    with pytest.raises(iam.AccountFlowError): iam.accepter_invitation(db,token3,password_hash='not-used')
    assert req3.created_user_id is None


def test_suspension_no_resurrection_other_org_preserved(db,admin):
    actor,_,_=admin;org=_org(db,actor);other=_org(db,actor,'Other cabinet')
    c=_dossier(db,actor,org);d=_dossier(db,actor,other)
    member=_member(db,actor,org)
    ws.set_membership(db,actor.id,other.id,member.id,active=True)
    for o,dossier in [(org,c),(other,d)]: ws.replace_company_roles(db,actor.id,o.id,dossier.id,member.id,['LECTEUR'])
    ws.set_membership(db,actor.id,org.id,member.id,active=False)
    assert accessible_company_ids(db,member.id)=={d.id}
    ws.set_membership(db,actor.id,org.id,member.id,active=True)
    assert accessible_company_ids(db,member.id)=={d.id} and sessions.mfa_required_for(member)
    assert member.is_active


def test_archive_preserves_validated_entry_and_other_org(db,admin):
    from app.services.accounting import create_entry
    actor,_,_=admin;org=_org(db,actor);c=_dossier(db,actor,org)
    member=_member(db,actor,org);ws.replace_company_roles(db,actor.id,org.id,c.id,member.id,['COMPTABLE'])
    fy=db.scalar(select(FiscalYear).where(FiscalYear.company_id==c.id,FiscalYear.year==2026));j=db.scalar(select(Journal).where(Journal.company_id==c.id,Journal.code=='BQ'))
    entry=create_entry(db,company_id=c.id,fiscal_year=fy,journal=j,entry_date=date(2026,1,1),label='Apport fictif',lines=[dict(account_number='5141',debit=50000),dict(account_number='1111',credit=50000)],created_by=member.id,validate=True)
    db.flush();eid=entry.id;before=entry.as_dict()
    pro.archive_organization(db,actor.id,org.id)
    assert not accessible_company_ids(db,member.id) and db.get(Entry,eid).as_dict()==before
    assert db.get(Company,c.id) and db.get(OrganizationMembership,(org.id,member.id))
    assert member.is_active


def test_web_ordinary_confirmation_and_notification(db,admin,client):
    actor,pwd,secret=admin;h=_session(db,client,actor)
    page=client.get('/parametres/espaces');assert page.status_code==200 and 'Créer une organisation professionnelle' in page.text
    r=client.post('/parametres/espaces/professionnels',data={'name':'HTTP Cabinet','kind':'cabinet'},headers=h,follow_redirects=False)
    assert r.status_code==303 and 'Organisation professionnelle créée' in client.get(r.headers['location']).text
    org=db.scalar(select(Organization).where(Organization.name=='HTTP Cabinet'))
    base=f'/parametres/espaces/{org.id}'
    r=client.post(base+'/dossiers',data={'name':'HTTP Client','years':'2026','vat_regime':'mensuel'},headers=h,follow_redirects=False);assert r.status_code==303
    c=db.scalar(select(Company).where(Company.organization_id==org.id));member=_member(db,actor,org);db.commit()
    path=base+f'/membres/{member.id}/roles'
    r=client.post(path,data={'company_id':c.id,'codes':'COMPTABLE'},headers=h,follow_redirects=False);assert r.status_code==303 and effective_roles(db,member.id,c.id)=={'COMPTABLE'}
    assert 'Habilitations enregistrées' in client.get(r.headers['location']).text
    assert client.post(path,data={'company_id':c.id,'codes':'EXPERT_COMPTABLE'},headers=h,follow_redirects=False).status_code==403
    r=client.post(path,data={'company_id':c.id},headers=h,follow_redirects=False);assert r.status_code==303 and not effective_roles(db,member.id,c.id)
    assert 'Habilitations du dossier révoquées' in client.get(r.headers['location']).text
    assert any(m.status=='sent' and m.to_email==member.email for m in db.scalars(select(EmailOutbox).where(EmailOutbox.kind=='professional_security')))
    assert client.post(base+'/archiver',data={'reauth_password':'','reauth_code':''},headers=h,follow_redirects=False).status_code==403
    r=client.post(base+'/archiver',data={'reauth_password':pwd,'reauth_code':totp.code_at(secret,totp.current_counter())},headers=h,follow_redirects=False)
    assert r.status_code==303 and not db.get(Organization,org.id).is_active
    assert 'Organisations archivées' in client.get(r.headers['location']).text


def test_web_cross_scope_mfa_and_csrf(db,admin,client):
    actor,_,_=admin;org=_org(db,actor);other=_org(db,actor,'Other');c=_dossier(db,actor,org);d=_dossier(db,actor,other)
    manager=_member(db,actor,org,manager=True);_mfa(db,manager);member=_member(db,actor,org,'member2@example.test');db.commit()
    h=_session(db,client,manager,False)
    assert client.get('/parametres/espaces',follow_redirects=False).status_code in (303,403)
    h=_session(db,client,manager)
    assert 'Other' not in client.get('/parametres/espaces').text
    path=f'/parametres/espaces/{org.id}/membres/{member.id}/roles'
    r=client.post(path,data={'company_id':c.id,'codes':'LECTEUR'},headers={'X-CSRF-Token':'invalid'},follow_redirects=False);assert r.status_code==403
    assert not effective_roles(db,member.id,c.id)
    r=client.post(path,data={'company_id':d.id,'codes':'LECTEUR'},headers=h,follow_redirects=False);assert r.status_code in (303,403) and not effective_roles(db,member.id,d.id)
    assert client.post(f'/parametres/espaces/{other.id}/dossiers',data={'name':'Denied','years':'2026','vat_regime':'mensuel'},headers=h,follow_redirects=False).status_code==403
    assert client.get('/admin/demandes',follow_redirects=False).status_code==403


def test_revocation_survives_mail_queue_failure(db,admin,client,monkeypatch):
    actor,_,_=admin;org=_org(db,actor);c=_dossier(db,actor,org);member=_member(db,actor,org)
    ws.replace_company_roles(db,actor.id,org.id,c.id,member.id,['LECTEUR']);db.commit();h=_session(db,client,actor)
    def fail(*args,**kwargs): raise RuntimeError('mail unavailable')
    monkeypatch.setattr('app.services.mailer.queue_email',fail)
    r=client.post(f'/parametres/espaces/{org.id}/membres/{member.id}/roles',data={'company_id':c.id},headers=h,follow_redirects=False)
    assert r.status_code==303 and 'level=warning' in r.headers['location']
    assert not effective_roles(db,member.id,c.id)
    assert 'pas pu être mises en file' in client.get(r.headers['location']).text


def test_live_and_training_excluded(db,admin,monkeypatch):
    actor,_,_=admin;org=_org(db,actor);training=tr.create_space(db,actor.id,'Formation préservée','group')
    with pytest.raises(ws.WorkspaceDenied): pro.create_dossier(db,actor.id,training.organization_id,'Non',[2026],'mensuel')
    assert training.organization_id not in [o.id for o in ws.managed_organizations(db,actor.id)]
    monkeypatch.setattr(settings,'environment','production')
    monkeypatch.setenv('LACOMPTA_ENV','live')
    monkeypatch.setenv('DEMO_INSTANCE_ID','live')
    assert not pro.enabled()
    with pytest.raises(ws.WorkspaceDenied): pro.create_organization(db,actor.id,'Forbidden','cabinet')
    with pytest.raises(ws.WorkspaceDenied): pro.create_dossier(db,actor.id,org.id,'Forbidden',[2026],'mensuel')
