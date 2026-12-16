"""Differential IAM/UX qualification, intentionally independent of the CGNC CSV.
All identities, dossiers and sessions in this suite are isolated test fixtures.
"""
from datetime import datetime, timedelta, timezone, date
import secrets
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from app.core.config import settings
from app.core.security import decode_token
from app.core.workspace_policy import accessible_company_ids, effective_roles
from app.db import seed
from app.db.session import get_db
from app.main import app
from app.models import User, UserTotp, UserSession, AuditLog, EmailOutbox, Entry
from app.models.workspace import PlatformAdminAssignment
from app.models.training import TrainingMember
from app.services import sessions, totp, professional as pro, workspace_admin as ws, training as tr
from app.services.identity_display import identity_display, account_state
from app.web.deps import SESSION_COOKIE, COMPANY_COOKIE, csrf_token_for_jti


@pytest.fixture
def isolated(db, monkeypatch):
    monkeypatch.setattr(settings, 'environment', 'test')
    monkeypatch.setattr(settings, 'secret_key', secrets.token_urlsafe(48))
    monkeypatch.setattr(settings, 'mail_simulation', True)
    monkeypatch.setattr(settings, 'mfa_required_all', True)
    monkeypatch.setattr(settings, 'mfa_required_privileged', True)
    monkeypatch.setenv('LACOMPTA_ENV', 'demo')
    monkeypatch.setenv('DEMO_INSTANCE_ID', 'lacompta-demo')
    seed.seed_roles(db)
    seed.seed_vat_rates(db)
    company = seed.create_company(db, 'Dossier historique fictif LR', 2026)
    pwd = secrets.token_urlsafe(24)
    admin = seed.create_user(db, 'admin-lr@example.test', pwd, roles=('ADMIN',), company=company, is_superadmin=True)
    def person(name, roles=('LECTEUR',), dossier=None):
        u = seed.create_user(db, name+'@example.test', secrets.token_urlsafe(24), full_name=name, roles=roles, company=dossier)
        secret = totp.generate_secret()
        db.add(UserTotp(user_id=u.id, secret_encrypted=totp.encrypt_secret(secret), enabled=True, last_counter=-1))
        db.commit()
        return u, secret
    secret=totp.generate_secret()
    db.add(UserTotp(user_id=admin.id, secret_encrypted=totp.encrypt_secret(secret), enabled=True, last_counter=-1));db.commit()
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as c:
            def login(u):
                c.cookies.clear()
                token=sessions.create_session(db,u,mfa_passed=True)
                c.cookies.set(SESSION_COOKIE,token)
                return {'X-CSRF-Token':csrf_token_for_jti(decode_token(token)['jti'])}
            h=login(admin)
            yield c, admin, company, person, login, h, pwd, secret
    finally:
        app.dependency_overrides.clear()


def proof(pwd, secret):
    return {'reauth_password':pwd,'reauth_code':totp.code_at(secret,totp.current_counter())}


def test_professional_home_and_no_accounting(db, isolated):
    c, admin, company, person, login, _, _, _=isolated
    manager,_=person('manager-lr')
    org=pro.create_organization(db,admin.id,'Cabinet LR','cabinet')
    other=pro.create_organization(db,admin.id,'Autre cabinet confidentiel','cabinet')
    ws.set_membership(db,admin.id,org.id,manager.id,active=True,org_admin=True)
    dossier=pro.create_dossier(db,manager.id,org.id,'Client B LR',[2026],'mensuel')
    old=pro.create_dossier(db,manager.id,org.id,'Client A LR',[2026],'mensuel');old.is_active=False
    db.commit();login(manager)
    page=c.get('/',follow_redirects=False)
    assert page.status_code==200 and 'Tableau de bord professionnel' in page.text and 'Cabinet LR' in page.text and other.name not in page.text
    assert 'aria-current="page"' in page.text
    assert c.get('/parametres/espaces').status_code==200
    assert c.get('/etats/balance').status_code==403
    assert c.get('/parametres/utilisateurs').status_code==403
    assert not accessible_company_ids(db,manager.id)
    assert identity_display(db,manager)['functions']==['Responsable fiduciaire']
    assert 'Aucun droit comptable direct' in c.get('/mon-compte').text
    assert 'Aucun rôle comptable attribué' in c.get('/parametres/espaces').text
    assert not effective_roles(db,manager.id,dossier.id)


