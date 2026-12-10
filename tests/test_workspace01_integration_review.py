"""Preuves sur SQLite synthétique ou cluster PostgreSQL de qualification isolé."""
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
from contextlib import contextmanager
import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from app.models import Base, Company, Account, User, Role, Organization, OrganizationMembership, CompanyRoleAssignment, PlatformAdminAssignment, CompanyAccount
from app.core.workspace_policy import effective_roles, accessible_company_ids, is_platform_admin, grant_company_roles
from app.services.accounts import ensure_account, find_account, count_accounts
from app.api.deps import get_current_company, require_roles, require_path_company_roles, require_platform_admin, get_current_user
from app.web.deps import get_web_company, exiger_action, NotAuthorized
from app.core.audit import log_action
from app.db.session import get_db

@contextmanager
def _isolated_session():
    pg = os.environ.get('TEST_DATABASE_URL')
    if pg:
        url = make_url(pg)
        assert url.get_backend_name() == 'postgresql' and url.host == '127.0.0.1'
        assert url.database == 'compta_ma_test' and url.username == 'lac_ws01_qa'
        directory = Path(os.environ['WS_QA_DATA']).resolve()
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                assert conn.exec_driver_sql('SELECT current_database(),current_user').one() == ('compta_ma_test','lac_ws01_qa')
                assert Path(conn.exec_driver_sql('SHOW data_directory').scalar_one()).resolve() == directory
                conn.rollback()
                tx = conn.begin()
                try:
                    with Session(conn, expire_on_commit=False, autoflush=False, join_transaction_mode='create_savepoint') as session:
                        yield session
                finally:
                    if tx.is_active: tx.rollback()
        finally:
            engine.dispose()
    else:
        engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread':False})
        @event.listens_for(engine, 'connect')
        def fk(c,r): c.execute('PRAGMA foreign_keys=ON')
        Base.metadata.create_all(engine)
        try:
            with Session(engine, expire_on_commit=False, autoflush=False) as session:
                yield session
        finally:
            engine.dispose()

@pytest.fixture
def db():
    with _isolated_session() as db:
        db.add_all([Organization(id=1,name='A'), Organization(id=2,name='B')]); db.flush()
        db.add_all([Company(id=1,name='A',organization_id=1),Company(id=2,name='B',organization_id=2)])
        db.add_all([Role(id=1,code='ADMIN',name='Admin'), Role(id=2,code='LECTEUR',name='Read'), Role(id=3,code='COMPTABLE',name='Write')]); db.flush()
        db.add_all([User(id=1,email='a@example.test',full_name='A',password_hash='not-a-real-hash'),User(id=2,email='b@example.test',full_name='B',password_hash='not-a-real-hash'),User(id=3,email='c@example.test',full_name='C',password_hash='not-a-real-hash')]);db.flush()
        grant_company_roles(db,1,1,['ADMIN']);grant_company_roles(db,1,2,['LECTEUR']);grant_company_roles(db,2,2,['COMPTABLE'])
        db.add(PlatformAdminAssignment(user_id=2));db.flush()
        db.add(Account(number='3421',label='Standard',account_class=3,is_standard=True));db.commit()
        yield db

def test_scope(db):
    assert effective_roles(db,1,1)=={'ADMIN'}
    assert effective_roles(db,1,2)=={'LECTEUR'}
    assert accessible_company_ids(db,2)=={2}
    assert accessible_company_ids(db,3)==set()
    assert not is_platform_admin(db,1) and is_platform_admin(db,2)
    assert not effective_roles(db,2,1)

def test_revocation(db):
    member=db.get(OrganizationMembership,(2,1));member.is_active=False;db.commit()
    assert not effective_roles(db,1,2)
    assert accessible_company_ids(db,1)=={1}
    db.get(User,1).expires_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(seconds=1);db.commit()
    assert not accessible_company_ids(db,1)

