"""Interface de formation, mutations protégées par le CSRF global et IAM existants."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.workspace_policy import is_platform_admin
from app.db.session import get_db
from app.models import User, AccountRequest, UserSession, UserTotp, FiscalYear
from app.models.training import TrainingMember, TrainingInvitation, TrainingAdminGrant, TrainingSpace, TrainingTrainerDelegation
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
    return RedirectResponse('/formation', status_code=303)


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


@router.get('/formation', response_class=HTMLResponse)
def index(request: Request, user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    if not tr.enabled():
        raise NotAuthorized()
    platform = is_platform_admin(db, user.id)
    spaces = tr.visible_spaces(db, user.id)
    users = []
    members = {}
    invitations = []
    delegations = []
    candidats = []
    gestion = []
    habilite = False
    if platform:
        users = list(db.scalars(select(User).where(User.is_active.is_(True), User.status == 'actif').order_by(User.full_name)))
        users = [u for u in users if u.id != user.id and not is_platform_admin(db,u.id)]
        invitations = list(db.execute(select(AccountRequest, TrainingInvitation).join(TrainingInvitation, TrainingInvitation.request_id==AccountRequest.id).order_by(AccountRequest.id.desc()).limit(200)))
        for m, name in db.execute(select(TrainingMember, User.full_name).join(User, User.id == TrainingMember.user_id)):
            members.setdefault(m.space_id, []).append((m,name))
        delegations = tr.delegation_rows(db)
        candidats = tr.delegation_candidates(db)
    else:
        habilite = tr.active_delegation(db, user.id) is not None
        if habilite:
            miennes = set(db.scalars(select(TrainingTrainerDelegation.id).where(TrainingTrainerDelegation.user_id == user.id)))
            for s in tr.managed_spaces(db, user.id):
                m = db.get(TrainingMember, (s.id, user.id), populate_existing=True)
                lignes = []
                if s.kind == 'group' and s.closed_at is None:
                    lignes = list(db.execute(select(TrainingMember, User.full_name).join(User, User.id == TrainingMember.user_id).where(TrainingMember.space_id == s.id, TrainingMember.kind == 'learner', TrainingMember.revoked.is_(False)).order_by(User.full_name)))
                gestion.append({'space': s, 'etat': tr.etats(db, s, m),
                                'pending': tr.pending_reviews(db, s.id) if not s.draft and s.closed_at is None else 0,
                                'members': lignes})
            invitations = list(db.execute(select(AccountRequest, TrainingInvitation).join(TrainingInvitation, TrainingInvitation.request_id==AccountRequest.id).where(TrainingInvitation.issued_by_delegation_id.in_(miennes)).order_by(AccountRequest.id.desc()).limit(50))) if miennes else []
    confirmed = False
    if platform:
        try:
            confirmed = _recent(db, request, user)
        except NotAuthorized:
            pass
    years = {}
    for cid, year in db.execute(select(FiscalYear.company_id, FiscalYear.year).where(FiscalYear.company_id.in_([x.company_id for x in spaces])).order_by(FiscalYear.year)):
        years.setdefault(cid, []).append(year)
    active_learners = {s.id: sum(m.kind == "learner" and bool(tr.effective_roles(db, m.user_id, s.company_id)) for m, _ in members.get(s.id, [])) for s in spaces} if platform else {}
    training_summary = {}
    if not platform:
        for space in spaces:
            try:
                training_summary[space.id] = tr.activity_summary(db, user.id, space.id)
            except tr.TrainingDenied:
                continue
        spaces = [space for space in spaces if space.id in training_summary]
    return render(request,'training_index.html' ,user=user,title='Formation',active='formation',platform=platform,spaces=spaces,users=users,members=members,invitations=invitations,delegations=delegations,candidats=candidats,gestion=gestion,habilite=habilite,now=tr.now(),confirmed=confirmed,years=years,formation_days=tr.settings.formation_days,status=tr.status,etats=lambda s, m=None: tr.etats(db,s,m),droits=lambda s, ms: tr.droits_effectifs(db,s,ms),active_learners=active_learners,training_summary=training_summary)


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
    return _mutate(db,lambda:tr.activate(db,user.id,space_id),'/formation','Formation activée.')


@router.post('/formation/{space_id}/contenu')
def update_content(space_id:int,request:Request,description:str=Form(""),objectives:str=Form(""),user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _manager(db,request,user)
    return _mutate(db,lambda:tr.update_content(db,user.id,space_id,description,objectives),'/formation','Paramètres pédagogiques enregistrés.')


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
        return _mutate(db,lambda:tr.enroll(db,user.id,space_id,kind='learner',email=email.strip()),'/formation','Participant affecté.')
    if not target_id:
        raise NotAuthorized()
    return _mutate(db,lambda:tr.enroll(db,user.id,space_id,int(target_id),kind),'/formation','Participant affecté.')


@router.post('/formation/{space_id}/membres/{target_id}/revoquer')
def revoke(request:Request,space_id:int,target_id:int,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _manager(db,request,user)
    return _mutate(db,lambda:tr.revoke(db,user.id,space_id,target_id),'/formation',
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
    return _mutate(db,lambda:tr.grant_delegation(db,user.id,int(user_id),days),'/formation','Habilitation pédagogique attribuée.')


@router.post('/formation/habilitations/{delegation_id}/revoquer')
def revoke_delegation(delegation_id:int,request:Request,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _sensitive(db,request,user)
    return _mutate(db,lambda:tr.revoke_delegation(db,user.id,delegation_id),'/formation','Habilitation pédagogique révoquée.')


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
    return render(request,'training_detail.html',user=user,title=s.name,active='formation',space=s,member=m,programme_version=programme_version,etats=lambda s,m: tr.etats(db,s,m),tasks=tasks,submissions=by_task,names=names,learners=learners,participants=participants,years=years,evidence=evidence,available=available,learner_cases=learner_cases,submitted=len({x.task_id for x in submissions}),reviewed=sum(x.reviewed_at is not None for x in submissions),peut_gerer=tr.can_manage(db,user.id,s),pending_reviews=tr.pending_reviews(db,s.id) if m.kind=='trainer' and not s.draft else 0,cloturee=s.closed_at is not None,now=tr.now())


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
    response=_mutate(db,lambda:tr.issue_invitation(db,user.id,email,first_name,last_name,kind,int(space_id) if space_id else None,space_name or None,individual_options=options),'/formation','Invitation enregistrée ; notification mise en file.')
    from app.web.demandes import _chasse_postale
    _chasse_postale(db)
    return response


@router.post('/formation/invitations/{request_id}/revoquer')
def revoke_invitation(request:Request,request_id:int,user:User=Depends(get_web_user),db:Session=Depends(get_db)):
    _manager(db,request,user)
    return _mutate(db,lambda:tr.revoke_invitation(db,user.id,request_id),'/formation',
                   'Invitation révoquée.', notice=lambda: _invitation_notice(db,request_id))