def test_pedagogy_home_and_archive_labels(db, isolated):
    c,admin,company,person,login,_,_,_=isolated
    learner,_=person('learner-lr');trainer,_=person('trainer-lr');other,_=person('outsider-lr')
    group=tr.create_space(db,admin.id,'Groupe LR','group')
    tr.enroll(db,admin.id,group.id,learner.id,'learner');tr.enroll(db,admin.id,group.id,trainer.id,'trainer')
    child=tr.distribute_case(db,trainer.id,group.id,learner.id,'Cas LR')
    tr.enroll(db,admin.id,group.id,other.id,'learner');tr.revoke(db,admin.id,group.id,other.id)
    db.commit();login(learner)
    page=c.get('/',follow_redirects=False);assert page.status_code==200 and 'Tableau de bord pédagogique' in page.text
    assert 'Stagiaire' in c.get('/mon-compte').text and 'Comptabilité pédagogique' in c.get('/mon-compte').text
    assert c.get('/formation/'+str(child.id)).status_code==200
    c.cookies.set(COMPANY_COOKIE,str(child.company_id));assert 'Situation financière' in c.get('/').text
    assert c.get('/parametres/espaces').status_code==403
    assert effective_roles(db,learner.id,child.company_id)=={'COMPTABLE'}
    assert effective_roles(db,trainer.id,child.company_id)=={'LECTEUR'}
    login(trainer);assert 'Formateur' in c.get('/mon-compte').text and 'Lecture comptable pédagogique' in c.get('/mon-compte').text
    assert c.get('/ecritures/nouvelle').status_code==403
    tr.archive(db,admin.id,group.id);db.commit()
    assert tr.etats(db,group,db.get(TrainingMember,(group.id,learner.id)))['droit_label']=='Accès fermé — formation archivée'
    assert tr.etats(db,group,db.get(TrainingMember,(group.id,other.id)))['droit_label']=='Accès révoqué'
    assert 'groupe parent' in tr.etats(db,child,db.get(TrainingMember,(child.id,learner.id)))['droit_label']
    assert not accessible_company_ids(db,learner.id)
    login(learner);assert c.get('/formation/'+str(child.id)).status_code==403
    login(other);assert 'Utilisateur sans affectation active' in c.get('/mon-compte').text
    assert c.get('/etats/balance').status_code==403


def test_admin_display_and_session_read_is_not_revocation(db, isolated):
    c,admin,company,person,login,h,pwd,secret=isolated
    target,_=person('reader-lr',dossier=company)
    tok=sessions.create_session(db,target,mfa_passed=True)
    jti=decode_token(tok)['jti']
    page=c.get('/parametres/utilisateurs');assert page.status_code==200 and 'Consulter les sessions' in page.text and 'E-mail : Non vérifié' in page.text
    get=c.get(f'/parametres/utilisateurs/{target.id}/sessions')
    assert get.status_code==200 and 'Sessions du compte' in get.text and jti not in get.text and tok not in get.text
    db.refresh(db.get(UserSession,jti));assert db.get(UserSession,jti).revoked_at is None
    url=f'/parametres/utilisateurs/{target.id}/revoquer-sessions'
    assert c.post(url,headers=h,follow_redirects=False).status_code==403
    assert db.get(UserSession,jti).revoked_at is None
    assert c.post(url,data=proof(pwd,secret),headers=h,follow_redirects=False).status_code==303
    db.refresh(db.get(UserSession,jti));assert db.get(UserSession,jti).revoked_at is not None
    assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action=='SESSIONS_REVOKED_BY_ADMIN',AuditLog.entity_id==target.id))==1
    assert c.post(url,data=proof(pwd,secret),headers=h,follow_redirects=False).status_code==403


