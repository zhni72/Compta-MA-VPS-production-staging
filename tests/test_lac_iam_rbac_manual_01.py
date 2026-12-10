"""Recette autonome de la correction IAM, sans référentiel fiscal externe."""
from datetime import date
import re
import secrets
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from app.core.config import settings
from app.core.security import decode_token
from app.db import seed
from app.db.session import get_db
from app.main import app
from app.models import User, UserTotp, EmailOutbox, Entry, Journal, FiscalYear
from app.services import account_requests as requests, totp
from app.services.sessions import create_session, validate_session, MustEnrollMfa, SessionRevoked
from app.web.deps import csrf_token_for_jti, csrf_token_public

@pytest.fixture
def sample(db, monkeypatch):
    for name,value in dict(debug=False,mail_simulation=True,mfa_required_all=False,public_base_url="https://testserver",admin_notification_email="admin@example.test",public_formation_enabled=False,live_signup_enabled=False).items():
        monkeypatch.setattr(settings,name,value)
    seed.seed_roles(db); seed.seed_vat_rates(db)
    a=seed.create_company(db,"Dossier A",year=2026)
    b=seed.create_company(db,"Dossier B",year=2025)
    monkeypatch.setattr(settings,"public_signup_company_ids",str(a.id))
    password=secrets.token_urlsafe(24)
    users={r:seed.create_user(db,r.lower()+"@example.test",password,full_name=r,roles=(r,),company=a) for r in ("ADMIN","EXPERT_COMPTABLE","COMPTABLE","COMMERCIAL","CAISSIER","LECTEUR")}
    db.commit()
    app.dependency_overrides[get_db]=lambda:db
    try:
        with TestClient(app,base_url="https://testserver") as client:
            yield client,a,b,users,password
    finally:
        app.dependency_overrides.clear()

def csrf(client):
    token=client.cookies.get("compta_session") or client.cookies.get("compta_mfa_pending")
    return {"X-CSRF-Token":csrf_token_for_jti(decode_token(token)["jti"])} if token else {}

def login(client,user,password):
    r=client.post("/connexion",data={"email":user.email,"password":password,"next":"/"},headers=csrf(client),follow_redirects=False)
    assert r.status_code==303
    return r

def web_post(client,path,data=None):
    return client.post(path,data=data or {},headers=csrf(client),follow_redirects=False)

def bearer(client):
    return {"Authorization":"Bearer "+client.cookies.get("compta_session")}

def test_reader_web_and_api_denied(db,sample):
    client,a,b,users,password=sample
    login(client,users["LECTEUR"],password)
    paths=("/parametres/utilisateurs","/admin/demandes","/tiers/nouveau","/factures/nouvelle?type=achat","/factures/nouvelle?type=vente","/ecritures/nouvelle","/immobilisations/nouvelle")
    for path in paths:
        r=client.get(path,follow_redirects=False)
        assert r.status_code==403,path
        assert users["ADMIN"].email not in r.text
    from app.web import routes,demandes
    for router in (routes.router,demandes.router):
        for route in router.routes:
            if not any("exiger_action.<locals>.dependency" in getattr(getattr(d,"call",None),"__qualname__","") for d in route.dependant.dependencies):continue
            if "POST" in route.methods:
                path=re.sub(r"\{[^}]+\}","999999",route.path)
                assert web_post(client,path).status_code==403,path
    assert client.get("/api/auth/users",headers=bearer(client)).status_code==403
    assert client.post("/api/auth/users",headers=bearer(client),json={}).status_code==403
    assert client.get(f"/api/companies/{b.id}",headers=bearer(client)).status_code==403
    for path in ("/api/invoices","/api/entries","/api/payroll/employees"):
        r=client.post(path,headers=bearer(client),json={})
        assert r.status_code==403,(path,r.status_code)
    r=client.get("/factures?type=achat")
    assert r.status_code==200
    assert 'href="/factures/nouvelle' not in r.text
    assert 'href="/parametres/utilisateurs"' not in r.text
    assert client.get("/etats/balance").status_code==200
    assert db.execute(select(func.count()).select_from(User)).scalar_one()==len(users)

@pytest.mark.parametrize("role,admin,sales,accounting,tiers",[("ADMIN",False,True,True,True),("EXPERT_COMPTABLE",False,True,True,True),("COMPTABLE",False,True,True,True),("COMMERCIAL",False,True,False,True),("CAISSIER",False,False,False,True),("LECTEUR",False,False,False,False)])
def test_role_matrix(sample,role,admin,sales,accounting,tiers):
    client,a,b,users,password=sample
    login(client,users[role],password)
    for path,allowed in [("/parametres/utilisateurs",admin),("/factures/nouvelle",sales),("/ecritures/nouvelle",accounting),("/tiers/nouveau",tiers)]:
        response=client.get(path,follow_redirects=False)
        assert response.status_code==(200 if allowed else 403),(role,path,response.status_code)

