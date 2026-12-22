"""Differential UX / branding evidence on isolated data only."""
from io import BytesIO
import secrets
import pytest
from PIL import Image
from sqlalchemy import select
from app.core.config import settings
from app.db.seed import create_user
from app.models import UserTotp, AuditLog, Company
from app.models.workspace import OrganizationLogo, CompanyLogo
from app.services import branding, professional as pro, workspace_admin as ws, training as tr, sessions, totp
from app.web.deps import SESSION_COOKIE, COMPANY_COOKIE


def signed_in(db, client, user):
    if db.get(UserTotp, user.id) is None:
        secret=totp.generate_secret()
        db.add(UserTotp(user_id=user.id, secret_encrypted=totp.encrypt_secret(secret), enabled=True, last_counter=-1))
    db.commit()
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, sessions.create_session(db,user,mfa_passed=True))


def png():
    out=BytesIO(); Image.new('RGBA',(30,20),(15,115,110,255)).save(out,'PNG');return out.getvalue()


def test_identity_survives_403_without_dossier(db,client,ctx):
    u=create_user(db,'ux-no-company@example.test',secrets.token_urlsafe(24),full_name='Identité UX',roles=('LECTEUR',))
    signed_in(db,client,u)
    r=client.get('/tiers',follow_redirects=False)
    assert r.status_code==403 and 'Aucun dossier comptable ne vous est accessible' in r.text
    assert 'Identité UX' in r.text and 'id="personal-menu"' in r.text
    assert 'id="nav-commerce"' not in r.text and 'id="global-company"' not in r.text
    assert 'symbole-lacompta.png' in r.text
    assert 'no-store' in r.headers['cache-control']
    client.cookies.clear()
    assert client.get('/tiers',follow_redirects=False).status_code==303


def test_switcher_filtered_and_authorized(db,client,ctx):
    actor=ctx['user']; org=pro.create_organization(db,actor.id,'Cabinet UX','cabinet')
    a=pro.create_dossier(db,actor.id,org.id,'Client UX A',[2026],'mensuel')
    b=pro.create_dossier(db,actor.id,org.id,'Client UX B',[2026],'mensuel')
    u=create_user(db,'ux-switch@example.test',secrets.token_urlsafe(24),roles=('LECTEUR',))
    ws.set_membership(db,actor.id,org.id,u.id,active=True)
    ws.replace_company_roles(db,actor.id,org.id,a.id,u.id,['LECTEUR'])
    signed_in(db,client,u)
    r=client.get('/');assert r.status_code==200 and 'Client UX A' in r.text and 'Client UX B' not in r.text
    assert 'id="global-company"' in r.text
    r=client.post('/workspace/dossier',data={'company_id':b.id,'destination':'dashboard'},follow_redirects=False)
    assert r.status_code==403 and 'Ce dossier ne fait pas partie de vos accès' in r.text
    r=client.post('/workspace/dossier',data={'company_id':a.id,'destination':'dashboard'},follow_redirects=False)
    assert r.status_code==303 and r.headers['location']=='/'


def test_branding_scoped_upload_download_and_removal(db,client,ctx):
    actor=ctx['user'];org=pro.create_organization(db,actor.id,'Cabinet marque','cabinet')
    a=pro.create_dossier(db,actor.id,org.id,'Société marque',[2026],'mensuel')
    other=pro.create_organization(db,actor.id,'Autre organisation','enterprise')
    manager=create_user(db,'ux-manager@example.test',secrets.token_urlsafe(24),roles=('LECTEUR',))
    ws.set_membership(db,actor.id,org.id,manager.id,active=True,org_admin=True)
    signed_in(db,client,manager)
    for kind,i,cls in [('organization',org.id,OrganizationLogo),('company',a.id,CompanyLogo)]:
        endpoint=f'/branding/{kind}/{i}'
        r=client.post(endpoint,files={'logo':('logo.png',png(),'image/png')},follow_redirects=False)
        assert r.status_code==303 and db.get(cls,i) is not None
        r=client.get(endpoint+'.png');assert r.status_code==200 and r.headers['content-type']=='image/png' and 'no-store' in r.headers['cache-control']
    assert client.post(f'/branding/organization/{other.id}',files={'logo':('logo.png',png(),'image/png')},follow_redirects=False).status_code==403
    assert client.get(f'/branding/organization/{other.id}.png').status_code==404
    assert client.post(f'/branding/company/{a.id}',files={'logo':('bad.svg',b'<svg/>','image/svg+xml')},follow_redirects=False).status_code==303
    assert db.get(CompanyLogo,a.id) is not None
    assert client.post(f'/branding/company/{a.id}',data={'remove':'true'},follow_redirects=False).status_code==303
    assert db.get(CompanyLogo,a.id) is None
    assert db.get(OrganizationLogo,org.id) is not None
    assert db.scalar(select(AuditLog.id).where(AuditLog.action=='BRANDING_UPDATED').limit(1)) is not None
    # Unrelated account cannot read the organization's image even if the identifier is known.
    stranger=create_user(db,'ux-stranger@example.test',secrets.token_urlsafe(24),roles=('LECTEUR',))
    signed_in(db,client,stranger)
    assert client.get(f'/branding/organization/{org.id}.png').status_code==404


def test_sanitize_logo_strips_source_and_rejects_bad_images():
    for raw in (b'', b'<svg/>', b'x'*(branding.MAX_BYTES+1)):
        with pytest.raises(branding.LogoInvalid): branding.sanitize(raw)
    with Image.open(BytesIO(branding.sanitize(png()))) as im:
        assert im.format=='PNG' and im.size==(30,20) and not im.info


def test_archived_training_counter_zero(db,client,ctx):
    admin=ctx['user']; group=tr.create_space(db,admin.id,'Groupe UX archive','group',options=tr.parameters(draft=False))
    learner=create_user(db,'ux-learner@example.test',secrets.token_urlsafe(24),roles=('LECTEUR',))
    tr.enroll(db,admin.id,group.id,learner.id,'learner')
    tr.archive(db,admin.id,group.id)
    signed_in(db,client,admin)
    r=client.get(f'/formation?vue=session&session_id={group.id}')
    assert r.status_code==200 and 'Stagiaires avec accès actif : 0' in r.text


def test_workspace_search_is_platform_only(db,client,ctx):
    actor=ctx['user'];org=pro.create_organization(db,actor.id,'Cabinet recherche','cabinet')
    manager=create_user(db,'ux-search@example.test',secrets.token_urlsafe(24),full_name='Responsable UX',roles=('LECTEUR',))
    ws.set_membership(db,actor.id,org.id,manager.id,active=True,org_admin=True)
    signed_in(db,client,actor)
    r=client.get('/parametres/espaces');assert r.status_code==200 and 'data-select-filter' in r.text and 'Responsable UX' in r.text
    signed_in(db,client,manager)
    r=client.get('/parametres/espaces');assert r.status_code==200 and 'data-select-filter' not in r.text
    assert 'Responsable fiduciaire' in r.text
