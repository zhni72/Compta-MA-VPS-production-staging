"""Recette différentielle : interface et sécurisation contextuelle, sans envoi réel."""
from datetime import timedelta
import pytest
from app.core.config import settings
from app.core.security import decode_token
from app.models import UserTotp
from app.models.training import TrainingAdminGrant
from app.services import training as tr, totp
from app.services.sessions import create_session
from app.web.deps import SESSION_COOKIE
from app.db.seed import create_user

@pytest.fixture(autouse=True)
def _qualified(monkeypatch):
    monkeypatch.setattr(settings,"environment","test")

def login(client, db, user):
    if db.get(UserTotp,user.id) is None:
        db.add(UserTotp(user_id=user.id,secret_encrypted=totp.encrypt_secret(totp.generate_secret()),
                        enabled=True,confirmed_at=tr.now(),last_counter=-1))
        db.commit()
    token=create_session(db,user,mfa_passed=True)
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE,token)
    return decode_token(token)["jti"]

def test_contextual_security(client,db,ctx):
    admin=ctx["user"]
    jti=login(client,db,admin)
    s=tr.create_space(db,admin.id,"Session protégée","group")
    db.commit()
    r=client.get(f"/formation?vue=session&session_id={s.id}")
    assert r.status_code==200 and "academy-confirmation" in r.text
    assert "Confirmer pour 5 minutes" not in r.text
    assert client.get("/formation/confirmation-etat").json()=={"confirmed":False}
    assert client.post(f"/formation/{s.id}/archiver",data={},follow_redirects=False).status_code==403
    assert s.archived_at is None
    factor=db.get(UserTotp,admin.id)
    code=totp.code_at(totp.decrypt_secret(factor.secret_encrypted),totp.current_counter())
    r=client.post("/formation/confirmation",data={"reauth_password":"wrong","reauth_code":code},headers={"Accept":"application/json"},follow_redirects=False)
    assert r.status_code==403
    assert db.get(TrainingAdminGrant,jti) is None
    r=client.post("/formation/confirmation",data={"reauth_password":"MotDePasse123","reauth_code":code},headers={"Accept":"application/json"},follow_redirects=False)
    assert r.status_code==200 and r.json()=={"confirmed":True}
    assert client.get("/formation/confirmation-etat").json()=={"confirmed":True}
    r=client.post("/formation/confirmation",data={"reauth_password":"MotDePasse123","reauth_code":code},headers={"Accept":"application/json"},follow_redirects=False)
    assert r.status_code==403  # anti-replay, existing verifier
    grant=db.get(TrainingAdminGrant,jti)
    grant.expires_at=tr.now()-timedelta(seconds=1);db.commit()
    assert client.get("/formation/confirmation-etat").json()=={"confirmed":False}
    assert client.post(f"/formation/{s.id}/archiver",data={},follow_redirects=False).status_code==403

@pytest.mark.parametrize("n",[30,100])
def test_admin_directory_paging(client,db,ctx,n):
    admin=ctx["user"]
    login(client,db,admin)
    for i in range(n):
        tr.create_space(db,admin.id,f"UX session {i:03d}","group",options=tr.parameters(years=[2026],draft=True))
    db.commit()
    first=client.get("/formation?recherche=UX+session&etat=brouillon")
    last=client.get(f"/formation?recherche=UX+session&etat=brouillon&page={(n+19)//20}")
    assert first.status_code==last.status_code==200
    assert f"{n} session(s)" in first.text and f"{n} session(s)" in last.text
    assert first.text.count("vue=session&amp;session_id=")==20
    assert "UX session 000" not in first.text and "UX session 000" in last.text
    assert "UX session %03d"%(n-1) in first.text

def test_role_navigation_and_private_session(client,db,ctx,monkeypatch):
    admin=ctx["user"]
    teacher=create_user(db,"uxteacher@example.test","test-secret",roles=())
    learner=create_user(db,"uxlearner@example.test","test-secret",roles=())
    s=tr.create_space(db,admin.id,"Parcours privé","group",trainer_id=teacher.id)
    tr.enroll(db,admin.id,s.id,learner.id)
    tr.create_space(db,admin.id,"Autre parcours confidentiel","group")
    tr.grant_delegation(db,admin.id,teacher.id)
    db.commit()
    login(client,db,teacher)
    r=client.get("/lms")
    assert r.status_code==200 and "Catalogue pédagogique" in r.text and "Autre parcours confidentiel" not in r.text
    assert client.get("/formation?vue=habilitations").status_code==403
    assert client.get("/formation/confirmation-etat").status_code==403
    login(client,db,learner)
    r=client.get("/lms")
    assert r.status_code==200 and "Parcours privé" in r.text and "Autre parcours confidentiel" not in r.text
    assert "Nouvelle session" not in r.text and "Habilitations</a>" not in r.text
    assert client.get("/formation?vue=creer").status_code==403
    monkeypatch.setenv("LACOMPTA_ENV","demo")
    monkeypatch.setenv("DEMO_INSTANCE_ID","lacompta-demo")
    r=client.get("/",follow_redirects=False)
    assert r.status_code==303 and r.headers["location"]=="/lms"
