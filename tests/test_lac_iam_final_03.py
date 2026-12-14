"""Real web routes: no dossier enrollment, protected logout, limited step-up and notifications."""
import secrets
import pytest
from sqlalchemy import select
from app.core.config import settings
from app.core.security import decode_token, hash_password
from app.db.seed import create_user
from app.models import UserTotp, UserSession, EmailOutbox, AccountRequest
from app.models.training import TrainingMember, TrainingSpace
from app.services import training as tr, totp, sessions
from app.web.deps import SESSION_COOKIE, COMPANY_COOKIE, MFA_PENDING_COOKIE, csrf_token_for_jti, safe_internal_destination

@pytest.fixture
def actors(db,ctx,monkeypatch):
    monkeypatch.setattr(settings,'environment','test')
    monkeypatch.setattr(settings,'mfa_required_all',True)
    monkeypatch.setattr(settings,'mail_simulation',True)
    admin=ctx['user']
    pwd=secrets.token_urlsafe(32); admin.password_hash=hash_password(pwd)
    factor=totp.generate_secret()
    db.add(UserTotp(user_id=admin.id,secret_encrypted=totp.encrypt_secret(factor),enabled=True,last_counter=-1))
    learner_pwd=secrets.token_urlsafe(32)
    learner=create_user(db,'iam03-learner@example.test',learner_pwd,roles=('LECTEUR',))
    db.commit()
    return admin,pwd,factor,learner,learner_pwd


def _session(client,db,user,passed=True):
    token=sessions.create_session(db,user,mfa_passed=passed)
    client.cookies.set(SESSION_COOKIE,token)
    jti=decode_token(token)['jti']
    return jti,{'X-CSRF-Token':csrf_token_for_jti(jti)}


def test_mfa_draft_no_company_and_archive(db,client,actors):
    admin,_,_,learner,pwd=actors
    group=tr.create_space(db,admin.id,'Brouillon IAM','group',options=tr.parameters(draft=True))
    tr.enroll(db,admin.id,group.id,learner.id,'learner');db.commit()
    client.cookies.set(COMPANY_COOKIE,str(group.company_id))
    r=client.post('/connexion',data={'email':learner.email,'password':pwd},follow_redirects=False)
    assert r.status_code==303
    assert client.get('/',follow_redirects=False).headers['location']=='/mfa/enroler'
    page=client.get('/mfa/enroler');assert page.status_code==200 and 'data:image/png;base64,' in page.text
    assert 'no-store' in page.headers['cache-control']
    secret=totp.decrypt_secret(db.get(UserTotp,learner.id).secret_encrypted)
    r=client.post('/mfa/enroler/confirmer',data={'code':totp.code_at(secret,totp.current_counter())},follow_redirects=False)
    assert r.status_code==303
    assert 'Aucun dossier comptable accessible' in client.get('/').text
    assert client.get('/mon-compte').status_code==200 and client.get('/sessions').status_code==200
    assert client.get(f'/formation/{group.id}',follow_redirects=False).status_code==403
    tr.activate(db,admin.id,group.id);db.commit()
    assert client.get(f'/formation/{group.id}').status_code==200
    tr.archive(db,admin.id,group.id);db.commit()
    assert client.get(f'/formation/{group.id}',follow_redirects=False).status_code==403
    assert client.get('/mon-compte').status_code==200 and client.get('/sessions').status_code==200
    assert 'Aucun dossier comptable accessible' in client.get('/').text
    assert db.get(TrainingMember,(group.id,learner.id)) is not None


def test_logout_403_revokes_session_and_company_cookie(db,client,actors):
    _,_,_,learner,_=actors
    factor=totp.generate_secret();db.add(UserTotp(user_id=learner.id,secret_encrypted=totp.encrypt_secret(factor),enabled=True,last_counter=-1));db.commit()
    jti,h=_session(client,db,learner)
    client.cookies.set(COMPANY_COOKIE,'999999')
    page=client.get('/formation/999999',follow_redirects=False)
    assert page.status_code==403 and 'action="/deconnexion"' in page.text and 'no-store' in page.headers['cache-control']
    assert client.post('/deconnexion',data={'csrf_token':'wrong'},follow_redirects=False).status_code==403
    assert db.get(UserSession,jti).revoked_at is None
    response=client.post('/deconnexion',headers=h,follow_redirects=False)
    assert response.status_code==303
    assert db.get(UserSession,jti).revoked_at is not None
    assert any('compta_company=' in x and 'Max-Age=0' in x for x in response.headers.get_list('set-cookie'))
    assert client.get('/connexion').status_code==200


