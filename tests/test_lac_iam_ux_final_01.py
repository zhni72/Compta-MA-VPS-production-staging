"""Recette ciblée de l'espace personnel; aucune donnée métier réelle."""
import pytest
from app.core.config import settings
from app.models import UserTotp, RecoveryCode
from app.services import totp
import re
from test_lac_iam_rbac_manual_01 import sample, login, web_post, csrf

@pytest.mark.parametrize("role", ["ADMIN", "EXPERT_COMPTABLE", "COMPTABLE", "COMMERCIAL", "CAISSIER", "LECTEUR"])
def test_menu_personnel_et_profil(sample, role):
    client, a, b, users, password = sample
    login(client, users[role], password)
    page = client.get("/mon-compte")
    assert page.status_code == 200
    assert "no-store" in page.headers.get("cache-control", "")
    assert f"> {users[role].email}</p>" in page.text
    assert all(f"> {u.email}</p>" not in page.text for r,u in users.items() if r != role)
    assert 'id="personal-menu"' in page.text
    for url in ("/mon-compte", "/mot-de-passe-oublie", "/mfa/enroler", "/mfa/codes", "/sessions"):
        assert f'href="{url}"' in page.text
    assert 'method="post" action="/deconnexion"' in page.text
    assert 'name="csrf_token"' in page.text
    assert client.get("/sessions").status_code == 200
    assert client.get("/mot-de-passe-oublie").status_code == 200
    assert web_post(client,"/deconnexion").status_code == 303
    assert client.get("/mon-compte", follow_redirects=False).status_code == 303


def test_enrolement_sans_rappel_et_recuperation_volontaire(db, sample, monkeypatch):
    client,a,b,users,password=sample
    reader=users["LECTEUR"]
    monkeypatch.setattr(settings,"mfa_required_all",True)
    login(client,reader,password)
    assert client.get("/mon-compte",follow_redirects=False).headers["location"] == "/mfa/enroler"
    page=client.get("/mfa/enroler")
    assert page.status_code==200 and 'id="personal-menu"' not in page.text
    assert "Codes de secours (optionnel)" not in page.text
    secret=totp.decrypt_secret(db.get(UserTotp,reader.id).secret_encrypted)
    counter=totp.current_counter()
    result=web_post(client,"/mfa/enroler/confirmer",{"code":totp.code_at(secret,counter)})
    assert result.status_code==303
    page=client.get(result.headers["location"])
    assert "Votre double authentification a été activée avec succès." in page.text
    assert "Pensez à générer" not in page.text
    assert db.query(RecoveryCode).filter_by(user_id=reader.id).count()==0
    page=client.get("/mfa/enroler")
    assert "Second facteur actif" in page.text
    assert 'action="/mfa/codes/renouveler"' not in page.text
    assert "Aucun code de secours actif" not in page.text
    page=client.get("/mfa/codes")
    assert 'action="/mfa/codes/renouveler"' in page.text
    assert 'name="password"' in page.text and 'name="code"' in page.text
    assert 'action="/mfa/desactiver"' not in page.text
    monkeypatch.setattr(totp,"current_counter",lambda now=None: counter+1)
    result=client.post("/mfa/codes/renouveler",data={"password":password,"code":totp.code_at(secret,counter+1)},headers=csrf(client),follow_redirects=False)
    assert result.status_code==200
    assert "no-store" in result.headers["cache-control"]
    codes=re.findall(r'<td class="code">([^<]+)</td>',result.text)
    assert len(codes)==len(set(codes))==10
    page=client.get("/mfa/codes")
    assert all(code not in page.text for code in codes)
    assert db.query(RecoveryCode).filter_by(user_id=reader.id).count()==10
    assert client.get("/parametres/utilisateurs",follow_redirects=False).status_code==403
    assert web_post(client,"/deconnexion").status_code==303
    login(client,reader,password)
    page=client.get("/mfa/verifier")
    assert "Autre méthode de connexion" in page.text
    assert 'href="/mfa/recuperation?' in page.text
