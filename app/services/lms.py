"""Catalogue central DEMO. TrainingSpace/TrainingMember restent les moteurs uniques."""
from datetime import datetime, timedelta
import json
from sqlalchemy import select, func
from app.models.training import (TrainingSpace, TrainingMember, TrainingProgram,
    TrainingProgramVersion, TrainingModule, TrainingResource, TrainingSessionProgram)
from app.services import training as tr
from app.core.workspace_policy import is_platform_admin
from app.core.audit import log_action


class LmsDenied(ValueError):
    pass


def _require(ok, message="Action pédagogique non autorisée ou données invalides"):
    if not ok:
        raise LmsDenied(message)


def _admin(db, actor):
    _require(tr.enabled() and is_platform_admin(db, actor))


def _audit(db, actor, program_id, action, payload=None):
    log_action(db, action, "TrainingProgram", program_id, user_id=actor, payload=payload)


def list_programs(db, page=1, par_page=50, search=None, *, published_only=False):
    q = select(TrainingProgram).where(TrainingProgram.archived_at.is_(None))
    if published_only:
        q = q.where(select(TrainingProgramVersion.id).where(
            TrainingProgramVersion.program_id == TrainingProgram.id,
            TrainingProgramVersion.is_current.is_(True),
            TrainingProgramVersion.published_at.is_not(None)).exists())
    if search:
        q = q.where(TrainingProgram.name.icontains(search.strip()[:150], autoescape=True))
    page, par_page = max(1, page), max(1, min(par_page, 200))
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    return list(db.scalars(q.order_by(TrainingProgram.id).offset((page-1)*par_page).limit(par_page))), total


def _program(db, program_id, lock=False):
    q = select(TrainingProgram).where(TrainingProgram.id == program_id)
    p = db.scalar(q.with_for_update() if lock else q)
    _require(p is not None and p.archived_at is None)
    return p


def create_program(db, actor_id, name, description="", objectives=""):
    _admin(db, actor_id)
    _require(0 < len(name.strip()) <= 150 and len(description) <= 4000 and len(objectives) <= 4000)
    # Catalogue plateforme, partagé entre organisations fictives indépendantes.
    p = TrainingProgram(organization_id=0, name=name.strip(), description=description.strip(),
                        objectives=objectives.strip(), created_by=actor_id, created_at=tr.now())
    db.add(p); db.flush(); _audit(db, actor_id, p.id, "LMS_PROGRAM_CREATED")
    return p


def create_draft(db, actor_id, program_id, version_number=None):
    _admin(db, actor_id)
    p = _program(db, program_id, True)
    last = db.scalar(select(func.max(TrainingProgramVersion.version_number)).where(TrainingProgramVersion.program_id == p.id)) or 0
    number = last + 1 if version_number is None else version_number
    _require(number > last, "Numéro de version déjà utilisé ou antérieur")
    v = TrainingProgramVersion(program_id=p.id, organization_id=p.organization_id,
        version_number=number, content_json="{}", published_at=None, published_by=None, is_current=False)
    db.add(v); db.flush(); _audit(db, actor_id, p.id, "LMS_VERSION_DRAFT", {"version_id": v.id})
    return v


def _draft(db, version_id):
    v = db.scalar(select(TrainingProgramVersion).where(TrainingProgramVersion.id == version_id).with_for_update().execution_options(populate_existing=True))
    _require(v is not None and v.published_at is None, "Version publiée : créez une nouvelle version.")
    return v


def add_module(db, actor_id, program_version_id, title, position=None):
    _admin(db, actor_id)
    v = _draft(db, program_version_id)
    _require(0 < len(title.strip()) <= 150)
    last = db.scalar(select(func.max(TrainingModule.position)).where(TrainingModule.program_version_id == v.id)) or 0
    position = last + 1 if position is None else position
    _require(position > last)
    m = TrainingModule(program_version_id=v.id, organization_id=v.organization_id, title=title.strip(), position=position)
    db.add(m); db.flush()
    return m


def add_resource(db, actor_id, module_id, title, kind, content=None, position=None):
    _admin(db, actor_id)
    m = db.get(TrainingModule, module_id)
    _require(m is not None)
    _draft(db, m.program_version_id)
    _require(0 < len(title.strip()) <= 150 and kind in ("document", "link", "activity"))
    _require(content is None or len(content) <= 16000)
    if kind == "link":
        from urllib.parse import urlsplit
        try:
            u = urlsplit(content or "")
            _require(u.scheme == "https" and bool(u.hostname) and not u.username and not u.password, "Lien HTTPS requis")
        except ValueError as exc:
            raise LmsDenied("Lien HTTPS invalide") from exc
    last = db.scalar(select(func.max(TrainingResource.position)).where(TrainingResource.module_id == m.id)) or 0
    position = last + 1 if position is None else position
    _require(position > last)
    r = TrainingResource(module_id=m.id, organization_id=m.organization_id, title=title.strip(), kind=kind, content=content, position=position)
    db.add(r); db.flush()
    return r