def test_api_header_and_path(db):
    user=db.get(User,1)
    assert get_current_company(1,db,user).id==1
    with pytest.raises(HTTPException): get_current_company(999,db,user)
    with pytest.raises(HTTPException): require_roles('ADMIN')(user,db.get(Company,2),db)
    with pytest.raises(HTTPException): require_path_company_roles('ADMIN')(2,user,db)
    assert require_path_company_roles('ADMIN')(1,user,db)==user
    with pytest.raises(HTTPException): require_platform_admin(user,db)

def test_web_cookie_and_admin(db):
    user=db.get(User,1)
    def req(cookie): return Request({'type':'http','headers':[(b'cookie',cookie.encode())]})
    assert get_web_company(req('compta_company=2'),db,user).id==2
    with pytest.raises(NotAuthorized): get_web_company(req('compta_company=999'),db,user)
    with pytest.raises(NotAuthorized): exiger_action('accounting')(user,db.get(Company,2),db)
    with pytest.raises(NotAuthorized): exiger_action('admin')(user,db)
    exiger_action('admin')(db.get(User,2),db)

def test_private_account(db):
    a=ensure_account(db,'34210001',label='Private A',company_id=1)
    assert find_account(db,'34210001',company_id=2) is None
    b=ensure_account(db,'34210001',label='Private B',company_id=2)
    assert a.id==b.id and a.label!=b.label
    assert db.get(Account,a.id).label=='Compte privé'
    assert count_accounts(db,company_id=1)==2
    assert ensure_account(db,'3421',label='Overwrite',company_id=1).label=='Standard'
    assert find_account(db,'34210001',company_id=1).label=='Private A'

def test_audit(db):
    row=log_action(db,'test','Company',user_id=1,company_id=2)
    assert row.organization_id==2

def test_http_accounts_and_company_roles(db):
    from app.main import app
    user=db.get(User,1)
    ensure_account(db,'34210001',label='Private A',company_id=1);db.commit()
    def get_test_db(): yield db
    app.dependency_overrides[get_db]=get_test_db
    app.dependency_overrides[get_current_user]=lambda: user
    try:
        with TestClient(app) as c:
            a=c.get('/api/accounts/34210001',headers={'X-Company-Id':'1'})
            assert a.status_code==200 and a.json()['label']=='Private A'
            assert c.get('/api/accounts/34210001',headers={'X-Company-Id':'2'}).status_code==404
            assert c.post('/api/accounts',headers={'X-Company-Id':'2'},json={'number':'34210002','label':'Forbidden'}).status_code==403
            assert c.post('/api/companies/2/fiscal-years',headers={'X-Company-Id':'1'},json={'year':2027}).status_code==403
            assert c.get('/api/auth/users',headers={'X-Company-Id':'1'}).status_code==403
    finally: app.dependency_overrides.clear()


def test_accounting_reporting_preserves_amounts_and_labels(db):
    from app.models import FiscalYear, Journal, Entry, EntryLine
    from app.services.reporting import balance_generale
    from decimal import Decimal
    for c in (1,2):
        ensure_account(db,'34210001',label=f'Private {c}',company_id=c)
        db.add(FiscalYear(id=c,company_id=c,year=2026,start_date=date(2026,1,1),end_date=date(2026,12,31)))
        db.add(Journal(id=c,company_id=c,code='OD',label='OD'));db.flush()
        e=Entry(company_id=c,fiscal_year_id=c,journal_id=c,entry_date=date(2026,1,1),label='Synthetic',status='validated')
        db.add(e);db.flush()
        e.lines.extend([EntryLine(account_number='34210001',debit=Decimal('100')),EntryLine(account_number='3421',credit=Decimal('100'))]);db.flush()
    for c in (1,2):
        balance=balance_generale(db,c,date(2026,1,1),date(2026,12,31))
        assert balance['equilibre'] and balance['total_debit']==balance['total_credit']==Decimal('100')
        assert next(line['label'] for line in balance['lines'] if line['account_number']=='34210001')==f'Private {c}'
