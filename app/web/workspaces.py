"""Gestion des espaces : pas de mutation de compte global depuis une organisation."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.security import verify_password
from app.core.workspace_policy import is_platform_admin
from app.db.session import get_db
from app.models import Company, Role, User, UserTotp
from app.models.workspace import CompanyRoleAssignment
from app.services import workspace_admin as ws
from app.services.mfa_recovery import verify_actor_totp
from app.web.deps import get_web_user, render, NotAuthorized

router = APIRouter(tags=['espaces'])


def _reauth(db, user, password, code):
    from app.core.rate_limit import check_and_record, TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS
    allowed, _ = check_and_record(db, f"workspace:reauth:{user.id}", TOTP_ACCOUNT_LIMIT, TOTP_WINDOW_SECONDS)
    if not allowed:
        raise NotAuthorized()
    if not verify_password(password, user.password_hash):
        raise NotAuthorized()
    factor = db.execute(select(UserTotp).where(UserTotp.user_id == user.id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    # Les mutations d'habilitation nécessitent toujours un TOTP actif.
    if factor is None or not factor.enabled or not verify_actor_totp(db, user, code):
        raise NotAuthorized()


@router.get('/parametres/espaces', response_class=HTMLResponse)
def page_espaces(request: Request, user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    orgs = ws.managed_organizations(db, user.id)
    if not orgs and not is_platform_admin(db, user.id):
        raise NotAuthorized()
    views = []
    for org in orgs:
        members = ws.organization_members(db, user.id, org.id)
        companies = list(db.execute(select(Company).where(Company.organization_id == org.id, Company.is_active.is_(True)).order_by(Company.id)).scalars())
        assignments = db.execute(select(CompanyRoleAssignment.company_id, CompanyRoleAssignment.user_id, Role.code).join(Role, Role.id == CompanyRoleAssignment.role_id).where(CompanyRoleAssignment.organization_id == org.id)).all()
        by_pair = {}
        for cid, uid, code in assignments:
            by_pair.setdefault((cid,uid), []).append(code)
        views.append({'org':org,'members':members,'companies':companies,'roles':by_pair})
    platform = is_platform_admin(db, user.id)
    roles = list(db.execute(select(Role.code).order_by(Role.code)).scalars())
    return render(request, 'workspaces.html', user=user, title='Organisations et habilitations', active='espaces', views=views, platform=platform, roles=[r for r in roles if platform or r != 'ADMIN'])


@router.post('/parametres/espaces/{org_id}/membres/{target_id}/roles')
def set_roles(org_id: int, target_id: int, company_id: int = Form(...), codes: list[str] = Form(default=[]), reauth_password: str = Form(...), reauth_code: str = Form(...), user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    try:
        if not ws.may_administer_organization(db,user.id,org_id):
            raise NotAuthorized()
        _reauth(db,user,reauth_password,reauth_code)
        ws.replace_company_roles(db,user.id,org_id,company_id,target_id,codes)
        db.commit()
    except ws.WorkspaceDenied as exc:
        db.rollback()
        raise NotAuthorized() from exc
    return RedirectResponse('/parametres/espaces', status_code=303)


@router.post('/parametres/espaces/{org_id}/membres')
def set_member(org_id: int, target_id: int = Form(...), active: bool = Form(...), org_admin: bool = Form(False), reauth_password: str = Form(...), reauth_code: str = Form(...), user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    try:
        if not is_platform_admin(db,user.id):
            raise NotAuthorized()
        _reauth(db,user,reauth_password,reauth_code)
        ws.set_membership(db,user.id,org_id,target_id,active=active,org_admin=org_admin)
        db.commit()
    except ws.WorkspaceDenied as exc:
        db.rollback()
        raise NotAuthorized() from exc
    return RedirectResponse('/parametres/espaces', status_code=303)
