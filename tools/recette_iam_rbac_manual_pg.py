"""Recette de concurrence strictement sur PostgreSQL jetable, jamais DEMO/LIVE."""
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from app.core.config import settings
from app.db import seed
from app.models import AccountRequest, User
from app.services import account_requests as p

url = make_url(os.environ['TEST_DATABASE_URL'])
assert os.environ.get('LAC_RBAC_EPHEMERAL') == '1'
assert url.get_backend_name() == 'postgresql' and url.host == '127.0.0.1'
assert url.database == 'compta_ma_test' and url.username == 'lac_rbac_test'
assert make_url(settings.database_url) == url and settings.mail_simulation
assert settings.environment == 'test' and not settings.is_demo
engine = create_engine(url, connect_args={'options':'-c lock_timeout=10000 -c statement_timeout=20000'})

def session():
    return Session(engine, expire_on_commit=False, autoflush=False)

def deposit(db, email):
    return p.deposer_demande(db,kind='demo_prospect',first_name='Test',last_name='Recette',company_name='Fictive',email=email,phone=None,motif='decouverte')

def race(fn, inputs):
    barrier = Barrier(2,timeout=15)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fn, value, barrier) for value in inputs]
        return [f.result(timeout=45) for f in futures]

try:
    with session() as db:
        assert db.execute(text('select current_database(), current_user')).one() == ('compta_ma_test','lac_rbac_test')
        assert db.execute(select(User.id)).first() is None
        assert db.execute(select(AccountRequest.id)).first() is None
        seed.seed_roles(db)
        company = seed.create_company(db,'Societe recette fictive',year=2026)
        admin = seed.create_user(db,'admin@example.test',secrets.token_urlsafe(24),roles=('ADMIN',),company=company,is_superadmin=True)
        cid, aid = company.id, admin.id
        settings.public_signup_company_ids = str(cid)
        a, ta = deposit(db,'duplicate@example.test')
        b, tb = deposit(db,'DUPLICATE@example.test')
        ids = [a.id,b.id]
        db.commit()

    def confirm(token, barrier):
        with session() as db:
            barrier.wait()
            d,effect = p.verifier_email_avec_effet(db, token)
            status = d.status
            db.commit()
            return status,effect

    results = race(confirm,[ta,tb])
    assert sorted(results) == [('en_attente',True),('expiree',False)], 'PG_CONFIRM_DUPLICATE'
    with session() as db:
        assert sorted(db.get(AccountRequest,i).status for i in ids) == ['en_attente','expiree']
        # Reproduction de deux anciennes demandes verifiees, avant ce correctif.
        c,_ = deposit(db,'legacy@example.test')
        d,_ = deposit(db,'legacy@example.test')
        c.status = d.status = 'en_attente'
        ids2 = [c.id,d.id]
        db.commit()
    print('PG_CONCURRENT_DUPLICATE_CONFIRM=PASS',flush=True)

    def approve(i,barrier):
        with session() as db:
            d = db.get(AccountRequest,i)
            barrier.wait()
            try:
                p.valider_demande(db,d,roles=['LECTEUR'],company_ids=[cid],admin_id=aid)
                db.commit()
                return True
            except p.AccountFlowError as exc:
                db.rollback()
                assert 'invitation active' in str(exc), 'UNEXPECTED_APPROVAL_REFUSAL'
                return False

    assert sorted(race(approve,ids2)) == [False,True], 'PG_APPROVAL_DUPLICATE'
    with session() as db:
        rows = [db.get(AccountRequest,i) for i in ids2]
        assert sum(bool(r.invitation_token_hash) for r in rows) == 1
    print('PG_CONCURRENT_DUPLICATE_APPROVAL=PASS',flush=True)
finally:
    engine.dispose()
