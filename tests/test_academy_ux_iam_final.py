"""Finalisation UX : projection autorisée, auth DEMO et conservation des routes."""
from pathlib import Path
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from app.core.config import settings
from app.db.seed import create_user
from app.models.training import TrainingSpace, TrainingMember
from app.services import training as tr, totp
from app.models import UserTotp
from app.services.sessions import create_session
from app.web.deps import SESSION_COOKIE
from app.web.training import academy_learner_directory

def test_demo_auth_contract():
    env=Environment(loader=FileSystemLoader("app/web/templates"), autoescape=select_autoescape())
    context=dict(is_demo=True, app_name="Compta MA", csrf_token="test-csrf", next_url="/lms", msg="", level="error")
    login=env.get_template("login.html").render(**context)
    mfa=env.get_template("mfa_verifier.html").render(**context)
    assert "Connexion à votre espace" in login and 'src="/static/js/academy-auth.js"' in login
    assert 'action="/connexion"' in login and 'autocomplete="current-password"' in login
    assert 'action="/mfa/verifier"' in mfa and 'autocomplete="one-time-code"' in mfa
    assert 'action="/deconnexion"' in mfa and 'pattern="[0-9 ]{6,9}"' in mfa
    assert all('name="csrf_token" value="test-csrf"' in t and 'name="next" value="/lms"' in t for t in (login,mfa))
    context["is_demo"]=False
    assert "academy-auth.css" not in env.get_template("login.html").render(**context)
    assert "academy-auth.css" not in env.get_template("mfa_verifier.html").render(**context)

def test_grouped_path_and_isolation(client,db,ctx,monkeypatch):
    monkeypatch.setattr(settings,"environment","test")
    admin=ctx["user"]
    learner=create_user(db,"final-learner@example.test","test-secret",roles=())
    other=create_user(db,"final-other@example.test","test-secret",roles=())
    group=tr.create_space(db,admin.id,"Parcours collectif","group")
    tr.enroll(db,admin.id,group.id,learner.id)
    tr.enroll(db,admin.id,group.id,other.id)
    db.commit()
    own=db.scalar(select(TrainingSpace).where(TrainingSpace.parent_group_id==group.id,TrainingSpace.owner_id==learner.id))
    foreign=db.scalar(select(TrainingSpace).where(TrainingSpace.parent_group_id==group.id,TrainingSpace.owner_id==other.id))
    rows,total,linked=academy_learner_directory(db,learner.id)
    assert total==1 and [s.id for s in rows]==[group.id]
    assert [s.id for s in linked[group.id]]==[own.id]
    assert academy_learner_directory(db,learner.id,search=f"FOR-{own.id:06d}")[1]==1
    assert academy_learner_directory(db,learner.id,search=f"FOR-{foreign.id:06d}")[1]==0
    assert academy_learner_directory(db,learner.id,page=2,per_page=1)[0]==[]
    db.add(UserTotp(user_id=learner.id,secret_encrypted=totp.encrypt_secret(totp.generate_secret()),
                    enabled=True,confirmed_at=tr.now(),last_counter=-1))
    db.commit()
    client.cookies.set(SESSION_COOKIE,create_session(db,learner,mfa_passed=True))
    for url in ("/lms","/formation",f"/formation/{group.id}"):
        resp=client.get(url)
        assert resp.status_code==200 and f"/formation/{own.id}" in resp.text
        assert f"/formation/{foreign.id}" not in resp.text
    assert client.get(f"/formation/{foreign.id}").status_code==403
    # A child without an independently visible parent must never create a link to it.
    parent_member=db.get(TrainingMember,(group.id,learner.id))
    parent_member.revoked=True;db.commit()
    rows,total,linked=academy_learner_directory(db,learner.id)
    assert all(s.id!=group.id for s in rows) and group.id not in linked
