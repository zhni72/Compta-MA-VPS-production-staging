"""Qualification du plan FQ01 sur un jeu synthétique reproduisant la topologie inventoriée."""
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
import importlib.util
import pytest
from sqlalchemy import select
from app.core.config import settings
from app.db.seed import seed_roles,create_company,get_or_create_fiscal_year,load_plan_comptable
from app.services.accounting import create_entry,get_journal,get_fiscal_year
from app.models import User,Role,Company,AuditLog
from app.models.iam import AccountRequest,UserTotp,UserSession
from app.models.workspace import Organization,OrganizationMembership,CompanyRoleAssignment,PlatformAdminAssignment
from app.models.training import TrainingSpace,TrainingMember
from app.core.audit import log_action

spec=importlib.util.spec_from_file_location('fq_cleanup',Path(__file__).resolve().parents[1]/'scripts/lac_fq01_demo_cleanup.py')
fq=importlib.util.module_from_spec(spec);spec.loader.exec_module(fq)

@pytest.fixture
def inventory(db,monkeypatch):
    monkeypatch.setattr(settings,'environment','test')
    seed_roles(db);load_plan_comptable(db);now=datetime.now(timezone.utc).replace(tzinfo=None)
    for i,name in enumerate(fq.USERS,1):
        db.add(User(id=i,full_name=name,email=f'fixture{i}@example.test',password_hash='fixture-only',is_superadmin=False,status='actif',is_active=True,expires_at=datetime(2026,12,16,21,8,25,453288) if i==6 else None,email_verified_at=now if i>=6 else None))
    db.flush()
    for i in (1,2):
        db.add(PlatformAdminAssignment(user_id=i));db.add(UserTotp(user_id=i,enabled=True,secret_encrypted='fixture-only'))
    for i in range(1,8):
        db.add(AccountRequest(id=i,first_name='Fixture',last_name=str(i),company_name='Test',email=f'request{i}@example.test',motif='Fixture',kind='demo_prospect' if i<3 else 'demo_formation' if i<6 else 'professional',status='en_attente' if i==1 else 'invitation_emise',created_user_id=None if i==1 else i+4))
    for i,name in enumerate(fq.ORGS,1):
        db.add(Organization(id=i,name=name,kind='enterprise' if i==6 else 'cabinet' if i==7 else 'legacy',is_active=i!=7))
    db.flush()
    for i,name in enumerate(fq.COMPANIES,1):
        c=create_company(db,name,year=2026,organization_id=min(i,7),is_active=i!=7,require_ice=False)
        assert c.id==i
        if i!=8:get_or_create_fiscal_year(db,c,2025)
    memberships={(1,i,True,False) for i in range(1,7)}|{(2,i,True,False) for i in range(1,6)}|{(3,i,True,False) for i in (7,8,9)}|{(4,i,True,False) for i in (7,8)}|{(5,9,True,False),(7,10,True,True),(7,11,False,False)}
    for org,user,active,admin in memberships:db.add(OrganizationMembership(organization_id=org,user_id=user,is_active=active,is_org_admin=admin))
    db.flush()
    roles={r.code:r.id for r in db.scalars(select(Role))}
    assignments={(c,c,u,r) for c in (1,2) for u,r in [(1,'ADMIN'),(2,'ADMIN'),(3,'COMPTABLE'),(4,'COMPTABLE'),(5,'LECTEUR')]}|{(1,1,6,'LECTEUR'),(3,3,7,'LECTEUR'),(3,3,8,'COMPTABLE'),(3,3,9,'COMPTABLE'),(4,4,7,'LECTEUR'),(4,4,8,'COMPTABLE'),(5,5,9,'LECTEUR')}
    for c,o,u,r in assignments:db.add(CompanyRoleAssignment(company_id=c,organization_id=o,user_id=u,role_id=roles[r]))
    for i,name in enumerate(('RECETTE FORMATION 2026','CAS PRATIQUE 01','RECETTE IAM FINAL 03'),1):
        db.add(TrainingSpace(id=i,name=name,organization_id=i+2,company_id=i+2,kind='individual' if i==2 else 'group',owner_id=8 if i==2 else None,parent_group_id=1 if i==2 else None,starts_at=now-timedelta(days=2),ends_at=now+timedelta(days=20),archived_at=now-timedelta(days=1) if i==1 else None,created_by=1,responsible_trainer_id=7 if i<3 else None,draft=False))
    db.flush()
    for s,u,k,r in ((1,7,'trainer',False),(1,8,'learner',False),(1,9,'learner',True),(2,7,'trainer',False),(2,8,'learner',False),(3,9,'trainer',True)):
        db.add(TrainingMember(space_id=s,user_id=u,kind=k,revoked=r))
    for uid in (1,3,4):db.add(UserSession(jti=f'fixture-{uid}',user_id=uid,absolute_expires_at=now+timedelta(hours=1)))
    db.flush()
    for cid,uid in ((1,1),(2,1),(4,8)):
        create_entry(db,company_id=cid,fiscal_year=get_fiscal_year(db,cid,2026),journal=get_journal(db,cid,'OD'),entry_date=date(2026,1,5),label='Fixture protégée',lines=[{'account_number':'5141','debit':100},{'account_number':'7111','credit':100}],created_by=uid,validate=True)
    log_action(db,'FIXTURE','Company',1,user_id=1,company_id=1)
    db.commit();return db


def test_full_cleanup_and_idempotence(inventory):
    db=inventory
    before=fq.snapshot(db)
    assert fq.execute_plan(db)['status']=='PLAN_PASS'
    assert fq.snapshot(db)==before
    db.rollback()
    with db.get_bind().begin() as conn:
        with fq.AtomicSession(bind=conn,join_transaction_mode='rollback_only',autoflush=False) as atomic:
            result=fq.execute_plan(atomic,True)
    db.expire_all()
    assert result['status']=='APPLY_PASS' and result['protected_rows']=='PASS'
    after=fq.snapshot(db)
    assert all(after['audit_log'][k]==v for k,v in before['audit_log'].items())
    assert len(before['entries'])==3 and len(before['entry_lines'])==6
    assert before['entries']==after['entries'] and before['user_totp']==after['user_totp']
    assert db.get(UserSession,'fixture-1').revoked_at is None
    assert db.get(UserSession,'fixture-3').revoked_at is not None
    assert db.get(UserSession,'fixture-4').revoked_at is not None
    assert fq.execute_plan(db,True)=={'status':'ALREADY_APPLIED','changes':0}
    assert fq.snapshot(db)==after


def test_drift_no_mutation(inventory):
    db=inventory;db.get(User,4).full_name='Different';db.flush();before=fq.snapshot(db)
    with pytest.raises(fq.Hold,match='USER_INVENTORY_DRIFT'):fq.execute_plan(db,True)
    assert fq.snapshot(db)==before


def test_failure_rolls_back(inventory,monkeypatch):
    db=inventory;before=fq.snapshot(db)
    def fail(*a,**k):raise fq.Hold('INJECTED_FAILURE')
    monkeypatch.setattr(fq.training,'distribute_case',fail)
    db.rollback()
    with pytest.raises(fq.Hold,match='INJECTED_FAILURE'):
        with db.get_bind().begin() as conn:
            with fq.AtomicSession(bind=conn,join_transaction_mode='rollback_only',autoflush=False) as atomic:
                fq.execute_plan(atomic,True)
    db.expire_all();assert fq.snapshot(db)==before
