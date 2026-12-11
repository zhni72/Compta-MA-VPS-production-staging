"""Interface de formation, mutations protégées par le CSRF global et IAM existants."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.workspace_policy import is_platform_admin
from app.db.session import get_db
from app.models import User, AccountRequest, UserSession, UserTotp, FiscalYear
from app.models.training import TrainingMember, TrainingInvitation, TrainingAdminGrant
from app.services import training as tr
from app.web.deps import get_web_user, render, NotAuthorized, SESSION_COOKIE
from app.core.security import decode_token
from datetime import timedelta
from app.web.workspaces import _reauth

router = APIRouter(tags=['formation'])


def _admin(db, user):
    if not tr.enabled() or not is_platform_admin(db, user.id):
        raise NotAuthorized()


def _session(db, request, user):
    # get_web_user already validated the session; re-read the real row.
    try:
        payload = decode_token(request.cookies.get(SESSION_COOKIE, ""))
        row = db.get(UserSession, str(payload["jti"]), populate_existing=True)
    except Exception as exc:
        raise NotAuthorized() from exc
    factor = db.get(UserTotp, user.id, populate_existing=True)
    if (row is None or row.user_id != user.id or row.revoked_at is not None
            or row.absolute_expires_at <= tr.now() or not row.mfa_passed
            or factor is None or not factor.enabled):
        raise NotAuthorized()
    return row


def _recent(db, request, user):
    row = _session(db, request, user)
    grant = db.get(TrainingAdminGrant, row.jti, populate_existing=True)
    moment = tr.now()
    return grant is not None and moment < grant.expires_at <= moment + timedelta(minutes=5)


def _sensitive(db, request, user):
    _admin(db, user)
    if not _recent(db, request, user):
        raise NotAuthorized()


@router.post('/formation/confirmation')
def confirm(request: Request, reauth_password: str=Form(...), reauth_code: str=Form(...), user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    _admin(db, user)
    _session(db, request, user)
    _reauth(db, user, reauth_password, reauth_code)
    db.flush()  # Persist the consumed TOTP counter before refreshing the factor.
    row = _session(db, request, user)
    grant = db.get(TrainingAdminGrant, row.jti)
    expiry = min(tr.now() + timedelta(minutes=5), row.absolute_expires_at)
    if grant is None:
        db.add(TrainingAdminGrant(jti=row.jti, expires_at=expiry))
    else:
        grant.expires_at = expiry
    from app.core.audit import log_action
    log_action(db, 'TRAINING_REAUTH_CONFIRMED', 'User', user.id, user_id=user.id)
    db.commit()
    return RedirectResponse('/formation', status_code=303)


def _mutate(db, call, destination):
    try:
        call()
        db.commit()
    except tr.TrainingDenied as exc:
        db.rollback()
        raise NotAuthorized() from exc
    except Exception:
        db.rollback()
        raise
    return RedirectResponse(destination, status_code=303)


@router.get('/formation', response_class=HTMLResponse)
def index(request: Request, user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    if not tr.enabled():
        raise NotAuthorized()
    platform = is_platform_admin(db, user.id)
    spaces = tr.visible_spaces(db, user.id)
    users = []
    members = {}
    invitations = []
    if platform:
        users = list(db.scalars(select(User).where(User.is_active.is_(True), User.status == 'actif').order_by(User.full_name)))
        users = [u for u in users if u.id != user.id and not is_platform_admin(db,u.id)]
        invitations = list(db.execute(select(AccountRequest, TrainingInvitation).join(TrainingInvitation, TrainingInvitation.request_id==AccountRequest.id).order_by(AccountRequest.id.desc()).limit(200)))
        for m, name in db.execute(select(TrainingMember, User.full_name).join(User, User.id == TrainingMember.user_id)):
            members.setdefault(m.space_id, []).append((m,name))
    confirmed = False
    if platform:
        try:
            confirmed = _recent(db, request, user)
        except NotAuthorized:
            pass
    years = {}
    for cid, year in db.execute(select(FiscalYear.company_id, FiscalYear.year).where(FiscalYear.company_id.in_([x.company_id for x in spaces])).order_by(FiscalYear.year)):
        years.setdefault(cid, []).append(year)
    return render(request,'training_index.html' ,user=user,title='Formation',active='formation',platform=platform,spaces=spaces,users=users,members=members,invitations=invitations,now=tr.now(),confirmed=confirmed,years=years,formation_days=tr.settings.formation_days,status=tr.status)


@router.post('/formation/espaces')
def create(request: Request, name: str=Form(...),kind: str=Form(...),owner_id: str=Form(""), trainer_id: str=Form(""), starts_on: str=Form(""),ends_on: str=Form(""),days: int|None=Form(None),years: list[int]=Form(default=[2025,2026]),max_learners:int|None=Form(None),description:str=Form(""),objectives:str=Form(""),draft:bool=Form(False),model:str=Form("blank"),user: User=Depends(get_web_user),db: Session=Depends(get_db)):
    _admin(db,user)
    if owner_id or trainer_id:
        _sensitive(db,request,user)
    for value in (owner_id,trainer_id):
        if value and (not value.isascii() or not value.isdecimal() or len(value)>10):
            raise NotAuthorized()
    if model != 'blank':
        raise NotAuthorized()
    def provision():
        options=tr.parameters(starts_on=starts_on,ends_on=ends_on,days=days,years=years,max_learners=max_learners,description=description,objectives=objectives,draft=draft)
        return tr.create_space(db,user.id,name,kind,int(owner_id) if owner_id else None,trainer_id=int(trainer_id) if trainer_id else None,options=options)
    return _mutate(db,provision,'/formation')


@router.post('/formation/{space_id}/activer')
def activate(space_id:int,request:Request,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    return _mutate(db,lambda:tr.activate(db,user.id,space_id),'/formation')


@router.post('/formation/{space_id}/contenu')
def update_content(space_id:int,description:str=Form(""),objectives:str=Form(""),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _admin(db,user)
    return _mutate(db,lambda:tr.update_content(db,user.id,space_id,description,objectives),'/formation')


@router.post('/formation/{space_id}/membres')
def enroll(request:Request,space_id:int,target_id:int=Form(...),kind:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    return _mutate(db,lambda:tr.enroll(db,user.id,space_id,target_id,kind),'/formation')


@router.post('/formation/{space_id}/membres/{target_id}/revoquer')
def revoke(request:Request,space_id:int,target_id:int,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    return _mutate(db,lambda:tr.revoke(db,user.id,space_id,target_id),'/formation')


@router.post('/formation/{space_id}/archiver')
def archive(request:Request,space_id:int,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    return _mutate(db,lambda:tr.archive(db,user.id,space_id),'/formation')


@router.get('/formation/{space_id}', response_class=HTMLResponse)
def detail(space_id:int,request:Request,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    try:
        s,m,tasks,submissions=tr.task_view(db,user.id,space_id)
    except tr.TrainingDenied as exc:
        raise NotAuthorized() from exc
    by_task={}
    for sub in submissions:
        by_task.setdefault(sub.task_id,[]).append(sub)
    # Learners never receive names or submissions of other learners.
    names={}
    learners=[]
    if m.kind=='trainer':
        names=dict(db.execute(select(User.id,User.full_name).where(User.id.in_({x.user_id for x in submissions}))).all())
        if s.kind=='group':
            learners=[(uid,name) for uid,name in db.execute(select(User.id,User.full_name).join(TrainingMember,TrainingMember.user_id==User.id).where(TrainingMember.space_id==s.id,TrainingMember.kind=='learner',TrainingMember.revoked.is_(False))).all()
                      if tr.effective_roles(db,uid,s.company_id)]
    return render(request,'training_detail.html',user=user,title=s.name,active='formation',space=s,member=m,tasks=tasks,submissions=by_task,names=names,learners=learners,submitted=len({x.task_id for x in submissions}),reviewed=sum(x.reviewed_at is not None for x in submissions))


@router.post('/formation/{space_id}/devoirs')
def task(space_id:int,title:str=Form(...),instructions:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    return _mutate(db,lambda:tr.add_task(db,user.id,space_id,title,instructions),f'/formation/{space_id}')


@router.post('/formation/{space_id}/devoirs/{task_id}/remise')
def submit(space_id:int,task_id:int,answer:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    return _mutate(db,lambda:tr.submit(db,user.id,space_id,task_id,answer),f'/formation/{space_id}')


@router.post('/formation/{space_id}/devoirs/{task_id}/remises/{target_id}/evaluation')
def review(space_id:int,task_id:int,target_id:int,score:int=Form(...),feedback:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    return _mutate(db,lambda:tr.review(db,user.id,space_id,task_id,target_id,score,feedback),f'/formation/{space_id}')


@router.post('/formation/{space_id}/dossiers-individuels')
def distribute(space_id:int,learner_id:int=Form(...),name:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    return _mutate(db,lambda:tr.distribute_case(db,user.id,space_id,learner_id,name),'/formation')


@router.post('/formation/invitations')
def invite(request:Request,email:str=Form(...),first_name:str=Form(...),last_name:str=Form(...),kind:str=Form(...),space_id:str=Form(""),space_name:str=Form(""),starts_on:str=Form(""),ends_on:str=Form(""),days:int|None=Form(None),years:list[int]=Form(default=[2025,2026]),description:str=Form(""),objectives:str=Form(""),draft:bool=Form(False),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    if space_id and (not space_id.isascii() or not space_id.isdecimal() or len(space_id)>10):
        raise NotAuthorized()
    options=dict(starts_on=starts_on,ends_on=ends_on,days=days,years=years,description=description,objectives=objectives,draft=draft) if kind=="individual" else None
    response=_mutate(db,lambda:tr.issue_invitation(db,user.id,email,first_name,last_name,kind,int(space_id) if space_id else None,space_name or None,individual_options=options),'/formation')
    from app.web.demandes import _chasse_postale
    _chasse_postale(db)
    return response


@router.post('/formation/invitations/{request_id}/revoquer')
def revoke_invitation(request:Request,request_id:int,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    return _mutate(db,lambda:tr.revoke_invitation(db,user.id,request_id),'/formation')