@pytest.mark.parametrize('state,finite', [('suspendu',True),('expire',True),('revoque',True),('actif',False),('actif',True),('natural_expiry',True)])
def test_extension_state_is_not_activation(db,isolated,state,finite):
    c,admin,company,person,login,h,pwd,secret=isolated
    target,_=person('target-lr')
    now=datetime.now(timezone.utc).replace(tzinfo=None)
    target.status='actif' if state=='natural_expiry' else state
    target.expires_at=(now+timedelta(days=-1 if state=='natural_expiry' else 10)) if finite else None
    db.commit();before=(target.status,target.expires_at)
    r=c.post(f'/parametres/utilisateurs/{target.id}/prolonger',data={**proof(pwd,secret),'jours':'30'},headers=h,follow_redirects=False);assert r.status_code==303
    db.refresh(target)
    if state=='actif' and finite:
        assert target.status=='actif' and target.expires_at==before[1]+timedelta(days=30)
    else:
        assert (target.status,target.expires_at)==before
        assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action=='ACCOUNT_EXTENDED',AuditLog.entity_id==target.id))==0


@pytest.mark.parametrize('state,expired,expected',[('suspendu',False,'actif'),('suspendu',True,'suspendu'),('revoque',False,'revoque'),('expire',False,'expire')])
def test_activation_explicit_and_eligible(db,isolated,state,expired,expected):
    c,admin,company,person,login,h,pwd,secret=isolated
    target,_=person('target-lr');target.status=state
    target.expires_at=datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(days=-1 if expired else 10)
    db.commit();before=target.expires_at
    assert c.post(f'/parametres/utilisateurs/{target.id}/activer',data=proof(pwd,secret),headers=h,follow_redirects=False).status_code==303
    db.refresh(target);assert target.status==expected and target.expires_at==before


def test_explicit_deadline_and_platform_guard(db,isolated):
    c,admin,company,person,login,h,pwd,secret=isolated
    target,_=person('target-lr');assert target.expires_at is None
    deadline=(datetime.now(timezone.utc).date()+timedelta(days=30)).isoformat()
    assert c.post(f'/parametres/utilisateurs/{target.id}/echeance',headers=h,data={**proof(pwd,secret),'echeance':deadline},follow_redirects=False).status_code==303
    db.refresh(target);assert target.status=='actif' and target.expires_at.date().isoformat()==deadline


def test_deadline_platform_target_refused(db,isolated):
    c,admin,company,person,login,h,pwd,secret=isolated
    target,_=person('admin-backup-lr');db.add(PlatformAdminAssignment(user_id=target.id));db.commit()
    deadline=(datetime.now(timezone.utc).date()+timedelta(days=30)).isoformat()
    assert c.post(f'/parametres/utilisateurs/{target.id}/echeance',headers=h,data={**proof(pwd,secret),'echeance':deadline},follow_redirects=False).status_code==303
    db.refresh(target);assert target.expires_at is None and target.status=='actif'


def test_unauthorized_actor_and_csrf(db,isolated):
    c,admin,company,person,login,h,pwd,secret=isolated
    target,_=person('target-lr'); url=f'/parametres/utilisateurs/{target.id}/suspendre'
    assert c.post(url,data=proof(pwd,secret),follow_redirects=False).status_code==403
    assert target.status=='actif'
    reader,sec=person('other-lr',dossier=company);h=login(reader)
    assert c.get(f'/parametres/utilisateurs/{target.id}/sessions').status_code==403
    assert c.post(url,data={'reauth_password':'incorrect','reauth_code':totp.code_at(sec,totp.current_counter())},headers=h,follow_redirects=False).status_code==403
    db.refresh(target);assert target.status=='actif'


