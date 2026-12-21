"""Formation : séparation des droits, données fictives et cycle pédagogique."""
from datetime import timedelta
import pytest
from sqlalchemy import select, func
from app.core.workspace_policy import accessible_company_ids, effective_roles, grant_company_roles, is_platform_admin
from app.db.seed import create_user
from app.models import Company, FiscalYear, Journal, User, AuditLog, Entry
from app.models.training import TrainingSpace, TrainingMember, TrainingTask, TrainingSubmission
from app.services import training as tr
from app.services.workspace_admin import managed_organizations, set_membership, WorkspaceDenied
from app.services.account_requests import _verifier_dossiers, AccountFlowError
from app.core.config import settings

@pytest.fixture
def setup(db, ctx, monkeypatch):
    monkeypatch.setattr(settings,'environment','test')
    monkeypatch.setattr(settings,'formation_days',30)
    admin=ctx['user']
    people=[create_user(db,f'person{i}@example.test',f'not-a-real-password-{i}',roles=('LECTEUR',)) for i in range(4)]
    db.commit()
    return admin, *people


def test_individual_provisioning(db,ctx,setup):
    admin,a,b,trainer,_=setup
    s=tr.create_space(db,admin.id,'Individuel A','individual',a.id)
    assert s.company_id != ctx['company'].id
    assert s.ends_at-s.starts_at == timedelta(days=30)
    assert db.get(Company,s.company_id).ice is None
    assert db.get(Company,s.company_id).name.startswith('FORMATION FICTIVE')
    assert set(db.scalars(select(FiscalYear.year).where(FiscalYear.company_id==s.company_id)))=={2025,2026}
    assert db.scalar(select(func.count(Journal.id)).where(Journal.company_id==s.company_id))>0
    assert db.scalar(select(func.count(Entry.id)).where(Entry.company_id==s.company_id))==0
    assert accessible_company_ids(db,a.id)=={s.company_id}
    assert effective_roles(db,a.id,s.company_id)=={'COMPTABLE'}
    assert not effective_roles(db,b.id,s.company_id)
    assert not effective_roles(db,admin.id,s.company_id)
    with pytest.raises(tr.TrainingDenied):tr.enroll(db,admin.id,s.id,b.id,'learner')
    tr.enroll(db,admin.id,s.id,trainer.id,'trainer')
    assert effective_roles(db,trainer.id,s.company_id)=={'LECTEUR'}
    assert not is_platform_admin(db,trainer.id)
    assert not effective_roles(db,trainer.id,ctx['company'].id)
    assert {o.id for o in managed_organizations(db,admin.id)}=={ctx['company'].organization_id}


def test_group_and_submissions(db,setup):
    admin,a,b,trainer,outsider=setup
    s=tr.create_space(db,admin.id,'Groupe A','group')
    for p,kind in [(a,'learner'),(b,'learner'),(trainer,'trainer')]:tr.enroll(db,admin.id,s.id,p.id,kind)
    task=tr.add_task(db,trainer.id,s.id,'Saisie','Préparer une écriture fictive')
    tr.submit(db,a.id,s.id,task.id,'Réponse A')
    tr.submit(db,b.id,s.id,task.id,'Réponse B')
    assert [x.answer for x in tr.task_view(db,a.id,s.id)[3]]==['Réponse A']
    assert len(tr.task_view(db,trainer.id,s.id)[3])==2
    with pytest.raises(tr.TrainingDenied):tr.task_view(db,outsider.id,s.id)
    with pytest.raises(tr.TrainingDenied):tr.add_task(db,a.id,s.id,'Abus','Non')
    with pytest.raises(tr.TrainingDenied):tr.review(db,b.id,s.id,task.id,a.id,20,'Non')
    with pytest.raises(tr.TrainingDenied):tr.review(db,trainer.id,s.id,task.id,a.id,21,'Non')
    tr.review(db,trainer.id,s.id,task.id,a.id,16,'Bon travail')
    assert tr.task_view(db,a.id,s.id)[3][0].score==16
    assert tr.task_view(db,b.id,s.id)[3][0].score is None
    with pytest.raises(tr.TrainingDenied):tr.review(db,trainer.id,s.id,task.id,a.id,19,'Non')
    with pytest.raises(tr.TrainingDenied):tr.submit(db,a.id,s.id,task.id,'Double')
    assert set(db.scalars(select(AuditLog.action))).issuperset({'TRAINING_TASK_CREATED','TRAINING_TASK_SUBMITTED','TRAINING_TASK_REVIEWED'})