def test_mfa_all_reader_real_https(db,sample,monkeypatch):
    client,a,b,users,password=sample;reader=users["LECTEUR"]
    old=create_session(db,reader)
    monkeypatch.setattr(settings,"mfa_required_all",True)
    with pytest.raises(MustEnrollMfa):validate_session(db,decode_token(old))
    login(client,reader,password); token=client.cookies.get("compta_session")
    assert client.get("/",follow_redirects=False).headers["location"]=="/mfa/enroler"
    assert client.get("/api/auth/me",headers=bearer(client)).status_code==403
    r=client.get("/mfa/enroler");assert r.status_code==200 and "data:image/png;base64," in r.text
    secret=totp.decrypt_secret(db.get(UserTotp,reader.id).secret_encrypted)
    counter=totp.current_counter()
    assert web_post(client,"/mfa/enroler/confirmer",{"code":totp.code_at(secret,counter)}).status_code==303
    assert client.cookies.get("compta_session")!=token
    with pytest.raises(SessionRevoked):validate_session(db,decode_token(token))
    assert client.get("/factures?type=achat").status_code==200
    assert client.get("/parametres/utilisateurs",follow_redirects=False).status_code==403
    assert web_post(client,"/mfa/desactiver",{"password":password}).status_code==403
    assert db.get(UserTotp,reader.id).enabled
    assert web_post(client,"/deconnexion").status_code==303
    assert login(client,reader,password).headers["location"].startswith("/mfa/verifier")
    assert client.cookies.get("compta_session") is None
    assert web_post(client,"/mfa/verifier",{"code":totp.code_at(secret,counter+1),"next":"/"}).status_code==303
    assert client.get("/factures?type=achat").status_code==200

def test_activation_session_switch(db,sample):
    client,a,b,users,password=sample
    login(client,users["ADMIN"],password); previous=client.cookies.get("compta_session")
    assert client.get("/connexion?activation=true",follow_redirects=False).status_code==200
    login(client,users["LECTEUR"],password)
    with pytest.raises(SessionRevoked):validate_session(db,decode_token(previous))
    assert decode_token(client.cookies.get("compta_session"))["sub"]==str(users["LECTEUR"].id)
    assert client.get("/parametres/utilisateurs",follow_redirects=False).status_code==403

def test_dedup_verified_requests(db,sample):
    client,a,b,users,password=sample
    def deposit(email):
        d,t=requests.deposer_demande(db,kind="demo_prospect",first_name="Test",last_name="User",company_name="Fictive",email=email,phone=None,motif="test")
        db.commit();return d,t
    one,t1=deposit("prospect@example.test");two,t2=deposit("PROSPECT@example.test")
    for t in (t1,t2):
        assert client.post("/verifier-email",data={"token":t,"csrf_token":csrf_token_public(t)}).status_code==200
    db.refresh(one);db.refresh(two)
    assert one.status=="en_attente" and two.status=="expiree"
    assert db.execute(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.kind=="admin_notification")).scalar_one()==1
    d,t=deposit(users["LECTEUR"].email)
    assert client.post("/verifier-email",data={"token":t,"csrf_token":csrf_token_public(t)}).status_code==200
    db.refresh(d);assert d.status=="expiree"

def test_audit_linked_entries_scoped(db,sample):
    client,a,b,users,password=sample
    for c,label in ((a,"Visible"),(b,"Autre dossier confidentiel")):
        fy=db.execute(select(FiscalYear).where(FiscalYear.company_id==c.id)).scalar_one()
        j=db.execute(select(Journal).where(Journal.company_id==c.id,Journal.code=="OD")).scalar_one()
        db.add(Entry(company_id=c.id,fiscal_year_id=fy.id,journal_id=j.id,entry_date=date(fy.year,1,1),label=label,source="manual",source_id=0))
    db.commit()
    e=db.execute(select(Entry).where(Entry.company_id==a.id)).scalar_one()
    login(client,users["LECTEUR"],password)
    r=client.get(f"/api/audit/ecritures/{e.id}/piste",headers=bearer(client))
    assert r.status_code==200
    assert [e["label"] for e in r.json()["ecritures_liees"]]==["Visible"]
