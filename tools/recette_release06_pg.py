"""Release06: destructive test data only in a disposable PostgreSQL instance."""
import os
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from fastapi.testclient import TestClient
from app.core.config import settings
from app.core.security import hash_password
from app.core.rate_limit import check_and_record
from app.db import seed
from app.db.session import get_db
from app.main import app
from app.models import AccountRequest, Company, EmailOutbox, User, PasswordResetToken, RateCounter
from app.services import account_requests as p, mailer
from app.web.deps import csrf_token_public

URL = os.environ['TEST_DATABASE_URL']
url = make_url(URL)
assert url.get_backend_name() == 'postgresql' and url.database == 'compta_ma_test'
assert url.host == '127.0.0.1' and url.username == 'lac_r06_test'
assert settings.database_url == URL and settings.mail_simulation and settings.environment == 'test'
assert os.environ.get('LAC_R06_EPHEMERAL') == '1'
engine = create_engine(URL, connect_args={'options':'-c lock_timeout=10000 -c statement_timeout=25000'})
with engine.connect() as conn:
    assert conn.execute(text('select current_database()')).scalar_one() == 'compta_ma_test'
    assert conn.execute(text('select count(*) from account_requests')).scalar_one() == 0
    assert conn.execute(text('select count(*) from users')).scalar_one() == 0

def session():
    return Session(engine, autoflush=False, expire_on_commit=False)

def dep():
    with session() as db:
        yield db

app.dependency_overrides[get_db] = dep
settings.admin_notification_email = 'admin@example.test'
settings.public_formation_enabled = False
settings.live_signup_enabled = False
settings.mail_max_per_hour = 1000
settings.mfa_required_privileged = False
password = 'Long test phrase 2026!'
with session() as db:
    seed.load_plan_comptable(db)
    seed.seed_vat_rates(db)
    seed.seed_roles(db)
    company = seed.create_company(db, 'Atlas Test SARL', year=2026, ice='001234567000012', fiscal_id='1234567', rc='12345', address='12 rue Test', city='Rabat')
    other = seed.create_company(db, 'Other Test SARL', year=2026, ice='009876543000099', fiscal_id='7654321', rc='54321', address='1 rue Test', city='Rabat')
    admin = seed.create_user(db, 'admin@test.ma', password, full_name='Admin Test', roles=('ADMIN','EXPERT_COMPTABLE'), company=company, is_superadmin=True)
    db.commit()
    cid, oid, aid = company.id, other.id, admin.id
settings.public_signup_company_ids = str(cid)

def request(email, kind='demo_prospect'):
    with session() as db:
        d,t = p.deposer_demande(db, kind=kind, first_name='Test', last_name='User', company_name='Test SARL', email=email, phone=None, motif='test')
        i=d.id; db.commit(); return i,t

def approve(i):
    with session() as db:
        d=db.get(AccountRequest,i)
        t=p.valider_demande(db,d,roles=['LECTEUR'],company_ids=[cid],admin_id=aid)
        db.commit(); return t

def confirm(t):
    with session() as db:
        p.verifier_email(db,t); db.commit()

def reject(fn):
    try: fn()
    except p.AccountFlowError: return
    raise AssertionError('Expected AccountFlowError')

def race(fn):
    b=Barrier(2,timeout=15)
    def worker(i):
        b.wait(); return fn(i)
    with ThreadPoolExecutor(max_workers=2) as ex:
        futures=[ex.submit(worker,i) for i in range(2)]
        return [f.result(timeout=60) for f in futures]

def post(path,data):
    with TestClient(app) as client:
        return client.post(path,data=data,follow_redirects=False).status_code

def emails(kind, key=None):
    with session() as db:
        q=select(EmailOutbox).where(EmailOutbox.kind==kind)
        if key is not None: q=q.where(EmailOutbox.dedupe_key==key)
        return list(db.execute(q).scalars())