def test_suspension_atomic_and_audited(db,isolated):
    c,admin,company,person,login,h,pwd,secret=isolated
    target,_=person('target-lr');token=sessions.create_session(db,target,mfa_passed=True);jti=decode_token(token)['jti']
    assert c.post(f'/parametres/utilisateurs/{target.id}/suspendre',data=proof(pwd,secret),headers=h,follow_redirects=False).status_code==303
    db.refresh(target);assert target.status=='suspendu'
    assert db.get(UserSession,jti).revoked_at is not None
    assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action=='ACCOUNT_SUSPENDED',AuditLog.entity_id==target.id))==1
    assert db.scalar(select(func.count(EmailOutbox.id)).where(EmailOutbox.to_email==target.email))==1


def test_dashboard_period_and_count_are_label_only(db,isolated):
    c,admin,company,person,login,h,pwd,secret=isolated
    page=c.get('/');assert page.status_code==200
    assert 'Consulté le' in page.text and 'Du 01/01/2026 au 31/12/2026' in page.text
    assert 'Solde comptable des comptes 342' in page.text
    assert 'Factures non réglées — achats et ventes, tous exercices (0)' in page.text
    assert db.scalar(select(func.count(Entry.id)))==0


def test_natural_expiration_display(db,isolated):
    c,admin,company,person,login,h,pwd,secret=isolated
    target,_=person('expired-lr');target.expires_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(minutes=1);db.commit()
    assert account_state(target)=='expire' and target.status=='actif'
    assert not accessible_company_ids(db,target.id)
    page=c.get('/parametres/utilisateurs');assert page.status_code==200 and 'Aucun accès actif — Expiré' in page.text


def test_training_cycle_http_and_foreign_denial(db,isolated):
    from app.models.training import TrainingTask, TrainingSubmission
    c,admin,company,person,login,h,pwd,secret=isolated
    trainer,_=person('trainer-cycle');learner,_=person('learner-cycle');other,_=person('other-cycle')
    group=tr.create_space(db,admin.id,'Cycle LR','group')
    tr.enroll(db,admin.id,group.id,trainer.id,'trainer');tr.enroll(db,admin.id,group.id,learner.id,'learner')
    child=tr.distribute_case(db,trainer.id,group.id,learner.id,'Cycle individuel LR')
    db.commit();path=f'/formation/{child.id}/devoirs'
    h=login(trainer)
    assert c.post(path,headers=h,data={'title':'Devoir de recette','instructions':'Réponse fictive uniquement'},follow_redirects=False).status_code==303
    task=db.scalar(select(TrainingTask).where(TrainingTask.space_id==child.id))
    assert task and task.created_by==trainer.id
    h=login(other);assert c.post(f'{path}/{task.id}/remise',headers=h,data={'answer':'interdit'},follow_redirects=False).status_code==403
    h=login(learner);assert c.post(f'{path}/{task.id}/remise',headers=h,data={'answer':'Réponse de qualification'},follow_redirects=False).status_code==303
    assert c.post(f'{path}/{task.id}/remises/{learner.id}/evaluation',headers=h,data={'score':20,'feedback':'auto'},follow_redirects=False).status_code==403
    h=login(trainer);assert c.post(f'{path}/{task.id}/remises/{learner.id}/evaluation',headers=h,data={'score':16,'feedback':'Résultat fictif'},follow_redirects=False).status_code==303
    h=login(learner);assert 'Résultat fictif' in c.get(f'/formation/{child.id}').text
    sub=db.get(TrainingSubmission,(task.id,learner.id));assert sub.score==16 and sub.reviewed_by==trainer.id
    assert db.scalar(select(func.count(Entry.id)))==0


