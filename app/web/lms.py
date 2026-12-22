"""Catalogue DEMO, sans seconde chaîne IAM ni inscription parallèle."""
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.workspace_policy import is_platform_admin
from app.db.session import get_db
from app.models import User
from app.models.training import TrainingSpace, TrainingMember, TrainingProgramVersion, TrainingModule
from app.services import lms, training as tr
from app.web.deps import get_web_user, render, NotAuthorized
from app.web.training import _manager
from app.web.notifications import notice_redirect

router = APIRouter(tags=["lms"])


def _role(db, request, user):
    if not tr.enabled():
        raise NotAuthorized()
    return _manager(db, request, user)


def _admin(db, request, user):
    if _role(db, request, user) != "admin":
        raise NotAuthorized()


def _mutate(db, call, dest, success):
    try:
        call()
        db.commit()
    except (lms.LmsDenied, tr.TrainingDenied) as exc:
        db.rollback()
        return notice_redirect(dest, str(exc), "error")
    except Exception:
        db.rollback()
        raise
    return notice_redirect(dest, success, "success")


@router.get("/lms", response_class=HTMLResponse)
def index(request: Request, user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    if not tr.enabled():
        raise NotAuthorized()
    platform = is_platform_admin(db, user.id)
    delegation = tr.active_delegation(db, user.id)
    if not platform and delegation is None and not tr.visible_spaces(db, user.id):
        raise NotAuthorized()
    return render(request, "lms_index.html", user=user, title="LACOMPTA Academy", active="lms", platform=platform, delegation=delegation)


@router.get("/lms/catalogue", response_class=HTMLResponse)
def catalogue(request: Request, page: int=Query(1, ge=1), par_page: int=Query(20, ge=1, le=100), search: str=Query("", max_length=150),
              user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    platform = _role(db, request, user) == "admin"
    programmes, total = lms.list_programs(db, page, par_page, search, published_only=not platform)
    return render(request, "lms_catalogue.html", user=user, title="Catalogue pédagogique", active="lms", platform=platform,
                  programmes=programmes, total=total, page=page, par_page=par_page, pages=max(1,(total+par_page-1)//par_page), search=search)


@router.post("/lms/programmes")
def create_program(request: Request, name: str=Form(...), description: str=Form(""), objectives: str=Form(""),
                   user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    _admin(db, request, user)
    return _mutate(db, lambda: lms.create_program(db,user.id,name,description,objectives), "/lms/catalogue", "Programme créé.")


@router.get("/lms/programmes/{program_id}", response_class=HTMLResponse)
def programme(program_id: int, request: Request, user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    platform = _role(db, request, user) == "admin"
    try:
        p, versions, _ = lms.program_summary(db, program_id)
    except lms.LmsDenied as exc:
        raise NotAuthorized() from exc
    if not platform:
        versions = [v for v in versions if v.is_current and v.published_at is not None]
        if not versions:
            raise NotAuthorized()
    return render(request,"lms_programme.html",user=user,title=p.name,active="lms",programme=p,platform=platform,
                  versions=[(v,lms.version_content(db,v)) for v in versions],current=next((v for v in versions if v.is_current),None))


@router.post("/lms/programmes/{program_id}/versions")
def draft(program_id: int, request: Request, user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    _admin(db,request,user)
    return _mutate(db,lambda:lms.create_draft(db,user.id,program_id),f"/lms/programmes/{program_id}","Brouillon créé.")


def _version(db, version_id):
    v=db.get(TrainingProgramVersion,version_id)
    if v is None:
        raise NotAuthorized()
    return v


@router.post("/lms/versions/{version_id}/publier")
def publish(version_id: int, request: Request, user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    _admin(db,request,user)
    v=_version(db,version_id)
    return _mutate(db,lambda:lms.publish_draft(db,user.id,version_id),f"/lms/programmes/{v.program_id}","Version publiée.")


@router.post("/lms/versions/{version_id}/modules")
def add_module(version_id: int, request: Request, title: str=Form(...), user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    _admin(db,request,user)
    v=_version(db,version_id)
    return _mutate(db,lambda:lms.add_module(db,user.id,version_id,title),f"/lms/programmes/{v.program_id}","Module ajouté.")


@router.post("/lms/modules/{module_id}/ressources")
def add_resource(module_id: int,request: Request,title: str=Form(...),kind: str=Form(...),content: str=Form(""),
                 user: User=Depends(get_web_user),db: Session=Depends(get_db)):
    _admin(db,request,user)
    m=db.get(TrainingModule,module_id)
    if m is None:
        raise NotAuthorized()
    v=_version(db,m.program_version_id)
    return _mutate(db,lambda:lms.add_resource(db,user.id,module_id,title,kind,content),f"/lms/programmes/{v.program_id}","Ressource ajoutée.")


@router.post("/lms/sessions")
def create_session(request: Request,program_id: int=Form(...),name: str=Form(...),starts_on: str=Form(""),ends_on: str=Form(""),
                   max_learners: int|None=Form(None),user: User=Depends(get_web_user),db: Session=Depends(get_db)):
    _role(db,request,user)
    return _mutate(db,lambda:lms.create_session_from_program(db,user.id,program_id,name,starts_on,ends_on,max_learners=max_learners),
                   "/formation","Session créée en brouillon. Gérez les participants et activez-la dans Formation.")


@router.get("/lms/sessions/{space_id}", response_class=HTMLResponse)
def session(space_id: int,request: Request,user: User=Depends(get_web_user),db: Session=Depends(get_db)):
    if not tr.enabled():
        raise NotAuthorized()
    try:
        s=tr._space(db,space_id)
        if not is_platform_admin(db,user.id) and not tr.can_manage(db,user.id,s):
            tr.participant(db,user.id,space_id,allow_closed=True)
    except tr.TrainingDenied as exc:
        raise NotAuthorized() from exc
    v=lms.session_version(db,s)
    if v is None or v.published_at is None:
        raise NotAuthorized()
    return render(request,"lms_session.html",user=user,title=s.name,active="formation",space=s,version=v,modules=lms.version_content(db,v),
                  manager=is_platform_admin(db,user.id) or tr.can_manage(db,user.id,s))