# Confirm and activate through actual routes, each HTTP call with own session.
i,t=request('prospect@example.test')
assert race(lambda _:post('/verifier-email',{'token':t,'csrf_token':csrf_token_public(t)})) == [200,200]
assert len(emails('demande_confirmee',f'conf-demande-{i}'))==1
assert len(emails('admin_notification',f'admin-notif-{i}-en_attente'))==1
print('PG_CONFIRM_CONCURRENT=PASS',flush=True)
# approval vs refusal: exactly one wins, both sessions pre-read the same state.
b=Barrier(2,timeout=15)
def decision(j):
    with session() as db:
        d=db.get(AccountRequest,i); b.wait()
        try:
            if j==0: p.valider_demande(db,d,roles=['LECTEUR'],company_ids=[cid],admin_id=aid)
            else: p.refuser_demande(db,d,motif='Refus pour recette',admin_id=aid)
            db.commit(); return True
        except p.AccountFlowError:
            db.rollback(); return False
assert sorted(race(decision)) == [False,True]
print('PG_DECISION_CONCURRENT=PASS',flush=True)
i,t=request('activation@example.test'); confirm(t); inv=approve(i)
# Change allowlist after approval; activation must reject then succeed on restoration.
settings.public_signup_company_ids=str(oid)
with session() as db:
    reject(lambda:p.accepter_invitation(db,inv,password_hash=hash_password(password)))
settings.public_signup_company_ids=str(cid)
assert sorted(race(lambda _:post('/invitation',{'token':inv,'password':password,'password_confirm':password,'site_web':''}))) == [303,400]
with session() as db:
    u=db.execute(select(User).where(User.email=='activation@example.test')).scalar_one()
    assert {r.code for r in u.roles}=={'LECTEUR'} and {c.id for c in u.companies}=={cid}
    uid=u.id
assert len(emails('activation',f'activation-user-{uid}'))==1
assert len(emails('admin_notification',f'admin-notif-{i}-compte_active'))==1
print('PG_ACTIVATION_CONCURRENT_AND_NOTIFICATIONS=PASS',flush=True)
# Old formation invitation cannot be accepted after closing the public path.
settings.public_formation_enabled=True
i,t=request('formation@example.test','demo_formation'); confirm(t); inv=approve(i)
settings.public_formation_enabled=False
with session() as db:
    reject(lambda:p.accepter_invitation(db,inv,password_hash=hash_password(password)))
settings.public_formation_enabled=True
i,t=request('formation2@example.test','demo_formation'); confirm(t)
settings.public_formation_enabled=False
reject(lambda:approve(i))
settings.public_signup_company_ids='invalid'
i,t=request('invalid-list@example.test'); confirm(t); reject(lambda:approve(i))
settings.public_signup_company_ids=str(cid)
print('PG_PUBLIC_GUARDS=PASS',flush=True)
# Concurrent issuance serializes on the User row, then only the latest token works.
assert race(lambda _:post('/mot-de-passe-oublie',{'email':'activation@example.test','site_web':''}))==[200,200]
with session() as db:
    tokens=list(db.execute(select(PasswordResetToken).where(PasswordResetToken.user_id==uid,PasswordResetToken.used_at.is_(None))).scalars())
    assert len(tokens)==1
    # Use a known fresh token for consumption test, never expose raw token in output.
    raw=p.new_token(); tokens[0].token_hash=p.token_hash(raw); db.commit()
assert sorted(race(lambda _:post('/reinitialiser',{'token':raw,'password':password+'2','password_confirm':password+'2','site_web':''})))==[303,400]
print('PG_RESET_CONCURRENT=PASS',flush=True)
# Atomic limit under concurrent requests with a pre-existing counter.
with session() as db: assert check_and_record(db,'release06-test',2,3600)[0]
def counter(_):
    with session() as db: return check_and_record(db,'release06-test',2,3600)[0]
assert sorted(race(counter))==[False,True]
print('PG_RATE_CONCURRENT=PASS',flush=True)
with session() as db:
    mailer.queue_email(db,to_email='test@example.test',subject='Test',body_text='Test',kind='r06_test',dedupe_key='r06-test-dispatch'); db.commit()
mailer.clear_simulation()
def flush(_):
    with session() as db: return mailer.flush_outbox(db,limit=50)
race(flush)
assert len([v for v in mailer.SENT_SIMULATION if v['kind']=='r06_test'])==1
assert emails('r06_test')[0].status=='sent'
print('PG_OUTBOX_CONCURRENT=PASS',flush=True)
app.dependency_overrides.clear(); engine.dispose()
print('POSTGRES_CONCURRENCY=PASS',flush=True)