def version_content(db, v):
    modules = list(db.scalars(select(TrainingModule).where(TrainingModule.program_version_id == v.id).order_by(TrainingModule.position, TrainingModule.id)))
    resources = list(db.scalars(select(TrainingResource).where(TrainingResource.module_id.in_([m.id for m in modules])).order_by(TrainingResource.position, TrainingResource.id)))
    grouped = {}
    for r in resources:
        grouped.setdefault(r.module_id, []).append(r)
    return [(m, grouped.get(m.id, [])) for m in modules]


def publish_draft(db, actor_id, version_id):
    _admin(db, actor_id)
    v = db.get(TrainingProgramVersion, version_id)
    _require(v is not None)
    _program(db, v.program_id, True)
    v = _draft(db, version_id)
    content = version_content(db, v)
    _require(bool(content), "Ajoutez au moins un module avant publication.")
    current = db.scalar(select(TrainingProgramVersion).where(TrainingProgramVersion.program_id == v.program_id, TrainingProgramVersion.is_current.is_(True)))
    _require(current is None or v.version_number > current.version_number, "Version antérieure à la version courante.")
    if current:
        current.is_current = False
        db.flush()
    v.content_json = json.dumps({"modules": [{"title": m.title, "resources": [{"title": r.title, "kind": r.kind, "content": r.content} for r in rs]} for m, rs in content]}, ensure_ascii=False)
    v.published_at, v.published_by, v.is_current = tr.now(), actor_id, True
    db.flush(); _audit(db, actor_id, v.program_id, "LMS_VERSION_PUBLISHED", {"version_id": v.id})
    return v


def create_session_from_program(db, actor_id, program_id, name, starts_on=None, ends_on=None,
                                years=(2025, 2026), max_learners=None, description="", objectives="", *, trainer_id=None, draft=True):
    tr.scope(db, actor_id)
    p = _program(db, program_id, True)
    v = db.scalar(select(TrainingProgramVersion).where(TrainingProgramVersion.program_id == p.id,
        TrainingProgramVersion.is_current.is_(True), TrainingProgramVersion.published_at.is_not(None)))
    _require(v is not None, "Aucune version publiée.")
    if isinstance(starts_on, datetime) and isinstance(ends_on, datetime):
        _require(starts_on.tzinfo is None and ends_on.tzinfo is None and ends_on > tr.now()
                 and timedelta(0) < ends_on-starts_on <= timedelta(days=365))
        options = tr.parameters(years=years, max_learners=max_learners, description=description, objectives=objectives, draft=draft)
        options.update(start=starts_on, end=ends_on)
    else:
        options = tr.parameters(starts_on=starts_on or "", ends_on=ends_on or "", years=years, max_learners=max_learners,
                                description=description, objectives=objectives, draft=draft)
    s = tr.create_space(db, actor_id, name, "group", trainer_id=trainer_id, options=options)
    db.add(TrainingSessionProgram(space_id=s.id, version_id=v.id)); db.flush()
    tr._audit(db, "LMS_SESSION_VERSION_BOUND", s, actor_id, {"version_id": v.id})
    return s, p, v


def session_version(db, s):
    link = db.get(TrainingSessionProgram, s.parent_group_id or s.id)
    return db.get(TrainingProgramVersion, link.version_id) if link else None


def enroll_participant(db, actor_id, space_id, user_id=None, program_id=None, *, email=None):
    # Pas de second moteur : droits, capacité, verrou, invitation et provisionnement restent dans training.
    role, delegation = tr.scope(db, actor_id)
    s = tr._space(db, space_id, lock=True)
    tr._manage(db, actor_id, s, role, delegation)
    v = session_version(db, s)
    _require(v is not None and (program_id is None or v.program_id == program_id))
    try:
        tr.enroll(db, actor_id, space_id, user_id, "learner", email=email)
    except tr.TrainingDenied as exc:
        raise LmsDenied(str(exc)) from exc
    db.flush()
    if user_id is None:
        user_id = tr._pedagogical_identity(db, email).id
    return db.get(TrainingMember, (space_id, user_id))


def program_summary(db, program_id):
    p = _program(db, program_id)
    versions = list(db.scalars(select(TrainingProgramVersion).where(TrainingProgramVersion.program_id == p.id).order_by(TrainingProgramVersion.version_number)))
    sessions = list(db.scalars(select(TrainingSpace).join(TrainingSessionProgram, TrainingSessionProgram.space_id == TrainingSpace.id)
        .join(TrainingProgramVersion, TrainingProgramVersion.id == TrainingSessionProgram.version_id).where(TrainingProgramVersion.program_id == p.id).order_by(TrainingSpace.id)))
    return p, versions, sessions
