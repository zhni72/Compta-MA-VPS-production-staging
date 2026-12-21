"""New controls for training parameters and a session-bound five-minute confirmation."""
from datetime import timedelta
import secrets
import pytest
from sqlalchemy import select, func
from app.models import FiscalYear, UserTotp, Company, User
from app.models.training import TrainingSpace, TrainingMember, TrainingAdminGrant
from app.services import training as tr, totp
from app.core.workspace_policy import effective_roles
from app.core.config import settings
from app.db.seed import create_user
from app.core.security import hash_password, decode_token
from app.services.sessions import create_session
from cryptography.fernet import Fernet

@pytest.fixture
def people(db,ctx,monkeypatch):
    monkeypatch.setattr(settings,'environment','test')
    monkeypatch.setattr(settings,'formation_days',30)
    monkeypatch.setattr(settings,'mfa_encryption_key',Fernet.generate_key().decode())
    monkeypatch.setattr(settings,'mfa_required_privileged',True)
    admin=ctx['user']; password=secrets.token_urlsafe(32)
    admin.password_hash=hash_password(password)
    factor=totp.generate_secret()
    db.add(UserTotp(user_id=admin.id,secret_encrypted=totp.encrypt_secret(factor),enabled=True,last_counter=-1))
    a,b,trainer=[create_user(db,f'final-{i}@example.test',secrets.token_urlsafe(32),roles=('LECTEUR',)) for i in range(3)]
    db.commit()
    return admin,a,b,trainer,password,factor


def test_parameters_capacity_draft_and_parent(db,people):
    admin,a,b,trainer,*_=people
    options=tr.parameters(days=45,years=[2026],max_learners=1,description='Description',objectives='Objectifs',draft=True)
    s=tr.create_space(db,admin.id,'Groupe final','group',trainer_id=trainer.id,options=options)
    assert s.ends_at-s.starts_at==timedelta(days=45)
    assert s.description=='Description' and s.objectives=='Objectifs' and s.draft
    assert s.responsible_trainer_id==trainer.id
    assert set(db.scalars(select(FiscalYear.year).where(FiscalYear.company_id==s.company_id)))=={2026}
    tr.enroll(db,admin.id,s.id,a.id,'learner')
    with pytest.raises(tr.TrainingDenied):tr.enroll(db,admin.id,s.id,b.id,'learner')
    assert not effective_roles(db,a.id,s.company_id)
    assert not effective_roles(db,trainer.id,s.company_id)
    tr.activate(db,admin.id,s.id)
    assert effective_roles(db,a.id,s.company_id)=={'LECTEUR'}
    assert effective_roles(db,trainer.id,s.company_id)=={'LECTEUR'}
    child=tr.distribute_case(db,trainer.id,s.id,a.id,'Cas privé')
    assert effective_roles(db,a.id,child.company_id)=={'COMPTABLE'}
    assert child.ends_at==s.ends_at
    assert set(db.scalars(select(FiscalYear.year).where(FiscalYear.company_id==child.company_id)))=={2026}
    assert not effective_roles(db,b.id,child.company_id)
    tr.revoke(db,admin.id,s.id,a.id)
    assert not effective_roles(db,a.id,child.company_id)
    tr.enroll(db,admin.id,s.id,b.id,'learner')
    tr.update_content(db,admin.id,s.id,'Nouveau texte','Objectifs')
    assert s.description=='Nouveau texte'


def test_dates_and_invalid_parameters(db,people):
    admin,a,b,trainer,*_=people
    future=(tr.now()+timedelta(days=5)).date().isoformat()
    end=(tr.now()+timedelta(days=12)).date().isoformat()
    opts=tr.parameters(starts_on=future,ends_on=end,years=[2025])
    s=tr.create_space(db,admin.id,'Futur','individual',a.id,options=opts)
    assert tr.status(s)=='Planifié'
    assert s.ends_at-s.starts_at==timedelta(days=8)
    assert not effective_roles(db,a.id,s.company_id)
    for kw in ({'days':0},{'days':366},{'years':[2027]},{'max_learners':0},{'starts_on':'invalid'},{'ends_on':'2000-01-01'}):
        with pytest.raises(tr.TrainingDenied):tr.parameters(**kw)
    with pytest.raises(tr.TrainingDenied):tr.create_space(db,admin.id,'Individu','individual',b.id,options=tr.parameters(max_learners=5))