def test_cross_space_and_legacy_grants(db,ctx,setup):
    admin,a,b,trainer,_=setup
    s=tr.create_space(db,admin.id,'A','individual',a.id)
    t=tr.create_space(db,admin.id,'B','individual',b.id)
    tr.enroll(db,admin.id,s.id,trainer.id,'trainer')
    task=tr.add_task(db,trainer.id,s.id,'Devoir','Consigne')
    with pytest.raises(tr.TrainingDenied):tr.add_task(db,trainer.id,t.id,'Intrusion','Non')
    with pytest.raises(tr.TrainingDenied):tr.submit(db,b.id,t.id,task.id,'Non')
    with pytest.raises(ValueError):grant_company_roles(db,b.id,s.company_id,['ADMIN'])
    with pytest.raises(WorkspaceDenied):set_membership(db,admin.id,s.organization_id,b.id,active=True)
    with pytest.raises(AccountFlowError):_verifier_dossiers(db,[s.company_id])
    assert accessible_company_ids(db,b.id)=={t.company_id}
    assert effective_roles(db,admin.id,ctx['company'].id)


def test_revoke_expire_archive_without_identity_change(db,ctx,setup):
    admin,a,b,trainer,_=setup
    grant_company_roles(db,a.id,ctx['company'].id,['LECTEUR'])
    s=tr.create_space(db,admin.id,'A','individual',a.id)
    tr.enroll(db,admin.id,s.id,trainer.id,'trainer')
    task=tr.add_task(db,trainer.id,s.id,'A','Consigne')
    tr.submit(db,a.id,s.id,task.id,'Travail')
    tr.revoke(db,admin.id,s.id,trainer.id)
    assert not effective_roles(db,trainer.id,s.company_id)
    s.ends_at=tr.now()-timedelta(seconds=1);s.starts_at=s.ends_at-timedelta(days=30);db.flush()
    assert accessible_company_ids(db,a.id)=={ctx['company'].id}
    assert db.get(User,a.id).is_active and db.get(User,a.id).expires_at is None
    with pytest.raises(tr.TrainingDenied):tr.task_view(db,a.id,s.id)
    tr.archive(db,admin.id,s.id)
    assert db.get(TrainingSubmission,(task.id,a.id)).answer=='Travail'
    assert db.get(TrainingSpace,s.id).archived_at


def test_live_closed(db,setup,monkeypatch):
    admin,a,*_=setup
    s=tr.create_space(db,admin.id,'A','individual',a.id)
    monkeypatch.setattr(settings,'environment','production')
    monkeypatch.setenv('LACOMPTA_ENV','live')
    assert not effective_roles(db,a.id,s.company_id)
    assert tr.visible_spaces(db,a.id)==[]
    with pytest.raises(tr.TrainingDenied):tr.create_space(db,admin.id,'B','group')