def test_real_post_with_csrf_refused_reader_and_foreign_folder(db,isolated):
    c,admin,company,person,login,h,pwd,secret=isolated
    reader,_=person('reader-post',dossier=company);outside,_=person('outside-post',roles=('COMPTABLE',))
    data={'entry_date':'2026-04-01','label':'Doit être refusé','journal_code':'OD','account_number':['5141','7111'],'debit':['100','0'],'credit':['0','100']}
    for actor in (reader,outside):
        h=login(actor)
        c.cookies.set(COMPANY_COOKIE,str(company.id))
        assert c.post('/ecritures/nouvelle',data=data,headers=h,follow_redirects=False).status_code==403
    assert db.scalar(select(func.count(Entry.id)))==0


def test_changed_admin_and_home_templates_responsive(db,isolated):
    """Only the changed components, real HTML, browser offline, no external URLs."""
    import base64, os, re, shutil
    from pathlib import Path
    from playwright.sync_api import sync_playwright
    c,admin,company,person,login,h,pwd,secret=isolated
    manager,_=person('manager-responsive');manager.full_name='Responsable de fiduciaire — identité professionnelle longue'
    org=pro.create_organization(db,admin.id,'Cabinet de qualification responsive', 'cabinet')
    ws.set_membership(db,admin.id,org.id,manager.id,active=True,org_admin=True)
    pro.create_dossier(db,manager.id,org.id,'Client fictif à dénomination longue',[2026],'mensuel');db.commit()
    pages={'admin':c.get('/parametres/utilisateurs').text,'profile':c.get('/mon-compte').text,'sessions':c.get(f'/parametres/utilisateurs/{manager.id}/sessions').text}
    login(manager);pages['home']=c.get('/').text;pages['org']=c.get('/parametres/espaces').text
    static=Path(__file__).resolve().parents[1]/'app/web/static'
    def inline(html):
        html=re.sub(r'<link[^>]+href="/static/([^"?]+\.css)"[^>]*>',lambda m:'<style>'+ (static/m[1]).read_text(encoding='utf-8')+'</style>',html)
        html=re.sub(r'<script[^>]+src="/static/([^"?]+\.js)"[^>]*></script>',lambda m:'<script>'+ (static/m[1]).read_text(encoding='utf-8')+'</script>',html)
        return re.sub(r'src="/static/([^"?]+\.png)"',lambda m:'src="data:image/png;base64,'+base64.b64encode((static/m[1]).read_bytes()).decode()+'"' if (static/m[1]).is_file() else 'src=""',html)
    chrome=os.environ.get('LAC_FQ01_CHROMIUM') or shutil.which('chromium') or shutil.which('chrome')
    if not chrome and os.name=='nt':
        for directory in (os.environ.get('PROGRAMFILES'),os.environ.get('PROGRAMFILES(X86)'),os.environ.get('LOCALAPPDATA')):
            if directory:
                p=Path(directory)/'Google/Chrome/Application/chrome.exe'
                if p.is_file():chrome=str(p);break
    assert chrome, 'Chromium/Chrome required for the differential visual gate'
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=chrome,headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
        context=browser.new_context(offline=True);page=context.new_page()
        try:
            for width in (320,390,820,1440):
                page.set_viewport_size({'width':width,'height':900})
                for name,html in pages.items():
                    page.goto('about:blank');page.set_content(inline(html),wait_until='load')
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2'),(name,width,'global overflow')
                    if name=='admin':
                        assert not page.locator('input[name="reauth_code"]').first.is_visible()
                        manage=page.get_by_text('Gérer le compte',exact=True).first;manage.click()
                        page.get_by_text('Suspendre le compte',exact=True).first.click()
                        assert page.locator('input[name="reauth_code"]').first.is_visible()
                        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2'),(name,width,'open action overflow')
                    if name=='org':
                        page.locator('.org-details > summary').first.click()
                        page.get_by_text(re.compile('^Dossiers comptables —')).first.click()
                        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2'),(name,width,'open details overflow')
                    print('LR_VIEWPORT',name,width,'PASS',flush=True)
        finally:context.close();browser.close()