def test_mfa_pending_cancel(db,client,actors):
    admin,pwd,_,_,_=actors
    r=client.post('/connexion',data={'email':admin.email,'password':pwd},follow_redirects=False)
    assert r.status_code==303 and client.cookies.get(MFA_PENDING_COOKIE)
    assert 'Annuler et changer de compte' in client.get(r.headers['location']).text
    r=client.post('/deconnexion',follow_redirects=False)
    assert r.status_code==303 and client.cookies.get(MFA_PENDING_COOKIE) is None
    assert client.get('/connexion').status_code==200


@pytest.mark.parametrize('target',['//evil.example','/\\evil.example','/%2fexternal','/%5cexternal','/a%0d%0aX','https://example.test'])
def test_redirect_external_denied(target):
    assert safe_internal_destination(target)=='/'


def test_ordinary_admin_no_step_up_revocation_notification(db,client,actors,monkeypatch):
    admin,_,_,learner,_=actors
    _,h=_session(client,db,admin)
    p=client.post('/formation/espaces',data={'name':'Groupe IAM','kind':'group','draft':'true'},headers=h,follow_redirects=False)
    assert p.status_code==303 and 'Espace p' in client.get(p.headers['location']).text
    group=db.scalar(select(TrainingSpace).where(TrainingSpace.name=='Groupe IAM'))
    assert client.post(f'/formation/{group.id}/membres',data={'target_id':learner.id,'kind':'learner'},headers=h,follow_redirects=False).status_code==303
    assert client.post(f'/formation/{group.id}/activer',headers=h,follow_redirects=False).status_code==303
    invite={'email':'new-iam03@example.test','first_name':'Test','last_name':'Recette','kind':'learner','space_id':group.id}
    assert client.post('/formation/invitations',data=invite,headers=h,follow_redirects=False).status_code==303
    assert client.post('/formation/invitations',data={**invite,'email':'trainer-iam03@example.test','kind':'trainer'},headers=h,follow_redirects=False).status_code==403
    assert client.post(f'/formation/{group.id}/archiver',headers=h,follow_redirects=False).status_code==403
    assert client.post(f'/formation/{group.id}/membres/{learner.id}/revoquer',headers=h,follow_redirects=False).status_code==303
    assert db.get(TrainingMember,(group.id,learner.id)).revoked
    notice=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'tr-revoke-{group.id}-{learner.id}'))
    assert notice and notice.to_email==learner.email and notice.status=='sent'
    assert client.post(f'/formation/{group.id}/membres/{learner.id}/revoquer',headers=h,follow_redirects=False).status_code==403
    assert len(list(db.scalars(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'tr-revoke-{group.id}-{learner.id}'))))==1
    req=db.scalar(select(AccountRequest).where(AccountRequest.email==invite['email']))
    assert client.post(f'/formation/invitations/{req.id}/revoquer',headers=h,follow_redirects=False).status_code==303
    assert db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'tr-inv-revoke-{req.id}')) is not None


def test_revocation_survives_queue_failure(db,client,actors,monkeypatch):
    admin,_,_,learner,_=actors
    group=tr.create_space(db,admin.id,'Groupe erreur mail','group')
    tr.enroll(db,admin.id,group.id,learner.id,'learner');db.commit()
    _,h=_session(client,db,admin)
    def fail(*args,**kwargs): raise RuntimeError('mail unavailable')
    monkeypatch.setattr('app.services.mailer.queue_email',fail)
    r=client.post(f'/formation/{group.id}/membres/{learner.id}/revoquer',headers=h,follow_redirects=False)
    assert r.status_code==303 and 'level=warning' in r.headers['location']
    assert db.get(TrainingMember,(group.id,learner.id)).revoked
    assert 'pas pu' in client.get(r.headers['location']).text


def test_unprivileged_or_incomplete_session_cannot_mutate(db,client,actors):
    admin,_,_,learner,_=actors
    group=tr.create_space(db,admin.id,'Protégé','group',options=tr.parameters(draft=True));db.commit()
    _,h=_session(client,db,admin,False)
    assert client.post(f'/formation/{group.id}/activer',headers=h,follow_redirects=False).status_code in (303,403)
    assert db.get(TrainingSpace,group.id).draft
    data={'name':'Interdit','kind':'group'}
    assert db.scalar(select(TrainingSpace).where(TrainingSpace.name=='Interdit')) is None
    factor=totp.generate_secret();db.add(UserTotp(user_id=learner.id,secret_encrypted=totp.encrypt_secret(factor),enabled=True,last_counter=-1));db.commit()
    _,h=_session(client,db,learner)
    assert client.post('/formation/espaces',data=data,headers=h,follow_redirects=False).status_code==403
    assert db.scalar(select(TrainingSpace).where(TrainingSpace.name=='Interdit')) is None