def test_migration_additive(db,ctx):
    # Exercise the new DDL against a copy of the previous metadata, not against a live DB.
    import importlib.util
    from pathlib import Path
    from sqlalchemy import create_engine, inspect, MetaData
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from app.db.base import Base
    path=Path(__file__).resolve().parents[1]/'alembic/versions/ws02a20261211_training.py'
    spec=importlib.util.spec_from_file_location('ws02_migration',path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    old=MetaData(naming_convention=Base.metadata.naming_convention)
    for table in Base.metadata.sorted_tables:
        if not table.name.startswith('training_'):table.to_metadata(old)
    engine=create_engine('sqlite://')
    with engine.begin() as c:
        old.create_all(c)
        previous=set(inspect(c).get_table_names())
        m.create_structures(Operations(MigrationContext.configure(c)))
        assert set(inspect(c).get_table_names())-previous=={'training_spaces','training_members','training_tasks','training_submissions','training_invitations'}
        for name in previous:assert name in inspect(c).get_table_names()
    engine.dispose()
    with pytest.raises(RuntimeError,match='QUALIFICATION_REQUIRED'):m.upgrade()


def test_web_private_views_and_csrf(db,ctx,setup,monkeypatch):
    from app.main import app
    from app.db.session import get_db
    from app.services.sessions import create_session
    from app.core.security import decode_token
    from app.web.deps import csrf_token_for_jti
    from fastapi.testclient import TestClient
    admin,a,b,trainer,outsider=setup
    monkeypatch.setattr(settings,'mfa_required_privileged',False)
    monkeypatch.setattr(settings,'mfa_required_all',False)
    s=tr.create_space(db,admin.id,'Groupe','group')
    for u,kind in [(a,'learner'),(b,'learner'),(trainer,'trainer')]:tr.enroll(db,admin.id,s.id,u.id,kind)
    task=tr.add_task(db,trainer.id,s.id,'Devoir','Consigne')
    tr.submit(db,b.id,s.id,task.id,'AUTRE_REMISE_PRIVEE')
    db.commit()
    app.dependency_overrides[get_db]=lambda:db
    try:
        with TestClient(app) as c:
            token=create_session(db,a,mfa_passed=True);csrf=csrf_token_for_jti(decode_token(token)['jti'])
            c.cookies.set('compta_session',token)
            r=c.get(f'/formation/{s.id}');assert r.status_code==200 and 'AUTRE_REMISE_PRIVEE' not in r.text
            path=f'/formation/{s.id}/devoirs/{task.id}/remise'
            assert c.post(path,data={'answer':'Ma réponse'},follow_redirects=False).status_code==403
            assert c.post(path,data={'answer':'Ma réponse'},headers={'X-CSRF-Token':csrf},follow_redirects=False).status_code==303
            assert c.post(f'/formation/{s.id}/devoirs',data={'title':'Non','instructions':'Non'},headers={'X-CSRF-Token':csrf}).status_code==403
            assert c.get('/parametres/espaces',follow_redirects=False).status_code==403
            c.cookies.set('compta_session',create_session(db,outsider,mfa_passed=True))
            assert c.get(f'/formation/{s.id}',follow_redirects=False).status_code==403
            c.cookies.set('compta_session',create_session(db,trainer,mfa_passed=True))
            assert 'AUTRE_REMISE_PRIVEE' in c.get(f'/formation/{s.id}').text
    finally:app.dependency_overrides.clear()


def test_trainer_distributes_private_case(db,setup):
    admin,a,b,trainer,outsider=setup
    group=tr.create_space(db,admin.id,'Groupe','group')
    for u,kind in [(a,'learner'),(b,'learner'),(trainer,'trainer')]:tr.enroll(db,admin.id,group.id,u.id,kind)
    with pytest.raises(tr.TrainingDenied):tr.distribute_case(db,trainer.id,group.id,outsider.id,'Non')
    with pytest.raises(tr.TrainingDenied):tr.distribute_case(db,a.id,group.id,b.id,'Non')
    case=tr.distribute_case(db,trainer.id,group.id,a.id,'Cas privé')
    assert case.parent_group_id==group.id and case.ends_at<=group.ends_at
    assert effective_roles(db,a.id,case.company_id)=={'COMPTABLE'}
    assert effective_roles(db,trainer.id,case.company_id)=={'LECTEUR'}
    assert not effective_roles(db,b.id,case.company_id)
    # Dossier individuel provisionné automatiquement dès l'affectation : même moteur unique idempotent.
    assert case.owner_id==a.id
    assert db.scalar(select(func.count(TrainingSpace.id)).where(TrainingSpace.parent_group_id==group.id))==2
    assert tr.distribute_case(db,trainer.id,group.id,a.id,'Double').id==case.id
    assert db.scalar(select(func.count(TrainingSpace.id)).where(TrainingSpace.parent_group_id==group.id,TrainingSpace.owner_id==a.id))==1
    tr.revoke(db,admin.id,group.id,trainer.id)
    assert not effective_roles(db,trainer.id,case.company_id)
    tr.archive(db,admin.id,group.id)
    assert not effective_roles(db,a.id,case.company_id)


def test_private_iam_invitation(db,ctx,setup,monkeypatch):
    import re
    import secrets
    from app.models import AccountRequest, EmailOutbox
    from app.services import account_requests as iam
    from app.core.security import hash_password
    from app.models.training import TrainingInvitation
    admin,a,b,trainer,_=setup
    monkeypatch.setattr(settings,'public_formation_enabled',False)
    monkeypatch.setattr(settings,'mail_simulation',True)
    monkeypatch.setattr(settings,'public_base_url',None)
    with pytest.raises(iam.AccountFlowError):iam.deposer_demande(db,kind='demo_formation',first_name='A',last_name='B',company_name='X',email='new@example.test',phone=None,motif='Test')
    request=tr.issue_invitation(db,admin.id,'new@example.test','Nouvel','Apprenant','individual',space_name='Cas neuf')
    assert request.assigned_company_ids=='[]' and not request.consentement
    assert db.scalar(select(User.id).where(User.email=='new@example.test')) is None
    out=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'invit-demande-{request.id}'))
    token=re.search(r'/invitation\?token=([A-Za-z0-9_-]+)',out.body_text).group(1)
    with pytest.raises(tr.TrainingDenied):tr.issue_invitation(db,admin.id,'new@example.test','Nouvel','Apprenant','individual',space_name='Double')
    _,u=iam.accepter_invitation(db,token,password_hash=hash_password(secrets.token_urlsafe(32)))
    s=db.get(TrainingSpace,db.get(TrainingInvitation,request.id).space_id)
    assert accessible_company_ids(db,u.id)=={s.company_id}
    assert effective_roles(db,u.id,s.company_id)=={'COMPTABLE'}
    assert u.email_verified_at and not u.is_superadmin and not u.roles and not u.companies
    assert request.invitation_token_hash is None
    assert s.ends_at-s.starts_at==timedelta(days=30)
    with pytest.raises(iam.AccountFlowError):iam.accepter_invitation(db,token,password_hash='invalid')


