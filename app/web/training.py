"""Interface de formation, mutations protégées par le CSRF global et IAM existants."""
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from app.core.workspace_policy import is_platform_admin
from app.db.session import get_db
from app.models import User, AccountRequest, UserSession, UserTotp, FiscalYear
from app.models.training import TrainingMember, TrainingInvitation, TrainingAdminGrant, TrainingSpace, TrainingTrainerDelegation, TrainingSessionProgram
from app.services import training as tr
from app.web.deps import get_web_user, render, NotAuthorized, TrainingConfirmationRequired, SESSION_COOKIE, COMPANY_COOKIE
from app.web.read_period import COOKIE as READ_PERIOD_COOKIE, preference_cookie
from app.core.security import decode_token
from datetime import timedelta
import logging

logger = logging.getLogger("lacompta.training")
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


def _ordinary(db, request, user):
    _admin(db, user)
    _session(db, request, user)


def _sensitive(db, request, user):
    _ordinary(db, request, user)
    if not _recent(db, request, user):
        raise TrainingConfirmationRequired()


def _delegate_session(db, request, user):
    """Session adossée du formateur délégué ; la MFA reste exigée dès qu'elle l'est pour l'identité."""
    try:
        payload = decode_token(request.cookies.get(SESSION_COOKIE, ""))
        row = db.get(UserSession, str(payload["jti"]), populate_existing=True)
    except Exception as exc:
        raise NotAuthorized() from exc
    moment = tr.now()
    if (row is None or row.user_id != user.id or row.revoked_at is not None
            or row.absolute_expires_at is None or row.absolute_expires_at <= moment):
        raise NotAuthorized()
    from app.services.sessions import mfa_required_for
    if mfa_required_for(user) and not row.mfa_passed:
        raise NotAuthorized()
    return row


def _manager(db, request, user, sensitive=False):
    """Gestion pédagogique : admin plateforme (confirmation renforcée si sensible) ou formateur habilité.

    Le périmètre réel reste décidé par le service (`scope` + `_manage`) : un délégué n'agit
    que sur ses propres formations et ne déclenche jamais une opération réservée à
    l'administration (habilitation, archivage, affectation d'un formateur).
    """
    try:
        role, _ = tr.scope(db, user.id)
    except tr.TrainingDenied as exc:
        raise NotAuthorized() from exc
    if role == 'admin':
        _session(db, request, user)
        if sensitive and not _recent(db, request, user):
            raise TrainingConfirmationRequired()
        return role
    if sensitive:
        raise NotAuthorized()
    _delegate_session(db, request, user)
    return role