def test_private_invitation_parameter_persistence(db,people,monkeypatch):
    import re
    from app.models import EmailOutbox
    from app.services import account_requests as iam
    admin,*_=people
    monkeypatch.setattr(settings,'public_base_url','https://demo.example.test')
    req=tr.issue_invitation(db,admin.id,'new-final@example.test','A','B','individual',space_name='Dossier final',individual_options={'days':42,'years':[2025],'description':'Exercice','draft':False})
    mail=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'invit-demande-{req.id}'))
    token=re.search(r'/invitation\?token=([A-Za-z0-9_-]+)',mail.body_text).group(1)
    _,user=iam.accepter_invitation(db,token,password_hash=hash_password(secrets.token_urlsafe(32)))
    s=db.scalar(select(TrainingSpace).where(TrainingSpace.owner_id==user.id))
    assert s.ends_at-s.starts_at==timedelta(days=42)
    assert s.description=='Exercice'
    assert set(db.scalars(select(FiscalYear.year).where(FiscalYear.company_id==s.company_id)))=={2025}
    assert effective_roles(db,user.id,s.company_id)=={'COMPTABLE'}


def test_http_confirmation_scope_and_expiry(db,people):
    from app.main import app
    from app.db.session import get_db
    from app.web.deps import csrf_token_for_jti
    from fastapi.testclient import TestClient
    admin,a,b,trainer,password,factor=people
    token=create_session(db,admin,mfa_passed=True); jti=decode_token(token)['jti']; hdr={'X-CSRF-Token':csrf_token_for_jti(jti)}
    app.dependency_overrides[get_db]=lambda:db
    try:
        with TestClient(app) as c:
            c.cookies.set('compta_session',token)
            assert c.get('/formation').status_code==200
            body={'name':'Groupe sans affectation','kind':'group','days':'30','draft':'true','years':'2026','max_learners':'2'}
            assert c.post('/formation/espaces',data=body,follow_redirects=False).status_code==403
            assert c.post('/formation/espaces',data=body,headers=hdr,follow_redirects=False).status_code==303
            s=db.scalar(select(TrainingSpace).where(TrainingSpace.name==body['name']))
            assert s.draft and s.max_learners==2
            assert 'FOR-' in c.get('/formation').text
            data={'target_id':a.id,'kind':'learner'}
            url=f'/formation/{s.id}/membres'
            assert c.post(url,data=data,headers=hdr,follow_redirects=False).status_code==303
            assert c.post(url,data={'target_id':trainer.id,'kind':'trainer'},headers=hdr,follow_redirects=False).status_code==403
            proof={'reauth_password':password,'reauth_code':totp.code_at(factor,totp.current_counter())}
            assert c.post('/formation/confirmation',data=proof,follow_redirects=False).status_code==403
            assert c.post('/formation/confirmation',data=proof,headers=hdr,follow_redirects=False).status_code==303
            assert c.post('/formation/confirmation',data=proof,headers=hdr,follow_redirects=False).status_code==403
            assert c.post(url,data={'target_id':trainer.id,'kind':'trainer'},headers=hdr,follow_redirects=False).status_code==303
            assert c.post(f'/formation/{s.id}/activer',headers=hdr,follow_redirects=False).status_code==303
            assert effective_roles(db,a.id,s.company_id)=={'LECTEUR'}
            dossier_a=db.scalar(select(TrainingSpace).where(TrainingSpace.parent_group_id==s.id,TrainingSpace.owner_id==a.id))
            assert dossier_a is not None and effective_roles(db,a.id,dossier_a.company_id)=={'COMPTABLE'}
            assert c.post(f'/parametres/espaces/{s.organization_id}/membres',data={'target_id':b.id,'active':'true'},headers=hdr,follow_redirects=False).status_code==422
            # A second session of the same administrator cannot borrow the grant.
            another=create_session(db,admin,mfa_passed=True); hdr2={'X-CSRF-Token':csrf_token_for_jti(decode_token(another)['jti'])}
            c.cookies.set('compta_session',another)
            assert c.post(url,data={'target_id':b.id,'kind':'trainer'},headers=hdr2,follow_redirects=False).status_code==403
            c.cookies.set('compta_session',token)
            db.get(TrainingAdminGrant,jti).expires_at=tr.now()-timedelta(seconds=1); db.commit()
            assert c.post(url,data={'target_id':b.id,'kind':'trainer'},headers=hdr,follow_redirects=False).status_code==403
            assert c.post(url,data={'target_id':b.id,'kind':'learner'},headers=hdr,follow_redirects=False).status_code==303
            assert c.post(f'/formation/{s.id}/contenu',data={'description':'Ordinaire','objectives':'Apprendre'},headers=hdr,follow_redirects=False).status_code==303

    finally:app.dependency_overrides.clear()


