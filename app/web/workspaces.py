"""Gestion des organisations : identités IAM et droits comptables distincts."""
from datetime import date
import logging
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.security import verify_password
from app.core.workspace_policy import is_platform_admin
from app.db.session import get_db
from app.models import Company, Role, User, UserTotp, AccountRequest, EmailOutbox, OUTBOX_SENT, OUTBOX_FAILED
from app.models.workspace import CompanyRoleAssignment, Organization, ProfessionalInvitation
from app.models.user import ROLE_LABELS
from app.services import workspace_admin as ws, professional as pro
from app.services.mfa_recovery import verify_actor_totp
from app.web.deps import get_web_user, render, NotAuthorized, WorkspaceConfirmationRequired

router = APIRouter(tags=['espaces'])
logger = logging.getLogger('lacompta.professional')


def _reauth(db, user, password, code):
    from app.core.rate_limit import check_and_record, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS
    allowed, _ = check_and_record(db, f"workspace:reauth:{user.id}", TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if not allowed:
        raise NotAuthorized()
    if not verify_password(password, user.password_hash):
        raise NotAuthorized()
    factor = db.execute(select(UserTotp).where(UserTotp.user_id == user.id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if factor is None or not factor.enabled or not verify_actor_totp(db, user, code):
        raise NotAuthorized()


def _confirm_professional(db,user,password,code):
    if not password or not code:
        raise WorkspaceConfirmationRequired('Confirmez votre identité avec votre mot de passe et un code TOTP pour cette opération sensible.')
    try:
        _reauth(db,user,password,code)
    except NotAuthorized as exc:
        raise WorkspaceConfirmationRequired('Confirmation refusée : vérifiez votre mot de passe et utilisez un nouveau code TOTP. Réessayez ultérieurement si le nombre de tentatives est dépassé.') from exc


def _mfa(db, request, user):
    # Same session proof as IAM-FINAL-03; no dossier dependency.
    from app.web.training import _session
    _session(db,request,user)


def _redirect(message, level='success'):
    from app.web.notifications import notice_redirect
    return notice_redirect('/parametres/espaces', message, level)


def _mutate(db, call, success, *, notices=False, invitation=False):
    from app.services.mail_content import changement_sensible
    from app.services.mailer import queue_email, flush_outbox
    ids=[];failed=False
    try:
        result=call()
        if invitation:
            row=db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key==f'invit-demande-{result.id}'))
            if row is None:
                raise ws.WorkspaceDenied('Invitation non enregistrée dans la file de messagerie.')
            ids.append(row.id)
        if notices:
            for email,name,detail in result:
                try:
                    with db.begin_nested():
                        subject,text,html=changement_sensible(name,detail)
                        row=queue_email(db,to_email=email,subject=subject,body_text=text,body_html=html,kind='professional_security')
                        if row is None:
                            raise RuntimeError('notification_not_queued')
                        ids.append(row.id)
                except Exception as exc:
                    failed=True
                    logger.warning('professional.notification queue failed: %s',type(exc).__name__)
        db.commit()
    except ws.WorkspaceDenied as exc:
        db.rollback()
        return _redirect(str(exc),'error')
    except Exception:
        db.rollback();raise
    level='success'
    if ids:
        try:
            flush_outbox(db,limit=5)
            states=[db.get(EmailOutbox,i,populate_existing=True).status for i in ids]
            if all(state==OUTBOX_SENT for state in states):
                success+=' Notification traitée par le transport de messagerie.'
            elif OUTBOX_FAILED in states:
                success+=' Une notification a échoué.';level='warning'
            else:
                success+=' Notification en file d’attente.'
        except Exception as exc:
            db.rollback();logger.warning('professional.notification dispatch deferred: %s',type(exc).__name__)
            success+=' Notification enregistrée ; expédition non confirmée.';level='warning'
    if failed:
        success+=' Certaines notifications n’ont pas pu être mises en file.';level='warning'
    return _redirect(success,level)


def _checked_scope(db, request, user, org_id):
    try:
        result=pro.scope(db,user.id,org_id)
    except ws.WorkspaceDenied as exc:
        raise NotAuthorized() from exc
    _mfa(db,request,user)
    return result


@router.get('/parametres/espaces', response_class=HTMLResponse)
def page_espaces(request: Request, user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    orgs = ws.managed_organizations(db, user.id)
    platform = is_platform_admin(db,user.id)
    if not orgs and not platform:
        raise NotAuthorized()
    from app.models.workspace import OrganizationLogo, CompanyLogo
    from app.core.workspace_policy import _identity
    candidates = [u for u in db.scalars(select(User).order_by(User.full_name, User.id)) if u.id != user.id and _identity(db,u.id) is not None and not is_platform_admin(db,u.id)] if platform else []
    views = []
    for org in orgs:
        members = ws.organization_members(db, user.id, org.id)
        companies = list(db.scalars(select(Company).where(Company.organization_id == org.id).order_by(Company.id)))
        assignments = db.execute(select(CompanyRoleAssignment.company_id, CompanyRoleAssignment.user_id, Role.code).join(Role, Role.id == CompanyRoleAssignment.role_id).where(CompanyRoleAssignment.organization_id == org.id)).all()
        by_pair = {}
        for cid, uid, code in assignments:
            by_pair.setdefault((cid,uid), []).append(code)
        invitations=[]
        if org.kind in pro.KINDS:
            invitations=list(db.execute(select(AccountRequest,ProfessionalInvitation).join(ProfessionalInvitation,ProfessionalInvitation.request_id==AccountRequest.id).where(ProfessionalInvitation.organization_id==org.id).order_by(AccountRequest.id.desc()).limit(100)).all())
        views.append({'org':org,'members':members,'companies':[c for c in companies if c.is_active],'archived':[c for c in companies if not c.is_active],'roles':by_pair,'invitations':invitations,'has_logo': db.scalar(select(OrganizationLogo.organization_id).where(OrganizationLogo.organization_id==org.id)) is not None,'company_logos':set(db.scalars(select(CompanyLogo.company_id).where(CompanyLogo.company_id.in_([c.id for c in companies if c.is_active]))))})
    roles = list(db.scalars(select(Role.code).order_by(Role.code)))
    archived=list(db.scalars(select(Organization).where(Organization.kind.in_(pro.KINDS),Organization.is_active.is_(False)).order_by(Organization.name))) if platform else []
    return render(request, 'workspaces.html', user=user, title='Organisations et habilitations', active='espaces', views=views, platform=platform, roles=[r for r in roles if platform or r != 'ADMIN'], role_labels=ROLE_LABELS, professional_enabled=pro.enabled(), archived_orgs=archived, ordinary_roles=pro.ORDINARY_ROLES, invitables=sorted(pro.INVITABLE_ROLES if platform else pro.ORDINARY_ROLES), current_year=date.today().year, candidates=candidates)


@router.post('/parametres/espaces/professionnels')
def new_org(request:Request,name:str=Form(...),kind:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    if not pro.enabled() or not is_platform_admin(db,user.id): raise NotAuthorized()
    _mfa(db,request,user)
    return _mutate(db,lambda:pro.create_organization(db,user.id,name,kind),'Organisation professionnelle créée.')


@router.post('/parametres/espaces/{org_id}/dossiers')
def new_dossier(org_id:int,request:Request,name:str=Form(...),years:list[int]=Form(...),vat_regime:str=Form(...),ice:str=Form(''),legal_form:str=Form(''),fiscal_id:str=Form(''),rc:str=Form(''),city:str=Form(''),constitution:str=Form(''),exploitation:str=Form(''),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _checked_scope(db,request,user,org_id)
    try:
        d1=date.fromisoformat(constitution) if constitution else None
        d2=date.fromisoformat(exploitation) if exploitation else None
    except ValueError:
        return _redirect('Dates invalides : vérifiez la constitution et le début d’exploitation.','error')
    return _mutate(db,lambda:pro.create_dossier(db,user.id,org_id,name,years,vat_regime,ice,legal_form,fiscal_id,rc,city,d1,d2),'Dossier comptable vierge créé.')


@router.post('/parametres/espaces/{org_id}/invitations')
def new_invitation(org_id:int,request:Request,email:str=Form(...),first_name:str=Form(...),last_name:str=Form(...),company_id:str=Form(''),role_code:str=Form(''),org_admin:bool=Form(False),reauth_password:str=Form(''),reauth_code:str=Form(''),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _,platform=_checked_scope(db,request,user,org_id)
    if company_id and (not company_id.isascii() or not company_id.isdecimal() or len(company_id)>10):
        return _redirect('Dossier invalide.','error')
    if org_admin or role_code=='EXPERT_COMPTABLE':
        if not platform: raise NotAuthorized()
        _confirm_professional(db,user,reauth_password,reauth_code)
    return _mutate(db,lambda:pro.issue_invitation(db,user.id,org_id,email,first_name,last_name,int(company_id) if company_id else None,role_code or None,org_admin),'Invitation professionnelle enregistrée.',invitation=True)


@router.post('/parametres/espaces/{org_id}/invitations/{request_id}/revoquer')
def revoke_invitation(org_id:int,request_id:int,request:Request,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    # Avoid inversion with acceptance: request row is locked by the service first.
    if not pro.enabled() or not ws.may_administer_organization(db,user.id,org_id): raise NotAuthorized()
    _mfa(db,request,user)
    return _mutate(db,lambda:pro.revoke_invitation(db,user.id,org_id,request_id),'Invitation révoquée.',notices=True)


@router.post('/parametres/espaces/{org_id}/dossiers/{cid}/archiver')
def archive_dossier(org_id:int,cid:int,request:Request,reauth_password:str=Form(''),reauth_code:str=Form(''),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _checked_scope(db,request,user,org_id);_confirm_professional(db,user,reauth_password,reauth_code)
    return _mutate(db,lambda:pro.archive_dossier(db,user.id,org_id,cid),'Dossier archivé sans suppression.',notices=True)


@router.post('/parametres/espaces/{org_id}/archiver')
def archive_org(org_id:int,request:Request,reauth_password:str=Form(''),reauth_code:str=Form(''),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _,platform=_checked_scope(db,request,user,org_id)
    if not platform: raise NotAuthorized()
    _confirm_professional(db,user,reauth_password,reauth_code)
    return _mutate(db,lambda:pro.archive_organization(db,user.id,org_id),'Organisation archivée sans suppression.',notices=True)


@router.post('/parametres/espaces/{org_id}/membres/{target_id}/roles')
def set_roles(org_id: int, target_id: int, request:Request, company_id: int = Form(...), codes: list[str] = Form(default=[]), reauth_password: str = Form(''), reauth_code: str = Form(''), user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    try:
        ws._scope(db,user.id,org_id)
    except ws.WorkspaceDenied as exc:
        raise NotAuthorized() from exc
    org=db.get(Organization,org_id)
    if org.kind=='legacy':
        # Preserve the already qualified WS01 policy.
        try:
            _reauth(db,user,reauth_password,reauth_code)
            ws.replace_company_roles(db,user.id,org_id,company_id,target_id,codes)
            db.commit()
        except ws.WorkspaceDenied as exc:
            db.rollback();raise NotAuthorized() from exc
        return _redirect('Habilitations enregistrées.')
    _mfa(db,request,user)
    old=set(db.scalars(select(Role.code).join(CompanyRoleAssignment,CompanyRoleAssignment.role_id==Role.id).where(CompanyRoleAssignment.organization_id==org_id,CompanyRoleAssignment.company_id==company_id,CompanyRoleAssignment.user_id==target_id)))
    if (old | set(codes))-pro.ORDINARY_ROLES: _confirm_professional(db,user,reauth_password,reauth_code)
    def change():
        ws.replace_company_roles(db,user.id,org_id,company_id,target_id,codes)
        target=db.get(User,target_id)
        if old==set(codes): return []
        return [(target.email,target.full_name,f'Vos habilitations pour {db.get(Company, company_id).name} ({org.name}) ont été modifiées.' if codes else f'Vos habilitations pour {db.get(Company, company_id).name} ({org.name}) ont été révoquées.')]
    return _mutate(db,change,'Habilitations enregistrées.' if codes else 'Habilitations du dossier révoquées.',notices=True)


@router.post('/parametres/espaces/{org_id}/membres')
def set_member(org_id: int, request:Request, target_id: int = Form(...), active: bool = Form(...), org_admin: bool = Form(False), reauth_password: str = Form(...), reauth_code: str = Form(...), user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    if not is_platform_admin(db,user.id): raise NotAuthorized()
    try: ws._scope(db,user.id,org_id)
    except ws.WorkspaceDenied as exc: raise NotAuthorized() from exc
    org=db.get(Organization,org_id)
    if org.kind=='legacy':
        _reauth(db,user,reauth_password,reauth_code)
        try:
            ws.set_membership(db,user.id,org_id,target_id,active=active,org_admin=org_admin);db.commit()
        except ws.WorkspaceDenied as exc:
            db.rollback();raise NotAuthorized() from exc
        return _redirect('Appartenance enregistrée.')
    _mfa(db,request,user)
    _confirm_professional(db,user,reauth_password,reauth_code)
    def change():
        ws.set_membership(db,user.id,org_id,target_id,active=active,org_admin=org_admin)
        target=db.get(User,target_id)
        return [(target.email,target.full_name,f'Votre appartenance à {org.name} a été modifiée.' if active else f'Votre appartenance à {org.name} a été suspendue. Vos droits dans cette organisation ont été retirés.')]
    return _mutate(db,change,'Appartenance enregistrée.' if active else 'Appartenance suspendue et droits retirés.',notices=True)
