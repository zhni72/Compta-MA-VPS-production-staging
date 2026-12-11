"""Interface de formation, mutations protégées par le CSRF global et IAM existants."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.workspace_policy import is_platform_admin
from app.db.session import get_db
from app.models import User, AccountRequest
from app.models.training import TrainingMember, TrainingInvitation
from app.services import training as tr
from app.web.deps import get_web_user, render, NotAuthorized
from app.web.workspaces import _reauth

router = APIRouter(tags=['formation'])


def _admin(db, user, password, code):
    if not tr.enabled() or not is_platform_admin(db, user.id):
        raise NotAuthorized()
    _reauth(db, user, password, code)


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
    return render(request,'training_index.html',user=user,title='Formation',active='formation',platform=platform,spaces=spaces,users=users,members=members,invitations=invitations,now=tr.now())


@router.post('/formation/espaces')
def create(name: str=Form(...),kind: str=Form(...),owner_id: str=Form(""),reauth_password: str=Form(...),reauth_code: str=Form(...),user: User=Depends(get_web_user),db: Session=Depends(get_db)):
    _admin(db,user,reauth_password,reauth_code)
    if owner_id and (not owner_id.isascii() or not owner_id.isdecimal() or len(owner_id) > 10):
        raise NotAuthorized()
    return _mutate(db,lambda:tr.create_space(db,user.id,name,kind,int(owner_id) if owner_id else None),'/formation')


@router.post('/formation/{space_id}/membres')
def enroll(space_id:int,target_id:int=Form(...),kind:str=Form(...),reauth_password:str=Form(...),reauth_code:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _admin(db,user,reauth_password,reauth_code)
    return _mutate(db,lambda:tr.enroll(db,user.id,space_id,target_id,kind),'/formation')


@router.post('/formation/{space_id}/membres/{target_id}/revoquer')
def revoke(space_id:int,target_id:int,reauth_password:str=Form(...),reauth_code:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _admin(db,user,reauth_password,reauth_code)
    return _mutate(db,lambda:tr.revoke(db,user.id,space_id,target_id),'/formation')


@router.post('/formation/{space_id}/archiver')
def archive(space_id:int,reauth_password:str=Form(...),reauth_code:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _admin(db,user,reauth_password,reauth_code)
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
def invite(email:str=Form(...),first_name:str=Form(...),last_name:str=Form(...),kind:str=Form(...),space_id:str=Form(""),space_name:str=Form(""),reauth_password:str=Form(...),reauth_code:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _admin(db,user,reauth_password,reauth_code)
    if space_id and (not space_id.isascii() or not space_id.isdecimal() or len(space_id)>10):
        raise NotAuthorized()
    response=_mutate(db,lambda:tr.issue_invitation(db,user.id,email,first_name,last_name,kind,int(space_id) if space_id else None,space_name or None),'/formation')
    from app.web.demandes import _chasse_postale
    _chasse_postale(db)
    return response


@router.post('/formation/invitations/{request_id}/revoquer')
def revoke_invitation(request_id:int,reauth_password:str=Form(...),reauth_code:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _admin(db,user,reauth_password,reauth_code)
    return _mutate(db,lambda:tr.revoke_invitation(db,user.id,request_id),'/formation')