def test_archive_preserves_case_and_remise(db,client,actors):
    from datetime import date
    from app.models import Company, FiscalYear, Journal, Entry
    from app.models.training import TrainingTask, TrainingSubmission
    from app.services.accounting import create_entry
    from app.core.workspace_policy import accessible_company_ids
    admin,pwd,factor,learner,_=actors
    trainer=create_user(db,'iam03-trainer@example.test',secrets.token_urlsafe(32),roles=('LECTEUR',))
    group=tr.create_space(db,admin.id,'Archivage IAM','group')
    tr.enroll(db,admin.id,group.id,learner.id,'learner')
    tr.enroll(db,admin.id,group.id,trainer.id,'trainer')
    child=tr.distribute_case(db,trainer.id,group.id,learner.id,'Cas IAM')
    task=tr.add_task(db,trainer.id,group.id,'Cas','Consigne')
    tr.submit(db,learner.id,group.id,task.id,'Remise conservée')
    tr.review(db,trainer.id,group.id,task.id,learner.id,20,'Correction conservée')
    fiscal=db.scalar(select(FiscalYear).where(FiscalYear.company_id==child.company_id,FiscalYear.year==2026))
    journal=db.scalar(select(Journal).where(Journal.company_id==child.company_id,Journal.code=='BQ'))
    entry=create_entry(db,company_id=child.company_id,fiscal_year=fiscal,journal=journal,entry_date=date(2026,1,1),label='Apport fictif',lines=[dict(account_number='5141',debit=50000),dict(account_number='1111',credit=50000)],created_by=learner.id,validate=True)
    db.commit();eid=entry.id
    _,h=_session(client,db,admin)
    assert client.post('/formation/confirmation',data={'reauth_password':pwd,'reauth_code':totp.code_at(factor,totp.current_counter())},headers=h,follow_redirects=False).status_code==303
    r=client.post(f'/formation/{group.id}/archiver',headers=h,follow_redirects=False)
    assert r.status_code==303 and 'archiv' in client.get(r.headers['location']).text
    assert db.get(TrainingSpace,group.id).archived_at is not None
    assert db.get(TrainingSpace,child.id) is not None and db.get(Company,child.company_id) is not None
    assert db.get(Entry,eid) is not None and db.get(TrainingTask,task.id) is not None
    sub=db.scalar(select(TrainingSubmission).where(TrainingSubmission.task_id==task.id,TrainingSubmission.user_id==learner.id))
    assert sub.answer=='Remise conservée' and sub.score==20 and sub.feedback=='Correction conservée'
    assert not accessible_company_ids(db,learner.id) and not accessible_company_ids(db,trainer.id)
    assert db.get(EmailOutbox,db.scalar(select(EmailOutbox.id).where(EmailOutbox.dedupe_key==f'tr-archive-{group.id}-{learner.id}'))).status=='sent'


def test_revocation_survives_smtp_failure(db,client,actors,monkeypatch):
    admin,_,_,learner,_=actors
    group=tr.create_space(db,admin.id,'SMTP en panne','group')
    tr.enroll(db,admin.id,group.id,learner.id,'learner');db.commit()
    _,h=_session(client,db,admin)
    def fail(*args,**kwargs): raise RuntimeError('transport unavailable')
    monkeypatch.setattr('app.services.mailer.flush_outbox',fail)
    r=client.post(f'/formation/{group.id}/membres/{learner.id}/revoquer',headers=h,follow_redirects=False)
    assert r.status_code==303 and 'level=warning' in r.headers['location']
    assert db.get(TrainingMember,(group.id,learner.id)).revoked
    notice=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'tr-revoke-{group.id}-{learner.id}'))
    assert notice and notice.status=='pending'


def test_pending_mfa_refuses_disabled_identity(db,client,actors):
    admin,pwd,_,_,_=actors
    r=client.post('/connexion',data={'email':admin.email,'password':pwd},follow_redirects=False)
    assert r.status_code==303 and client.cookies.get(MFA_PENDING_COOKIE)
    admin.is_active=False;db.commit()
    r=client.get('/mfa/verifier',follow_redirects=False)
    assert r.status_code==303 and r.headers['location'].startswith('/connexion')