def test_invitation_expired_group_and_unauthorized_actor(db,setup,monkeypatch):
    import re
    from app.models import EmailOutbox
    from app.services import account_requests as iam
    admin,a,b,trainer,_=setup
    monkeypatch.setattr(settings,'mail_simulation',True)
    group=tr.create_space(db,admin.id,'Groupe','group')
    with pytest.raises(tr.TrainingDenied):tr.issue_invitation(db,a.id,'new@example.test','A','B','learner',group.id)
    request=tr.issue_invitation(db,admin.id,'new@example.test','A','B','learner',group.id)
    out=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'invit-demande-{request.id}'))
    token=re.search(r'/invitation\?token=([A-Za-z0-9_-]+)',out.body_text).group(1)
    tr.archive(db,admin.id,group.id)
    with pytest.raises(iam.AccountFlowError):iam.accepter_invitation(db,token,password_hash='invalid')
    assert db.scalar(select(User.id).where(User.email=='new@example.test')) is None


def test_admin_http_mfa_and_invitation_revocation(db,setup,monkeypatch):
    import secrets,re
    from cryptography.fernet import Fernet
    from app.core.security import hash_password,decode_token
    from app.models import UserTotp,AccountRequest,EmailOutbox
    from app.services import totp,account_requests as iam
    from app.services.sessions import create_session
    from app.main import app
    from app.db.session import get_db
    from app.web.deps import csrf_token_for_jti
    from fastapi.testclient import TestClient
    admin,a,b,trainer,_=setup
    monkeypatch.setattr(settings,'mfa_encryption_key',Fernet.generate_key().decode())
    monkeypatch.setattr(settings,'mfa_required_privileged',True)
    password=secrets.token_urlsafe(32);admin.password_hash=hash_password(password)
    factor=totp.generate_secret();db.add(UserTotp(user_id=admin.id,secret_encrypted=totp.encrypt_secret(factor),enabled=True,last_counter=-1));db.commit()
    token=create_session(db,admin,mfa_passed=True);csrf=csrf_token_for_jti(decode_token(token)['jti'])
    app.dependency_overrides[get_db]=lambda:db
    try:
        with TestClient(app) as c:
            c.cookies.set('compta_session',token)
            assert c.get('/formation').status_code==200
            data={'name':'Groupe neuf','kind':'group','owner_id':''}
            assert c.post('/formation/espaces',data=data,follow_redirects=False).status_code==403
            assert c.post('/formation/espaces',data=data,headers={'X-CSRF-Token':csrf},follow_redirects=False).status_code==303
            proof={'reauth_password':password,'reauth_code':totp.code_at(factor,totp.current_counter())}
            assert c.post('/formation/confirmation',data=proof,headers={'X-CSRF-Token':csrf},follow_redirects=False).status_code==303
            assert c.post('/formation/confirmation',data=proof,headers={'X-CSRF-Token':csrf},follow_redirects=False).status_code==403
            assert db.scalar(select(func.count(TrainingSpace.id)))==1
    finally:app.dependency_overrides.clear()
    req=tr.issue_invitation(db,admin.id,'new@example.test','A','B','individual',space_name='Dossier')
    mail=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'invit-demande-{req.id}'))
    token=re.search(r'/invitation\?token=([A-Za-z0-9_-]+)',mail.body_text).group(1)
    tr.revoke_invitation(db,admin.id,req.id)
    with pytest.raises(iam.AccountFlowError):iam.accepter_invitation(db,token,password_hash='invalid')