def test_complete_group_path(db,ctx,people,monkeypatch):
    """Real HTTP routes + existing IAM activation service, no actual SMTP."""
    import re
    from fastapi.testclient import TestClient
    from app.main import app
    from app.db.session import get_db
    from app.web.deps import csrf_token_for_jti
    from app.models import EmailOutbox, AccountRequest, Entry
    from app.services import account_requests as iam
    from app.core.workspace_policy import accessible_company_ids
    admin,a,b,trainer,password,factor=people
    monkeypatch.setattr(settings,'public_formation_enabled',False)
    monkeypatch.setattr(settings,'mail_simulation',True)
    # Sessions below are deliberately synthetic; browser login/MFA enrollment is tested separately.
    monkeypatch.setattr(settings,'mfa_required_privileged',False)
    monkeypatch.setattr(settings,'mfa_required_all',False)
    app.dependency_overrides[get_db]=lambda:db
    def switch(c,u):
        token=create_session(db,u,mfa_passed=True)
        c.cookies.set('compta_session',token)
        return {'X-CSRF-Token':csrf_token_for_jti(decode_token(token)['jti'])}
    def post(c,path,data,h,expected=303):
        assert c.post(path,data=data,headers=h,follow_redirects=False).status_code==expected, path
    try:
        with TestClient(app) as c:
            h=switch(c,admin)
            post(c,'/formation/espaces',{'name':'RECETTE FORMATION 2026','kind':'group','days':'30','years':'2026','max_learners':'2','draft':'true'},h)
            s=db.scalar(select(TrainingSpace).where(TrainingSpace.name=='RECETTE FORMATION 2026'))
            post(c,'/formation/confirmation',{'reauth_password':password,'reauth_code':totp.code_at(factor,totp.current_counter())},h)
            invited=[]
            for idx,kind in enumerate(('trainer','learner','learner')):
                address=f'complete-{idx}@example.test'
                post(c,'/formation/invitations',{'email':address,'first_name':'Recette','last_name':f'Test {idx}','kind':kind,'space_id':s.id},h)
                req=db.scalar(select(AccountRequest).where(AccountRequest.email==address))
                mail=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'invit-demande-{req.id}'))
                token=re.search(r'/invitation\?token=([A-Za-z0-9_-]+)',mail.body_text).group(1)
                _,u=iam.accepter_invitation(db,token,password_hash=hash_password(secrets.token_urlsafe(32)));db.commit();invited.append(u)
                assert not accessible_company_ids(db,u.id)
            post(c,f'/formation/{s.id}/activer',{},h)
            tutor,one,two=invited
            dossiers={c.owner_id:c for c in db.scalars(select(TrainingSpace).where(TrainingSpace.parent_group_id==s.id))}
            assert set(dossiers)=={one.id,two.id}
            assert accessible_company_ids(db,tutor.id)=={s.company_id}|{d.company_id for d in dossiers.values()}
            for d in dossiers.values():
                assert effective_roles(db,tutor.id,d.company_id)=={'LECTEUR'}
            for u in (one,two):
                assert accessible_company_ids(db,u.id)=={s.company_id,dossiers[u.id].company_id}
                assert effective_roles(db,u.id,s.company_id)=={'LECTEUR'}
                assert effective_roles(db,u.id,dossiers[u.id].company_id)=={'COMPTABLE'}
            h=switch(c,tutor)
            post(c,f'/formation/{s.id}/devoirs',{'title':'CAS 01','instructions':'Apport fictif'},h)
            post(c,f'/formation/{s.id}/dossiers-individuels',{'learner_id':one.id,'name':'CAS PRATIQUE 01'},h)
            from app.models.training import TrainingTask
            task=db.scalar(select(TrainingTask).where(TrainingTask.space_id==s.id))
            child=dossiers[one.id]
            h=switch(c,one)
            post(c,f'/formation/{s.id}/devoirs/{task.id}/remise',{'answer':'Remise privée A'},h)
            assert c.get(f'/formation/{child.id}',follow_redirects=False).status_code==200
            h=switch(c,two)
            post(c,f'/formation/{s.id}/devoirs/{task.id}/remise',{'answer':'Remise privée B'},h)
            assert 'Remise privée A' not in c.get(f'/formation/{s.id}').text
            assert c.get(f'/formation/{child.id}',follow_redirects=False).status_code==403
            h=switch(c,tutor)
            assert 'Remise privée A' in c.get(f'/formation/{s.id}').text
            post(c,f'/formation/{s.id}/devoirs/{task.id}/remises/{one.id}/evaluation',{'score':'16','feedback':'Correct'},h)
            h=switch(c,one)
            assert '16/20' in c.get(f'/formation/{s.id}').text
            # Archive via the authorized service; HTTP step-up is separately covered.
            tr.archive(db,admin.id,s.id);db.commit()
            assert c.get(f'/formation/{child.id}',follow_redirects=False).status_code==403
            assert db.get(User,one.id).is_active
            assert db.scalar(select(func.count(Entry.id)).where(Entry.company_id==ctx['company'].id))==0
    finally:app.dependency_overrides.clear()