@router.post('/formation/confirmation')
def confirm(request: Request, reauth_password: str=Form(...), reauth_code: str=Form(...), user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    _admin(db, user)
    _session(db, request, user)
    try:
        _reauth(db, user, reauth_password, reauth_code)
    except NotAuthorized as exc:
        raise TrainingConfirmationRequired() from exc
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
    if request.headers.get("accept") == "application/json":
        return JSONResponse({"confirmed": True}, headers={"Cache-Control": "no-store"})
    return RedirectResponse('/formation', status_code=303)


@router.get('/formation/confirmation-etat')
def confirmation_state(request: Request, user: User=Depends(get_web_user), db: Session=Depends(get_db)):
    _ordinary(db, request, user)
    return JSONResponse({"confirmed": _recent(db, request, user)}, headers={"Cache-Control": "no-store"})


def _notification(db, email, name, detail, key):
    from app.services.mail_content import changement_sensible
    from app.services.mailer import queue_email
    from app.models import EmailOutbox
    subject, text, html = changement_sensible(name, detail)
    row = queue_email(db, to_email=email, subject=subject, body_text=text,
                      body_html=html, kind='training_security', dedupe_key=key)
    if row is None:
        row = db.scalar(select(EmailOutbox).where(EmailOutbox.dedupe_key == key))
    if row is None:
        raise RuntimeError('notification_not_queued')
    return row.id


def _revocation_notice(db, space_id, target_id):
    user = db.get(User,target_id)
    return [(user.email,user.full_name, f'Votre accès à la formation FOR-{space_id:06d} a été révoqué. Vos autres accès restent soumis à leurs propres autorisations.', f'tr-revoke-{space_id}-{target_id}')]


def _archive_notices(db,space_id):
    return [(u.email,u.full_name,f'La formation FOR-{space_id:06d} est archivée. Les accès à cette formation sont fermés.',f'tr-archive-{space_id}-{u.id}')
            for u in db.scalars(select(User).join(TrainingMember,TrainingMember.user_id==User.id).where(TrainingMember.space_id==space_id,TrainingMember.revoked.is_(False)))]


def _invitation_notice(db, request_id):
    req=db.get(AccountRequest,request_id)
    return [(req.email,req.first_name,'Votre invitation pédagogique a été révoquée. Le lien d’activation ne peut plus être utilisé.',f'tr-inv-revoke-{request_id}')]


def _mutate(db, call, destination, success, notice=None):
    ids=[]; failed=False
    try:
        call()
        if notice is not None:
            for email,name,detail,key in notice():
                try:
                    with db.begin_nested():
                        nid = _notification(db,email,name,detail,key)
                    ids.append(nid)
                except Exception as exc:
                    failed=True
                    logger.warning('training.notification queue failed: %s',type(exc).__name__)
        db.commit()
    except tr.TrainingDenied as exc:
        db.rollback()
        raise NotAuthorized() from exc
    except Exception:
        db.rollback()
        raise
    level='success'
    if ids:
        # Never confuse SMTP acceptance with proof of delivery. The outbox is durable.
        from app.services.mailer import flush_outbox
        from app.models import EmailOutbox, OUTBOX_SENT, OUTBOX_FAILED
        try:
            flush_outbox(db,limit=5)
            states=[db.get(EmailOutbox,i,populate_existing=True).status for i in ids]
            if all(x==OUTBOX_SENT for x in states):
                success+=' Notification traitée par le transport de messagerie.'
            elif OUTBOX_FAILED in states:
                level='warning'; success+=' Au moins une notification a échoué.'
            else:
                success+=' Notification en file d’attente.'
        except Exception as exc:
            db.rollback()
            logger.warning('training.notification dispatch deferred: %s',type(exc).__name__)
            level='warning';success+=' Notification enregistrée ; expédition non confirmée.'
    if failed:
        level='warning';success+=' Certaines notifications n’ont pas pu être mises en file.'
    from app.web.notifications import notice_redirect
    return notice_redirect(destination, success, level)


def academy_learner_directory(db, actor_id, page=1, per_page=20, *, search="", state=""):
    """Presentation projection; only combine independently visible learner spaces.
    A child without its visible parent stays a standalone entry. No access is inferred.
    """
    visible = {s.id: s for s in tr.visible_spaces(db, actor_id)}
    if not visible:
        return [], 0, {}
    learner_ids = set(db.scalars(select(TrainingMember.space_id).where(
        TrainingMember.user_id == actor_id, TrainingMember.kind == "learner",
        TrainingMember.revoked.is_(False), TrainingMember.space_id.in_(visible))))
    linked = {}
    for s in visible.values():
        if (s.parent_group_id in learner_ids and s.id in learner_ids
                and s.owner_id == actor_id and s.parent_group_id in visible):
            linked.setdefault(s.parent_group_id, []).append(s)
    children = {s.id for values in linked.values() for s in values}
    term = search.strip()[:150].casefold()

    def matches(s):
        if term and term not in s.name.casefold() and term not in f"for-{s.id:06d}":
            return False
        return (not state or
                (state == "archive" and s.archived_at is not None) or
                (state == "brouillon" and s.archived_at is None and s.draft) or
                (state == "ouvert" and tr._open(s) and s.closed_at is None) or
                (state == "cloture" and s.archived_at is None and s.closed_at is not None))

    roots = [s for s in visible.values() if s.id not in children
             and any(matches(item) for item in [s, *linked.get(s.id, [])])]
    roots.sort(key=lambda s: max([s.id, *[c.id for c in linked.get(s.id, [])]]), reverse=True)
    rows = roots[(page-1)*per_page:page*per_page]
    return rows, len(roots), {s.id: sorted(linked.get(s.id, []), key=lambda c: c.id) for s in rows}


@router.get('/formation', response_class=HTMLResponse)
def index(request: Request, user: User = Depends(get_web_user), db: Session = Depends(get_db),
          vue: str = Query("sessions"), page: int = Query(1, ge=1, le=100000),
          recherche: str = Query("", max_length=150), etat: str = Query(""),
          session_id: int | None = Query(None, ge=1)):
    if not tr.enabled():
        raise NotAuthorized()
    platform = is_platform_admin(db, user.id)
    habilite = not platform and tr.active_delegation(db, user.id) is not None
    if vue not in ("sessions", "creer", "invitations", "habilitations", "session"):
        raise NotAuthorized()
    if vue in ("creer", "invitations") and not (platform or habilite):
        raise NotAuthorized()
    if vue == "habilitations" and not platform:
        raise NotAuthorized()
    if etat not in ("", "ouvert", "brouillon", "cloture", "archive"):
        raise NotAuthorized()
    per_page = 20
    spaces, total = [], 0
    users, invitations, delegations, candidats, gestion = [], [], [], [], []
    members, years, training_summary, active_learners = {}, {}, {}, {}
    invitation_spaces = []
    linked_cases = {}
    if vue == "sessions":
        if platform or habilite:
            spaces, total = tr.visible_spaces_paginated(db, user.id, page, per_page,
                search=recherche, state=etat, include_managed=habilite)
        else:
            spaces, total, linked_cases = academy_learner_directory(db, user.id, page, per_page,
                search=recherche, state=etat)
    if vue == "session":
        if not session_id:
            raise NotAuthorized()
        try:
            space = tr._space(db, session_id)
            if not platform and not (habilite and tr.can_manage(db, user.id, space)):
                tr.participant(db, user.id, session_id, allow_closed=True)
                return RedirectResponse(f"/formation/{session_id}", status_code=303)
        except tr.TrainingDenied as exc:
            raise NotAuthorized() from exc
        spaces = [space]
    if platform and vue in ("creer", "session"):
        users = [u for u in db.scalars(select(User).where(User.is_active.is_(True),
                 User.status == 'actif').order_by(User.full_name, User.id))
                 if u.id != user.id and not is_platform_admin(db,u.id)]
    if vue == "session":
        for m, name in db.execute(select(TrainingMember, User.full_name).join(
            User, User.id == TrainingMember.user_id).where(TrainingMember.space_id == session_id).order_by(User.full_name, User.id)):
            members.setdefault(m.space_id, []).append((m,name))
        if habilite:
            s = spaces[0]
            m = db.get(TrainingMember, (s.id,user.id), populate_existing=True)
            gestion = [{"space":s,"etat":tr.etats(db,s,m),"pending":tr.pending_reviews(db,s.id) if not s.draft and s.closed_at is None else 0,
                        "members":[(m,n) for m,n in members.get(s.id,[]) if m.kind=="learner" and not m.revoked]}]
        for cid, year in db.execute(select(FiscalYear.company_id,FiscalYear.year).where(
            FiscalYear.company_id.in_([s.company_id for s in spaces])).order_by(FiscalYear.year)):
            years.setdefault(cid,[]).append(year)
        if platform:
            active_learners = {s.id:sum(m.kind=="learner" and bool(tr.effective_roles(db,m.user_id,s.company_id))
                for m,_ in members.get(s.id,[])) for s in spaces}
    if vue == "invitations":
        q = select(AccountRequest, TrainingInvitation).join(TrainingInvitation, TrainingInvitation.request_id==AccountRequest.id)
        if not platform:
            q = q.where(TrainingInvitation.issued_by_delegation_id.in_(
                select(TrainingTrainerDelegation.id).where(TrainingTrainerDelegation.user_id==user.id)))
        total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
        invitations = list(db.execute(q.order_by(AccountRequest.id.desc()).offset((page-1)*per_page).limit(per_page)))
        if platform:
            invitation_spaces = list(db.scalars(select(TrainingSpace).where(TrainingSpace.archived_at.is_(None),
                TrainingSpace.ends_at > tr.now(),TrainingSpace.parent_group_id.is_(None)).order_by(TrainingSpace.name,TrainingSpace.id)))
    if vue == "habilitations":
        delegations, total = tr.delegation_rows_paginated(db, page, per_page)
        candidats, _ = tr.delegation_candidates_paginated(db, 1, 200)
        # Preserve access to all eligible identities in the explicit selection form.
        if len(candidats) == 200:
            candidats = tr.delegation_candidates(db)
    if vue == "sessions" and not platform:
        for s in [*spaces, *[c for cases in linked_cases.values() for c in cases]]:
            try:
                training_summary[s.id] = tr.activity_summary(db,user.id,s.id)
            except tr.TrainingDenied:
                pass  # Managed drafts and closed history remain visible without participant rights.
    manageable = {s.id for s in spaces if platform or (habilite and tr.can_manage(db,user.id,s))}
    return render(request,'training_index.html',user=user,title='Sessions pédagogiques',active='formation',
        platform=platform,spaces=spaces,users=users,members=members,invitations=invitations,delegations=delegations,
        candidats=candidats,gestion=gestion,habilite=habilite,now=tr.now(),years=years,
        formation_days=tr.settings.formation_days,status=tr.status,etats=lambda s,m=None:tr.etats(db,s,m),
        droits=lambda s,ms:tr.droits_effectifs(db,s,ms),active_learners=active_learners,training_summary=training_summary,
        vue=vue,page=page,pages=max(1,(total+per_page-1)//per_page),total=total,recherche=recherche,etat=etat,
        manageable=manageable,invitation_spaces=invitation_spaces,linked_cases=linked_cases,
        has_program=bool(vue=="session" and db.get(TrainingSessionProgram,spaces[0].parent_group_id or spaces[0].id)))


@router.post('/formation/espaces')
def create(request: Request, name: str=Form(...),kind: str=Form(...),owner_id: str=Form(""), trainer_id: str=Form(""), email: str=Form(""), starts_on: str=Form(""),ends_on: str=Form(""),days: int|None=Form(None),years: list[int]=Form(default=[2025,2026]),max_learners:int|None=Form(None),description:str=Form(""),objectives:str=Form(""),draft:bool=Form(False),model:str=Form("blank"),user: User=Depends(get_web_user),db: Session=Depends(get_db)):
    role = _manager(db,request,user,sensitive=bool(trainer_id))
    for value in (owner_id,trainer_id):
        if value and (not value.isascii() or not value.isdecimal() or len(value)>10):
            raise NotAuthorized()
    if model != 'blank' or len(email) > 150:
        raise NotAuthorized()
    # Un délégué ne choisit ni propriétaire ni formateur : son périmètre est fixé par le service.
    if (role == 'admin' and email) or (role == 'delegue' and (owner_id or trainer_id)):
        raise NotAuthorized()
    email = email.strip().lower()
    def provision():
        options=tr.parameters(starts_on=starts_on,ends_on=ends_on,days=days,years=years,max_learners=max_learners,description=description,objectives=objectives,draft=draft)
        if role == 'delegue':
            return tr.create_space(db,user.id,name,kind,None,options=options,owner_email=email or None)
        return tr.create_space(db,user.id,name,kind,int(owner_id) if owner_id else None,trainer_id=int(trainer_id) if trainer_id else None,options=options)
    return _mutate(db,provision,'/formation','Espace pédagogique créé.')


@router.post('/formation/{space_id}/activer')
def activate(space_id:int,request:Request,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _manager(db,request,user)
    return _mutate(db,lambda:tr.activate(db,user.id,space_id),f"/formation?vue=session&session_id={space_id}",'Formation activée.')


@router.post('/formation/{space_id}/contenu')
def update_content(space_id:int,request:Request,description:str=Form(""),objectives:str=Form(""),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _manager(db,request,user)
    return _mutate(db,lambda:tr.update_content(db,user.id,space_id,description,objectives),f"/formation?vue=session&session_id={space_id}",'Paramètres pédagogiques enregistrés.')


@router.post('/formation/{space_id}/membres')
def enroll(request:Request,space_id:int,target_id:str=Form(""),kind:str=Form(...),email:str=Form(""),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    role = _manager(db,request,user,sensitive=(kind == 'trainer'))
    if target_id and (not target_id.isascii() or not target_id.isdecimal() or len(target_id)>10):
        raise NotAuthorized()
    if len(email) > 150:
        raise NotAuthorized()
    if role == 'delegue':
        # Le délégué n'affecte que des stagiaires, par adresse exacte, dans ses propres formations.
        if target_id or kind != 'learner' or not email.strip():
            raise NotAuthorized()
        return _mutate(db,lambda:tr.enroll(db,user.id,space_id,kind='learner',email=email.strip()),f"/formation?vue=session&session_id={space_id}",'Participant affecté.')
    if not target_id:
        raise NotAuthorized()
    return _mutate(db,lambda:tr.enroll(db,user.id,space_id,int(target_id),kind),f"/formation?vue=session&session_id={space_id}",'Participant affecté.')


@router.post('/formation/{space_id}/membres/{target_id}/revoquer')
def revoke(request:Request,space_id:int,target_id:int,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _manager(db,request,user)
    return _mutate(db,lambda:tr.revoke(db,user.id,space_id,target_id),f"/formation?vue=session&session_id={space_id}",
                   'Accès pédagogique révoqué.', notice=lambda: _revocation_notice(db,space_id,target_id))


@router.post('/formation/{space_id}/archiver')
def archive(request:Request,space_id:int,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    return _mutate(db,lambda:tr.archive(db,user.id,space_id),'/formation',
                   'Formation archivée sans suppression.', notice=lambda: _archive_notices(db,space_id))


@router.post('/formation/{space_id}/cloturer')
def close(space_id:int,request:Request,acknowledge_pending:bool=Form(False),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    role = _manager(db,request,user)
    destination = '/formation' if role == 'admin' else f'/formation/{space_id}'
    return _mutate(db,lambda:tr.close(db,user.id,space_id,acknowledge_pending=acknowledge_pending),destination,
                   'Formation clôturée : activités pédagogiques gelées, preuves et résultats conservés.')


@router.post('/formation/habilitations')
def grant_delegation(request:Request,user_id:str=Form(""),days:int=Form(tr.DELEGATION_DEFAULT_DAYS),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    if not user_id.isascii() or not user_id.isdecimal() or len(user_id)>10:
        raise NotAuthorized()
    return _mutate(db,lambda:tr.grant_delegation(db,user.id,int(user_id),days),'/formation?vue=habilitations','Habilitation pédagogique attribuée.')


@router.post('/formation/habilitations/{delegation_id}/revoquer')
def revoke_delegation(delegation_id:int,request:Request,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    return _mutate(db,lambda:tr.revoke_delegation(db,user.id,delegation_id),'/formation?vue=habilitations','Habilitation pédagogique révoquée.')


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
    years = list(db.scalars(select(FiscalYear.year).where(FiscalYear.company_id == s.company_id).order_by(FiscalYear.year)))
    if m.kind == 'trainer' and s.kind == 'individual':
        owner = db.get(User, s.owner_id)
        if owner:
            learners = [(owner.id, owner.full_name)] if tr.effective_roles(db, owner.id, s.company_id) else []
    participants = dict(learners)
    participants.update(names)
    task_map = {t.id: t for t in tasks}
    evidence = {}
    available = {}
    for sub in submissions:
        try:
            evidence[(sub.task_id, sub.user_id)] = tr.submission_evidence(db, s, task_map[sub.task_id], sub, user.id, m.kind)
        except tr.TrainingDenied:
            evidence[(sub.task_id, sub.user_id)] = None
    if m.kind == 'learner':
        for t in tasks:
            if t.work_type == 'entry' and t.id not in by_task:
                try:
                    available[t.id] = tr.eligible_entries(db, s, t, user.id)
                except tr.TrainingDenied:
                    available[t.id] = None
    learner_cases = {}
    if m.kind == 'trainer' and s.kind == 'group':
        learner_cases = {owner: cid for owner, cid in db.execute(select(TrainingSpace.owner_id, TrainingSpace.id).where(TrainingSpace.parent_group_id == s.id))}
    from app.services.lms import session_version
    programme_version = session_version(db, s)
    personal_cases, parent_path = [], None
    if m.kind == "learner":
        visible = tr.visible_spaces(db, user.id)
        for candidate in visible:
            if candidate.parent_group_id == s.id and candidate.owner_id == user.id:
                try:
                    tr.participant(db, user.id, candidate.id, "learner", allow_closed=True)
                    personal_cases.append(candidate)
                except tr.TrainingDenied:
                    pass
            elif candidate.id == s.parent_group_id and s.owner_id == user.id:
                try:
                    tr.participant(db, user.id, candidate.id, "learner", allow_closed=True)
                    parent_path = candidate
                except tr.TrainingDenied:
                    pass
    return render(request,'training_detail.html',user=user,title=s.name,active='formation',space=s,member=m,programme_version=programme_version,personal_cases=personal_cases,parent_path=parent_path,etats=lambda s,m: tr.etats(db,s,m),tasks=tasks,submissions=by_task,names=names,learners=learners,participants=participants,years=years,evidence=evidence,available=available,learner_cases=learner_cases,submitted=len({x.task_id for x in submissions}),reviewed=sum(x.reviewed_at is not None for x in submissions),peut_gerer=tr.can_manage(db,user.id,s),pending_reviews=tr.pending_reviews(db,s.id) if m.kind=='trainer' and not s.draft else 0,cloturee=s.closed_at is not None,now=tr.now())


@router.post('/formation/{space_id}/devoirs')
def task(space_id:int,title:str=Form(...),instructions:str=Form(...),work_type:str=Form("text"),fiscal_year:int|None=Form(None),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    return _mutate(db,lambda:tr.add_task(db,user.id,space_id,title,instructions,work_type,fiscal_year),f'/formation/{space_id}','Devoir publié.')


@router.post('/formation/{space_id}/devoirs/{task_id}/travailler')
def work(space_id:int,task_id:int,request:Request,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    try:
        space, _ = tr.participant(db, user.id, space_id, 'learner')
        task = tr._task(db, space, task_id)
        tr._require(task.work_type == 'entry')
        from app.models.training import TrainingSubmission
        tr._require(db.get(TrainingSubmission, (task_id, user.id)) is None)
        case = tr.learner_case(db, space, user.id)
    except tr.TrainingDenied as exc:
        raise NotAuthorized() from exc
    response = RedirectResponse(f'/ecritures?date_from={task.fiscal_year}-01-01&date_to={task.fiscal_year}-12-31', status_code=303)
    response.set_cookie(COMPANY_COOKIE, str(case.company_id), httponly=True, samesite="lax", secure=not tr.settings.debug)
    response.set_cookie(READ_PERIOD_COOKIE, preference_cookie(request, case.company_id, task.fiscal_year), httponly=True, samesite="lax", secure=not tr.settings.debug)
    return response


@router.post('/formation/{space_id}/devoirs/{task_id}/remise')
def submit(space_id:int,task_id:int,answer:str=Form(...),entry_ids:list[int]=Form(default=[]),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    return _mutate(db,lambda:tr.submit(db,user.id,space_id,task_id,answer,entry_ids),f'/formation/{space_id}','Devoir remis.')


@router.post('/formation/{space_id}/devoirs/{task_id}/remises/{target_id}/evaluation')
def review(space_id:int,task_id:int,target_id:int,score:int=Form(...),feedback:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    return _mutate(db,lambda:tr.review(db,user.id,space_id,task_id,target_id,score,feedback),f'/formation/{space_id}','Évaluation enregistrée.')


@router.post('/formation/{space_id}/dossiers-individuels')
def distribute(space_id:int,learner_id:int=Form(...),name:str=Form(...),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    return _mutate(db,lambda:tr.distribute_case(db,user.id,space_id,learner_id,name),'/formation','Dossier individuel créé.')


@router.post('/formation/invitations')
def invite(request:Request,email:str=Form(...),first_name:str=Form(...),last_name:str=Form(...),kind:str=Form(...),space_id:str=Form(""),space_name:str=Form(""),starts_on:str=Form(""),ends_on:str=Form(""),days:int|None=Form(None),years:list[int]=Form(default=[2025,2026]),description:str=Form(""),objectives:str=Form(""),draft:bool=Form(False),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _manager(db,request,user,sensitive=(kind == 'trainer'))
    if space_id and (not space_id.isascii() or not space_id.isdecimal() or len(space_id)>10):
        raise NotAuthorized()
    options=dict(starts_on=starts_on,ends_on=ends_on,days=days,years=years,description=description,objectives=objectives,draft=draft) if kind=="individual" else None
    response=_mutate(db,lambda:tr.issue_invitation(db,user.id,email,first_name,last_name,kind,int(space_id) if space_id else None,space_name or None,individual_options=options),'/formation?vue=invitations','Invitation enregistrée ; notification mise en file.')
    from app.web.demandes import _chasse_postale
    _chasse_postale(db)
    return response


@router.post('/formation/invitations/{request_id}/revoquer')
def revoke_invitation(request:Request,request_id:int,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _manager(db,request,user)
    return _mutate(db,lambda:tr.revoke_invitation(db,user.id,request_id),'/formation',
                   'Invitation révoquée.', notice=lambda: _invitation_notice(db,request_id))
