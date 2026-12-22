"""Provisionnement et suivi pédagogiques. Toutes les mutations sont transactionnelles.
L'identité IAM reste indépendante. Aucun dossier réel ou historique n'est recyclé.
"""
from datetime import date, datetime, time, timedelta, timezone
import json
from sqlalchemy import select, func
from app.core.config import settings
from app.core.audit import log_action
from app.core.workspace_policy import _identity, _grant_company_roles, effective_roles, any_effective_roles, is_platform_admin
from app.db.seed import create_company, get_or_create_fiscal_year
from app.models import Company, User, PlatformAdminAssignment, FiscalYear, Entry
from app.models.training import (TrainingSpace, TrainingMember, TrainingTask, TrainingSubmission,
                                TrainingSubmissionEntry, TrainingInvitation, TrainingTrainerDelegation)
from app.models.workspace import Organization


class TrainingDenied(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def enabled():
    return settings.is_demo or settings.environment == 'test'


def _require(condition):
    if not condition:
        raise TrainingDenied('Action pédagogique non autorisée ou données invalides')


def _text(value, limit):
    value = value.strip()
    _require(0 < len(value) <= limit)
    return value


def _admin(db, actor_id):
    _require(enabled() and is_platform_admin(db, actor_id))


def _target(db, actor_id, user_id):
    _require(actor_id != user_id and _identity(db, user_id) is not None)
    target = db.get(User, user_id)
    _require(not target.is_superadmin and db.get(PlatformAdminAssignment, user_id) is None)
    return target


DELEGATION_MAX_DAYS = 180
DELEGATION_DEFAULT_DAYS = 30


def _delegation_row(db, user_id, *, lock=False):
    stmt = select(TrainingTrainerDelegation).where(
        TrainingTrainerDelegation.user_id == user_id,
        TrainingTrainerDelegation.revoked_at.is_(None),
        TrainingTrainerDelegation.expires_at > now(),
    ).order_by(TrainingTrainerDelegation.id.desc()).limit(1).execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


def active_delegation(db, user_id, *, lock=False):
    """Habilitation pédagogique effective : identité active, non révoquée, non expirée, environnement qualifié."""
    if not enabled() or _identity(db, user_id) is None:
        return None
    return _delegation_row(db, user_id, lock=lock)


def scope(db, actor_id):
    """Rôle effectif de gestion : 'admin' (plateforme) ou 'delegue' (habilitation active), sinon refus."""
    _require(enabled())
    if is_platform_admin(db, actor_id):
        return 'admin', None
    delegation = active_delegation(db, actor_id, lock=True)
    _require(delegation is not None)
    return 'delegue', delegation


def _manage(db, actor_id, s, role, delegation):
    """Un délégué n'agit que sur les formations dont il est formateur responsable."""
    if role == 'delegue':
        _require(s.archived_at is None and s.responsible_trainer_id == actor_id)
        m = db.get(TrainingMember, (s.id, actor_id), populate_existing=True)
        _require(m is not None and m.kind == 'trainer' and not m.revoked)


def can_manage(db, actor_id, s):
    if not enabled() or s.archived_at is not None:
        return False
    if is_platform_admin(db, actor_id):
        return True
    if active_delegation(db, actor_id) is None or s.responsible_trainer_id != actor_id:
        return False
    m = db.get(TrainingMember, (s.id, actor_id), populate_existing=True)
    return bool(m is not None and m.kind == 'trainer' and not m.revoked)


def managed_spaces(db, actor_id):
    """Formations dont l'identité est formateur responsable, brouillons et clôturées inclus."""
    if not enabled() or _identity(db, actor_id) is None:
        return []
    return list(db.scalars(select(TrainingSpace).where(
        TrainingSpace.responsible_trainer_id == actor_id, TrainingSpace.archived_at.is_(None)).order_by(TrainingSpace.id)))


def _space(db, space_id, lock=False):
    stmt = select(TrainingSpace).where(TrainingSpace.id == space_id).execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    s = db.execute(stmt).scalar_one_or_none()
    _require(s is not None)
    return s


def _pedagogical_identity(db, email):
    """Identité pédagogique existante, résolue par adresse exacte, sans annuaire exposé."""
    from app.services.mailer import valid_email
    email = (email or '').strip().lower()
    _require(bool(email) and len(email) <= 150 and valid_email(email))
    identity = db.execute(select(User).where(func.lower(User.email) == email).limit(1)).scalar_one_or_none()
    _require(identity is not None and _identity(db, identity.id) is not None)
    _require(not identity.is_superadmin and db.get(PlatformAdminAssignment, identity.id) is None)
    _require(db.scalar(select(TrainingMember.space_id).where(TrainingMember.user_id == identity.id).limit(1)) is not None)
    return identity


def grant_delegation(db, actor_id, user_id, days=DELEGATION_DEFAULT_DAYS):
    """Attribution explicite par un administrateur plateforme, bornée dans le temps."""
    _admin(db, actor_id)
    _require(type(days) is int and 1 <= days <= DELEGATION_MAX_DAYS)
    _target(db, actor_id, user_id)
    db.execute(select(User.id).where(User.id == user_id).with_for_update())
    _require(db.scalar(_delegation_candidates_query().where(User.id == user_id)) is not None)
    _require(_delegation_row(db, user_id, lock=True) is None)
    moment = now()
    row = TrainingTrainerDelegation(user_id=user_id, granted_by=actor_id, granted_at=moment,
                                    expires_at=moment + timedelta(days=days))
    db.add(row); db.flush()
    log_action(db, 'TRAINING_DELEGATION_GRANTED', 'TrainingTrainerDelegation', row.id, user_id=actor_id,
               payload={'user_id': user_id, 'days': days, 'expires_at': row.expires_at.isoformat()})
    return row


def revoke_delegation(db, actor_id, delegation_id):
    """Révocation immédiate : les invitations encore en attente de cet émetteur sont invalidées."""
    from app.models import AccountRequest, DEMANDE_EXPIREE, DEMANDE_INVITATION_EMISE
    _admin(db, actor_id)
    row = db.execute(select(TrainingTrainerDelegation).where(TrainingTrainerDelegation.id == delegation_id)
                     .with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    _require(row is not None and row.revoked_at is None and row.expires_at > now())
    moment = now()
    row.revoked_at = moment; row.revoked_by = actor_id
    pending = list(db.execute(select(AccountRequest).join(TrainingInvitation, TrainingInvitation.request_id == AccountRequest.id).where(
        TrainingInvitation.issued_by_delegation_id == row.id, AccountRequest.status == DEMANDE_INVITATION_EMISE,
        AccountRequest.created_user_id.is_(None), AccountRequest.invitation_token_hash.is_not(None))
        .with_for_update().execution_options(populate_existing=True)).scalars())
    for request in pending:
        request.status = DEMANDE_EXPIREE; request.invitation_token_hash = None; request.updated_at = moment
    db.flush()
    log_action(db, 'TRAINING_DELEGATION_REVOKED', 'TrainingTrainerDelegation', row.id, user_id=actor_id,
               payload={'user_id': row.user_id, 'pending_invitations': len(pending)})
    return row


def delegation_rows(db):
    """Historique lisible des habilitations pour l'administration plateforme."""
    rows = list(db.execute(select(TrainingTrainerDelegation, User).join(User, User.id == TrainingTrainerDelegation.user_id)
                           .order_by(TrainingTrainerDelegation.id.desc()).limit(100)))
    moment = now()
    result = []
    for row, identity in rows:
        if row.revoked_at is not None:
            state = 'révoquée'
        elif row.expires_at <= moment:
            state = 'expirée'
        elif _identity(db, row.user_id) is None:
            state = 'suspendue (identité inactive)'
        elif not enabled():
            state = 'inactive (environnement non qualifié)'
        else:
            state = 'active'
        result.append((row, identity.full_name, identity.email, state))
    return result


def delegation_rows_paginated(db, page: int = 1, par_page: int = 50):
    """Historique lisible des habilitations, paginé côté serveur (bornage des requêtes SQL)."""
    base = select(TrainingTrainerDelegation, User).join(User, User.id == TrainingTrainerDelegation.user_id).order_by(TrainingTrainerDelegation.id.desc())
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    page = max(1, int(page))
    par_page = max(1, min(int(par_page), 200))
    offset = (page - 1) * par_page
    rows = list(db.execute(base.offset(offset).limit(par_page)))
    moment = now()
    result = []
    for row, identity in rows:
        if row.revoked_at is not None:
            state = 'révoquée'
        elif row.expires_at <= moment:
            state = 'expirée'
        elif _identity(db, row.user_id) is None:
            state = 'suspendue (identité inactive)'
        elif not enabled():
            state = 'inactive (environnement non qualifié)'
        else:
            state = 'active'
        result.append((row, identity.full_name, identity.email, state))
    return result, total


def _delegation_candidates_query():
    # Ne pas confondre COMPTABLE pédagogique et habilitation sur un dossier métier.
    from app.models import Role
    from app.models.workspace import CompanyRoleAssignment, OrganizationMembership
    metier = select(CompanyRoleAssignment.user_id).join(
        Role, Role.id == CompanyRoleAssignment.role_id).join(
        Company, (Company.id == CompanyRoleAssignment.company_id) & (Company.organization_id == CompanyRoleAssignment.organization_id)).join(
        Organization, Organization.id == Company.organization_id).join(
        OrganizationMembership, (OrganizationMembership.organization_id == CompanyRoleAssignment.organization_id) &
            (OrganizationMembership.user_id == CompanyRoleAssignment.user_id)).where(
        Role.code != "LECTEUR", Company.is_active.is_(True), Organization.is_active.is_(True),
        OrganizationMembership.is_active.is_(True),
        ~select(TrainingSpace.id).where(TrainingSpace.company_id == Company.id).exists())
    return select(User).where(User.is_active.is_(True), User.status == 'actif', User.is_superadmin.is_(False),
        (User.expires_at.is_(None) | (User.expires_at > now())),
        (User.created_via_request_id.is_(None) | User.email_verified_at.is_not(None)),
        ~User.id.in_(select(PlatformAdminAssignment.user_id)), ~User.id.in_(metier))


def delegation_candidates(db):
    return [(u.id, u.full_name, u.email) for u in db.scalars(_delegation_candidates_query().order_by(User.full_name, User.id))]


def delegation_candidates_paginated(db, page: int = 1, par_page: int = 50):
    page, par_page = max(1,page), max(1,min(par_page,200))
    q = _delegation_candidates_query()
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = db.scalars(q.order_by(User.full_name, User.id).offset((page-1)*par_page).limit(par_page))
    return [(u.id,u.full_name,u.email) for u in rows],total


def _open(space):
    return not space.draft and space.archived_at is None and space.starts_at <= now() < space.ends_at


def _enrollable(space):
    return space.archived_at is None and now() < space.ends_at


def parameters(*, starts_on="", ends_on="", days=None, years=(2025, 2026), max_learners=None, description="", objectives="", draft=False):
    """Dates calendaires UTC, date de fin incluse; seuls les exercices qualifiés sont proposés."""
    moment = now()
    try:
        start = datetime.combine(date.fromisoformat(starts_on), time.min) if starts_on else moment
        end = datetime.combine(date.fromisoformat(ends_on) + timedelta(days=1), time.min) if ends_on else start + timedelta(days=settings.formation_days if days is None else days)
    except (ValueError, TypeError, OverflowError) as exc:
        raise TrainingDenied("Dates ou durée invalides") from exc
    _require(end > moment and start < end and end-start <= timedelta(days=365))
    _require(bool(years) and set(years) <= {2025, 2026})
    _require(max_learners is None or (type(max_learners) is int and 1 <= max_learners <= 500))
    _require(len(description.strip()) <= 4000 and len(objectives.strip()) <= 4000)
    return dict(start=start, end=end, years=sorted(set(years)), max_learners=max_learners, description=description.strip(), objectives=objectives.strip(), draft=draft)


ENREGISTRE_LABELS = {"brouillon": "Brouillon", "publie": "Publié", "archive": "Archivé"}
OPERATIONNEL_LABELS = {"non_ouvert": "Non ouvert (brouillon)", "planifie": "Planifié",
                       "ouvert": "Ouvert", "termine": "Terminé", "archive": "Archivé",
                       "cloture": "Clôturée (lecture seule)",
                       "indisponible": "Dossier ou organisation indisponible",
                       "parent_indisponible": "Groupe parent indisponible",
                       "ferme": "Formation indisponible dans cet environnement"}
DROIT_LABELS = {"aucun": "Aucun accès", "revoque": "Accès révoqué",
                "suspendu": "Accès suspendu (conditions non remplies)",
                "formateur": "Accès formateur actif", "stagiaire": "Accès stagiaire actif"}


def _operationnel(db, space, moment):
    """Etat opérationnel de l'espace, sans confondre les droits individuels."""
    if space.archived_at is not None:
        return "archive"
    if moment >= space.ends_at:
        return "termine"
    if space.draft:
        return "non_ouvert"
    if moment < space.starts_at:
        return "planifie"
    if space.closed_at is not None:
        return "cloture"
    if not enabled():
        return "ferme"
    company = db.get(Company, space.company_id)
    org = db.get(Organization, space.organization_id)
    if not company or not company.is_active or not org or not org.is_active or company.organization_id != org.id:
        return "indisponible"
    if space.parent_group_id is not None:
        parent = db.get(TrainingSpace, space.parent_group_id)
        if (parent is None or parent.kind != "group" or parent.parent_group_id is not None
                or _operationnel(db, parent, moment) != "ouvert"):
            return "parent_indisponible"
    return "ouvert"


def etats(db, space, membre=None):
    """Affichage fidèle à l'autorisation réelle; aucune mutation ni nouveau droit."""
    enregistre = "archive" if space.archived_at is not None else ("brouillon" if space.draft else "publie")
    operationnel = _operationnel(db, space, now())
    if membre is None or membre.space_id != space.id:
        droit = "aucun"
    elif membre.revoked:
        droit = "revoque"
    elif operationnel != "ouvert" or not effective_roles(db, membre.user_id, space.company_id):
        droit = "suspendu"
    else:
        droit = "formateur" if membre.kind == "trainer" else "stagiaire"
    label = DROIT_LABELS[droit]
    if droit == 'suspendu':
        if operationnel != 'ouvert':
            label = {
                'archive': 'Accès fermé — formation archivée',
                'termine': 'Accès terminé',
                'planifie': 'Accès à venir',
                'non_ouvert': 'Accès non ouvert — brouillon',
                'cloture': 'Accès en lecture seule — formation clôturée',
                'parent_indisponible': 'Accès fermé — groupe parent indisponible',
            }.get(operationnel, 'Accès indisponible — ' + OPERATIONNEL_LABELS[operationnel])
        else:
            from app.services.identity_display import account_state, state_label
            identite = db.get(User, membre.user_id)
            state = account_state(identite) if identite is not None else 'inactif'
            label = 'Accès indisponible — compte ' + state_label(state).lower() if state != 'actif' else 'Accès indisponible — habilitation non effective'
    return {"enregistre": enregistre, "enregistre_label": ENREGISTRE_LABELS[enregistre],
            "operationnel": operationnel, "operationnel_label": OPERATIONNEL_LABELS[operationnel],
            "droit": droit, "droit_label": label,
            "droit_effectif": droit in ("formateur", "stagiaire")}


def droits_effectifs(db, space, membres):
    """Comptage des habilitations effectives, pas des seuls liens enregistrés."""
    membres = [m[0] if isinstance(m, tuple) else m for m in membres]
    membres = [m for m in membres if m.space_id == space.id]
    ouvert = _operationnel(db, space, now()) == "ouvert"
    revoques = sum(bool(m.revoked) for m in membres)
    actifs = sum(not m.revoked and ouvert and bool(effective_roles(db, m.user_id, space.company_id)) for m in membres)
    return {"actifs": actifs, "suspendus": len(membres)-actifs-revoques,
            "revoques": revoques, "total": len(membres), "ouvert": ouvert}


def status(space):
    # Contrat historique : statut local enregistré, non utilisé comme droit effectif.
    if space.archived_at: return "Archivé"
    if now() >= space.ends_at: return "Terminé"
    if space.draft: return "Brouillon"
    if now() < space.starts_at: return "Planifié"
    return "Actif"


def _audit(db, action, s, actor, payload=None):
    log_action(db, action, 'TrainingSpace', s.id, user_id=actor, company_id=s.company_id, payload=payload)


def _enroll(db, actor_id, s, user_id, kind):
    _target(db, actor_id, user_id)
    if s.parent_group_id is not None:
        # Le dossier dérivé suit l'appartenance au groupe parent, y compris avant son ouverture
        # (brouillon/planifié) : les droits comptables effectifs restent, eux, conditionnés à l'ouverture.
        parent_member = db.get(TrainingMember, (s.parent_group_id, user_id), populate_existing=True)
        _require(parent_member is not None and parent_member.kind == kind and not parent_member.revoked)
    _require(_enrollable(s) and s.closed_at is None and kind in ('learner', 'trainer'))
    if kind == 'learner' and s.max_learners is not None:
        count = db.scalar(select(func.count()).select_from(TrainingMember).where(TrainingMember.space_id == s.id, TrainingMember.kind == 'learner', TrainingMember.revoked.is_(False)))
        _require(count < s.max_learners)
    _require(kind != 'learner' or s.kind == 'group' or s.owner_id == user_id)
    _require(s.owner_id != user_id or kind == 'learner')
    _require(db.get(TrainingMember, (s.id, user_id)) is None)
    db.add(TrainingMember(space_id=s.id, user_id=user_id, kind=kind))
    if kind == 'trainer' and s.responsible_trainer_id is None:
        s.responsible_trainer_id = user_id
    _grant_company_roles(db, user_id, s.company_id,
                         ['COMPTABLE' if kind == 'learner' and s.kind == 'individual' else 'LECTEUR'])
    _audit(db, 'TRAINING_MEMBER_ADDED', s, actor_id, {'user_id': user_id, 'kind': kind})
    if s.kind == 'group':
        if kind == 'learner':
            # Affectation effective : le moteur unique provisionne le dossier comptable individuel.
            _provision_case(db, s, user_id, actor_id=actor_id, origin='affectation')
        else:
            for case in db.scalars(select(TrainingSpace).where(TrainingSpace.parent_group_id == s.id)
                                   .with_for_update().execution_options(populate_existing=True)):
                _attach_case_trainer(db, case, user_id, actor_id, 'groupe')


def _attach_trainer(db, actor_id, s):
    """Auto-assignation du formateur habilité comme responsable pédagogique de sa propre formation."""
    _require(s.kind in ('group', 'individual') and s.responsible_trainer_id is None and s.closed_at is None)
    _require(db.get(TrainingMember, (s.id, actor_id)) is None)
    db.add(TrainingMember(space_id=s.id, user_id=actor_id, kind='trainer'))
    s.responsible_trainer_id = actor_id
    _grant_company_roles(db, actor_id, s.company_id, ['LECTEUR'])
    _audit(db, 'TRAINING_MEMBER_ADDED', s, actor_id, {'user_id': actor_id, 'kind': 'trainer', 'reason': 'habilitation'})


def create_space(db, actor_id, name, kind, owner_id=None, *, trainer_id=None, options=None, owner_email=None, invited_identity=False):
    role, delegation = scope(db, actor_id)
    name = _text(name, 150)
    _require(kind in ('individual', 'group'))
    _require(trainer_id is None or (role == 'admin' and not invited_identity))
    if invited_identity:
        _require(role == 'delegue' and kind == 'individual' and owner_id is not None and owner_email is None)
    elif role == 'delegue':
        _require(owner_id is None)
        if owner_email is not None:
            _require(kind == 'individual')
            owner_id = _pedagogical_identity(db, owner_email).id
    else:
        _require(owner_email is None)
    _require((kind == 'individual') == (owner_id is not None))
    if owner_id is not None:
        _target(db, actor_id, owner_id)
    options = options or parameters()
    if kind == "group" and options["max_learners"] is None:
        options["max_learners"] = settings.default_formation_capacity
    _require(kind == "group" or options["max_learners"] is None)
    if trainer_id is not None:
        _target(db, actor_id, trainer_id)
        _require(trainer_id != owner_id)
    s = _new_space(db, actor_id, name, kind, owner_id, options=options)
    if role == 'delegue':
        _attach_trainer(db, actor_id, s)
    elif trainer_id is not None:
        _enroll(db, actor_id, s, trainer_id, "trainer")
    return s


def _new_space(db, actor_id, name, kind, owner_id, parent=None, options=None):
    # No legacy dossier is cloned or reused.
    if parent is not None:
        years = list(db.scalars(select(FiscalYear.year).where(FiscalYear.company_id==parent.company_id).order_by(FiscalYear.year)))
        _require(bool(years))
        options = dict(start=now(), end=parent.ends_at, years=years, max_learners=None, description=parent.description, objectives=parent.objectives, draft=False)
    options = options or parameters()
    c = create_company(db, 'FORMATION FICTIVE - ' + name, year=options['years'][0], require_ice=False)
    for year in options['years'][1:]:
        get_or_create_fiscal_year(db, c, year)
    s = TrainingSpace(organization_id=c.organization_id, company_id=c.id, name=name, kind=kind,
                      owner_id=owner_id, parent_group_id=parent.id if parent else None, starts_at=options['start'],
                      ends_at=options['end'], created_by=actor_id, max_learners=options['max_learners'],
                      description=options['description'], objectives=options['objectives'], draft=options['draft'])
    db.add(s); db.flush()
    _audit(db, 'TRAINING_SPACE_CREATED', s, actor_id, {'kind': kind})
    if owner_id is not None:
        _enroll(db, actor_id, s, owner_id, 'learner')
    return s


def activate(db, actor_id, space_id):
    role, delegation = scope(db, actor_id)
    s = _space(db, space_id, lock=True)
    _manage(db, actor_id, s, role, delegation)
    _require(s.draft and _enrollable(s) and s.closed_at is None)
    s.draft = False
    db.flush()
    _audit(db, 'TRAINING_SPACE_ACTIVATED', s, actor_id, {'role': role})


def update_content(db, actor_id, space_id, description, objectives):
    role, delegation = scope(db, actor_id)
    s = _space(db, space_id, lock=True)
    _manage(db, actor_id, s, role, delegation)
    _require(_enrollable(s) and s.closed_at is None and len(description.strip()) <= 4000 and len(objectives.strip()) <= 4000)
    s.description, s.objectives = description.strip(), objectives.strip()
    db.flush()
    _audit(db, 'TRAINING_SPACE_CONTENT_UPDATED', s, actor_id, {'role': role})


def _pending_reviews(db, space_id):
    return db.scalar(select(func.count()).select_from(TrainingSubmission).join(
        TrainingTask, TrainingTask.id == TrainingSubmission.task_id).where(
        TrainingTask.space_id == space_id, TrainingSubmission.reviewed_at.is_(None))) or 0


def pending_reviews(db, space_id):
    """Remises en attente de correction dans la formation et ses dossiers individuels dérivés."""
    s = _space(db, space_id)
    children = list(db.scalars(select(TrainingSpace.id).where(TrainingSpace.parent_group_id == s.id)))
    return _pending_reviews(db, s.id) + sum(
        _pending_reviews(db, cid) for cid in children
        if db.get(TrainingSpace, cid, populate_existing=True).closed_at is None)


def close(db, actor_id, space_id, *, acknowledge_pending=False):
    """Clôture pédagogique distincte de l'archive : consultation seule, preuves et résultats conservés.

    Aucune clôture silencieuse : si des remises restent à corriger, la reconnaissance explicite
    est obligatoire. Les dossiers individuels dérivés d'un groupe suivent la même clôture.
    """
    role, delegation = scope(db, actor_id)
    s = _space(db, space_id, lock=True)
    _manage(db, actor_id, s, role, delegation)
    _require(not s.draft and s.archived_at is None and s.closed_at is None and now() < s.ends_at)
    children = list(db.scalars(select(TrainingSpace).where(
        TrainingSpace.parent_group_id == s.id).with_for_update().execution_options(populate_existing=True)))
    # Ne jamais réécrire la clôture d'un dossier déjà clôturé.
    targets = [s] + [c for c in children if c.closed_at is None]
    counts = {t.id: _pending_reviews(db, t.id) for t in targets}
    pending = sum(counts.values())
    _require(type(acknowledge_pending) is bool and (pending == 0 or acknowledge_pending))
    moment = now()
    for target in targets:
        _require(target.closed_at is None)
        target.closed_at = moment; target.closed_by = actor_id; target.closed_pending = counts[target.id]
    db.flush()
    _audit(db, 'TRAINING_SPACE_CLOSED', s, actor_id, {'role': role, 'pending_reviews': pending,
                                                     'acknowledged': pending > 0, 'children': [c.id for c in children]})
    return pending


def _default_case_name(group, learner):
    """Nom du dossier fictif individuel généré automatiquement (borné à 150 caractères)."""
    return _text((f"{group.name} — dossier individuel — {learner.full_name or 'Stagiaire'}")[:150], 150)


def _group_case(db, group_id, learner_id, *, lock=False):
    """Dossier individuel dérivé d'un groupe pour un stagiaire ; ne crée jamais rien ici."""
    stmt = select(TrainingSpace).where(
        TrainingSpace.parent_group_id == group_id, TrainingSpace.owner_id == learner_id,
    ).order_by(TrainingSpace.id).limit(1).execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


def _attach_case_trainer(db, case, trainer_id, actor_id, origin):
    """Rattache un formateur du groupe à un dossier individuel dérivé (lecture seule)."""
    member = db.get(TrainingMember, (case.id, trainer_id), populate_existing=True)
    if member is not None:
        _require(member.kind == 'trainer' and not member.revoked)
        return False
    parent_member = db.get(TrainingMember, (case.parent_group_id, trainer_id), populate_existing=True)
    _require(parent_member is not None and parent_member.kind == 'trainer' and not parent_member.revoked)
    db.add(TrainingMember(space_id=case.id, user_id=trainer_id, kind='trainer'))
    _grant_company_roles(db, trainer_id, case.company_id, ['LECTEUR'])
    _audit(db, 'TRAINING_MEMBER_ADDED', case, actor_id, {'user_id': trainer_id, 'kind': 'trainer', 'origin': origin})
    return True


def _provision_case(db, group, learner_id, *, actor_id, name=None, origin='affectation'):
    """Moteur unique de provisionnement automatique des dossiers comptables individuels.

    Appelé à l'affectation effective d'un stagiaire (administration plateforme ou formateur
    habilité), à l'acceptation valide d'une invitation, et pour le rattrapage explicite.
    Atomique dans la transaction appelante (aucun commit interne) et sans doublon : un dossier
    déjà provisionné est réutilisé tel quel, sous la contrainte unique (groupe, stagiaire).
    """
    from app.models import User
    _require(group.kind == 'group' and group.parent_group_id is None and group.closed_at is None and _enrollable(group))
    learner = db.get(User, learner_id)
    _require(learner is not None and _identity(db, learner_id) is not None)
    membership = db.get(TrainingMember, (group.id, learner_id), populate_existing=True)
    _require(membership is not None and membership.kind == 'learner' and not membership.revoked)
    existing = _group_case(db, group.id, learner_id, lock=True)
    if existing is not None:
        _require(existing.kind == 'individual')
        return existing, False
    label = _text(name, 150) if name is not None else _default_case_name(group, learner)
    case = _new_space(db, actor_id, label, 'individual', learner_id, parent=group)
    # Tous les formateurs du groupe, y compris ceux affectés avant le stagiaire,
    # doivent pouvoir corriger ses preuves ; toujours en lecture seule.
    trainers = list(db.scalars(select(TrainingMember.user_id).where(
        TrainingMember.space_id == group.id, TrainingMember.kind == 'trainer',
        TrainingMember.revoked.is_(False)).order_by(TrainingMember.user_id)))
    for tutor in trainers:
        _attach_case_trainer(db, case, tutor, actor_id, origin)
    _audit(db, 'TRAINING_CASE_DISTRIBUTED', case, actor_id,
           {'parent_group_id': group.id, 'learner_id': learner_id, 'origin': origin})
    return case, True


def distribute_case(db, actor_id, group_id, learner_id, name):
    """Rattrapage idempotent d'un dossier individuel : même moteur unique, jamais de doublon."""
    parent, _ = participant(db, actor_id, group_id, 'trainer', lock=True)
    _require(parent.kind == 'group' and parent.parent_group_id is None)
    participant(db, learner_id, group_id, 'learner')
    case, _ = _provision_case(db, parent, learner_id, actor_id=actor_id, name=name, origin='distribution')
    return case


def enroll(db, actor_id, space_id, user_id=None, kind='learner', *, email=None):
    """Affectation ciblée : admin par identité, délégué par adresse exacte d'une identité pédagogique."""
    role, delegation = scope(db, actor_id)
    s = _space(db, space_id, lock=True)
    _manage(db, actor_id, s, role, delegation)
    _require(s.closed_at is None)
    if role == 'delegue':
        _require(kind == 'learner' and user_id is None and email is not None and s.kind == 'group')
        user_id = _pedagogical_identity(db, email).id
    _require(user_id is not None)
    _enroll(db, actor_id, s, user_id, kind)


def revoke(db, actor_id, space_id, user_id):
    """Révocation d'accès avec traçabilité ; le délégué ne peut révoquer que des stagiaires de son périmètre."""
    role, delegation = scope(db, actor_id)
    s = _space(db, space_id, lock=True)
    _manage(db, actor_id, s, role, delegation)
    _require(s.closed_at is None)
    m = db.get(TrainingMember, (space_id, user_id), populate_existing=True)
    _require(m is not None and not m.revoked)
    _require(role == 'admin' or m.kind == 'learner')
    m.revoked = True
    if s.responsible_trainer_id == user_id:
        s.responsible_trainer_id = None
    children = []
    if s.kind == 'group' and m.kind == 'learner':
        for child in db.scalars(select(TrainingSpace).where(
                TrainingSpace.parent_group_id == s.id, TrainingSpace.owner_id == user_id)
                .with_for_update().execution_options(populate_existing=True)):
            cm = db.get(TrainingMember, (child.id, user_id), populate_existing=True)
            if cm is not None and not cm.revoked:
                cm.revoked = True
                children.append(child.id)
    db.flush()
    _audit(db, 'TRAINING_MEMBER_REVOKED', s, actor_id, {'user_id': user_id, 'role': role,
                                                       **({'children': children} if children else {})})


def archive(db, actor_id, space_id):
    _admin(db, actor_id)
    s = _space(db, space_id, lock=True)
    _require(s.archived_at is None)
    s.archived_at = now()
    db.flush()
    _audit(db, 'TRAINING_SPACE_ARCHIVED', s, actor_id)


def participant(db, actor_id, space_id, kind=None, lock=False, *, allow_closed=False):
    """Accès à un espace : les mutations exigent une formation non clôturée, la lecture peut rester ouverte."""
    _require(enabled())
    s = _space(db, space_id, lock=lock)
    m = db.get(TrainingMember, (space_id, actor_id), populate_existing=True)
    _require(_open(s) and (allow_closed or s.closed_at is None) and m is not None and not m.revoked and (kind is None or m.kind == kind))
    _require(bool(effective_roles(db, actor_id, s.company_id)))
    return s, m


def visible_spaces(db, actor_id):
    if not enabled() or _identity(db, actor_id) is None:
        return []
    if is_platform_admin(db, actor_id):
        return list(db.scalars(select(TrainingSpace).order_by(TrainingSpace.id)))
    spaces = db.scalars(select(TrainingSpace).join(TrainingMember, TrainingMember.space_id == TrainingSpace.id).where(TrainingMember.user_id == actor_id, TrainingMember.revoked.is_(False))).all()
    return [s for s in spaces if _open(s) and effective_roles(db, actor_id, s.company_id)]


def visible_spaces_paginated(db, actor_id, page: int = 1, par_page: int = 50, *, search="", state="", include_managed=False):
    """Filter before counting; preserve the existing effective-role authority."""
    if not enabled() or _identity(db, actor_id) is None:
        return [], 0
    page, par_page = max(1, page), max(1, min(par_page, 200))
    moment = now()
    term = search.strip()[:150]
    if is_platform_admin(db, actor_id):
        q = select(TrainingSpace)
        if term:
            ref = term.upper().removeprefix("FOR-")
            match = TrainingSpace.name.icontains(term, autoescape=True) | select(TrainingMember.space_id).join(
                User,User.id==TrainingMember.user_id).where(TrainingMember.space_id==TrainingSpace.id,
                User.full_name.icontains(term,autoescape=True)).exists()
            if ref.isascii() and ref.isdecimal() and len(ref) <= 9:
                match = match | (TrainingSpace.id == int(ref))
                if len(ref)==4:
                    match = match | select(FiscalYear.id).where(FiscalYear.company_id==TrainingSpace.company_id,
                        FiscalYear.year==int(ref)).exists()
            q = q.where(match)
        if state == "archive":
            q = q.where(TrainingSpace.archived_at.is_not(None))
        elif state == "brouillon":
            q = q.where(TrainingSpace.archived_at.is_(None), TrainingSpace.draft.is_(True))
        elif state == "ouvert":
            q = q.where(TrainingSpace.archived_at.is_(None), TrainingSpace.closed_at.is_(None),
                        TrainingSpace.draft.is_(False), TrainingSpace.starts_at <= moment, TrainingSpace.ends_at > moment)
        elif state == "cloture":
            q = q.where(TrainingSpace.archived_at.is_(None), TrainingSpace.closed_at.is_not(None))
        total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
        return list(db.scalars(q.order_by(TrainingSpace.id.desc()).offset((page-1)*par_page).limit(par_page))), total
    rows = {s.id: s for s in visible_spaces(db, actor_id)}
    if include_managed and active_delegation(db, actor_id) is not None:
        rows.update({s.id: s for s in managed_spaces(db, actor_id) if can_manage(db, actor_id, s)})
    rows = sorted(rows.values(), key=lambda s: s.id, reverse=True)
    if term:
        rows = [s for s in rows if term.casefold() in s.name.casefold() or term.casefold() in f"for-{s.id:06d}"]
    if state:
        rows = [s for s in rows if (
            (state == "archive" and s.archived_at is not None) or
            (state == "brouillon" and s.archived_at is None and s.draft) or
            (state == "ouvert" and _open(s) and s.closed_at is None) or
            (state == "cloture" and s.archived_at is None and s.closed_at is not None))]
    return rows[(page-1)*par_page:page*par_page], len(rows)


def add_task(db, actor_id, space_id, title, instructions, work_type="text", fiscal_year=None):
    s, _ = participant(db, actor_id, space_id, 'trainer', lock=True)
    _require(work_type in ('text', 'entry'))
    if work_type == 'entry':
        _require(isinstance(fiscal_year, int) and db.scalar(select(FiscalYear.id).where(
            FiscalYear.company_id == s.company_id, FiscalYear.year == fiscal_year)) is not None)
    else:
        fiscal_year = None
    t = TrainingTask(work_type=work_type, fiscal_year=fiscal_year, space_id=s.id, title=_text(title, 150), instructions=_text(instructions, 8000), created_by=actor_id, created_at=now())
    db.add(t); db.flush()
    _audit(db, 'TRAINING_TASK_CREATED', s, actor_id, {'task_id': t.id})
    return t


def _task(db, s, task_id):
    t = db.get(TrainingTask, task_id, populate_existing=True)
    _require(t is not None and t.space_id == s.id)
    return t


def learner_case(db, space, learner_id, *, allow_closed=False):
    """Never resolve a peer's company or the collective accounting dossier."""
    participant(db, learner_id, space.id, 'learner', allow_closed=allow_closed)
    case = space if space.kind == 'individual' else db.scalar(select(TrainingSpace).where(
        TrainingSpace.parent_group_id == space.id, TrainingSpace.owner_id == learner_id))
    _require(case is not None and case.kind == 'individual' and case.owner_id == learner_id)
    participant(db, learner_id, case.id, 'learner', allow_closed=allow_closed)
    return case


def entry_query(case, task, learner_id):
    return select(Entry).join(FiscalYear, FiscalYear.id == Entry.fiscal_year_id).where(
        Entry.company_id == case.company_id, FiscalYear.company_id == case.company_id,
        FiscalYear.year == task.fiscal_year, Entry.created_by == learner_id,
        Entry.status == 'validated', Entry.validated_at.is_not(None))


def eligible_entries(db, space, task, learner_id):
    case = learner_case(db, space, learner_id, allow_closed=True)
    return case, list(db.scalars(entry_query(case, task, learner_id).order_by(
        Entry.entry_date.desc(), Entry.id.desc()).limit(200)))


def submission_evidence(db, space, task, sub, viewer_id, viewer_kind):
    # A parent trainer must ALSO hold effective read rights to the individual case.
    participant(db, viewer_id, space.id, viewer_kind, allow_closed=True)
    if viewer_kind == 'learner':
        _require(sub.user_id == viewer_id)
    if task.work_type != 'entry':
        return []
    case = learner_case(db, space, sub.user_id, allow_closed=True)
    participant(db, viewer_id, case.id, viewer_kind, allow_closed=True)
    ids = list(db.scalars(select(TrainingSubmissionEntry.entry_id).where(
        TrainingSubmissionEntry.task_id == task.id, TrainingSubmissionEntry.user_id == sub.user_id)))
    entries = list(db.scalars(entry_query(case, task, sub.user_id).where(Entry.id.in_(ids)).order_by(Entry.id)))
    _require(bool(ids) and len(entries) == len(ids))
    return entries


def submit(db, actor_id, space_id, task_id, answer, entry_ids=()):
    s, _ = participant(db, actor_id, space_id, 'learner', lock=True)
    task = _task(db, s, task_id)
    _require(db.get(TrainingSubmission, (task_id, actor_id)) is None)
    ids = tuple(entry_ids)
    _require(len(ids) <= 20 and len(set(ids)) == len(ids))
    if task.work_type == 'entry':
        _require(bool(ids))
        case = learner_case(db, s, actor_id)
        found = set(db.scalars(entry_query(case, task, actor_id).with_only_columns(Entry.id).where(Entry.id.in_(ids))))
        _require(found == set(ids))
    else:
        _require(not ids)
    sub = TrainingSubmission(task_id=task_id, user_id=actor_id, answer=_text(answer, 12000), submitted_at=now())
    db.add(sub); db.flush()
    for entry_id in ids:
        db.add(TrainingSubmissionEntry(task_id=task_id, user_id=actor_id, entry_id=entry_id))
    db.flush()
    _audit(db, 'TRAINING_TASK_SUBMITTED', s, actor_id, {'task_id': task_id, 'entry_ids': list(ids)})
    return sub


def review(db, actor_id, space_id, task_id, user_id, score, feedback):
    s, _ = participant(db, actor_id, space_id, 'trainer', lock=True)
    _require(s.responsible_trainer_id == actor_id)
    task = _task(db, s, task_id)
    sub = db.get(TrainingSubmission, (task_id, user_id), populate_existing=True)
    _require(sub is not None and sub.reviewed_at is None and isinstance(score, int) and 0 <= score <= 20)
    if task.work_type == 'entry':
        submission_evidence(db, s, task, sub, actor_id, 'trainer')
    sub.score = score; sub.feedback = _text(feedback, 8000); sub.reviewed_by = actor_id; sub.reviewed_at = now()
    db.flush()
    _audit(db, 'TRAINING_TASK_REVIEWED', s, actor_id, {'task_id': task_id, 'user_id': user_id})


def activity_summary(db, actor_id, space_id):
    s, m = participant(db, actor_id, space_id, allow_closed=True)
    tasks = db.scalar(select(func.count(TrainingTask.id)).where(TrainingTask.space_id == s.id))
    stmt = select(func.count(TrainingSubmission.task_id), func.count(TrainingSubmission.reviewed_at)).join(TrainingTask, TrainingTask.id == TrainingSubmission.task_id).where(TrainingTask.space_id == s.id)
    if m.kind == 'learner':
        stmt = stmt.where(TrainingSubmission.user_id == actor_id)
    submitted, reviewed = db.execute(stmt).one()
    pending = submitted - reviewed if m.kind == 'trainer' else tasks - submitted
    return {'kind': m.kind, 'pending': pending, 'reviewed': reviewed, 'tasks': tasks}


def task_view(db, actor_id, space_id):
    s, m = participant(db, actor_id, space_id, allow_closed=True)
    tasks = list(db.scalars(select(TrainingTask).where(TrainingTask.space_id == s.id).order_by(TrainingTask.id)))
    stmt = select(TrainingSubmission).join(TrainingTask, TrainingTask.id == TrainingSubmission.task_id).where(TrainingTask.space_id == s.id)
    if m.kind == 'learner':
        stmt = stmt.where(TrainingSubmission.user_id == actor_id)
    submissions = list(db.scalars(stmt.order_by(TrainingSubmission.task_id, TrainingSubmission.user_id)))
    return s, m, tasks, submissions


def issue_invitation(db, actor_id, email, first_name, last_name, kind, space_id=None, space_name=None, *, individual_options=None):
    """Invitation privée dans l'IAM existant. Admin plateforme ou formateur délégué dans son périmètre."""
    from app.models import AccountRequest, DEMANDE_KIND_FORMATION, DEMANDE_INVITATION_EMISE
    from app.services import account_requests as iam, mail_content
    from app.services.mailer import valid_email, queue_email
    role, delegation = scope(db, actor_id)
    email = _text(email, 150).lower()
    _require(valid_email(email))
    first_name = _text(first_name, 80); last_name = _text(last_name, 80)
    _require(kind in ('individual', 'learner', 'trainer'))
    _require(role == 'admin' or kind != 'trainer')
    _require(1 <= settings.invitation_hours <= 24)
    if kind == 'individual':
        _require(space_id is None)
        space_name = _text(space_name or '', 150)
        company_name = space_name
        if individual_options is not None:
            _require(parameters(**individual_options)['max_learners'] is None)
    else:
        _require(individual_options is None)
        _require(space_id is not None and not space_name)
        s = _space(db, space_id, lock=True)
        _require(_enrollable(s) and s.closed_at is None and s.parent_group_id is None and (kind != 'learner' or s.kind == 'group'))
        if role == 'delegue':
            _manage(db, actor_id, s, role, delegation)
        company_name = s.name
        space_name = None
    iam._verrou_email(db,email)
    _require(not iam._compte_existant(db,email))
    _require(db.scalar(select(AccountRequest.id).where(AccountRequest.email==email, AccountRequest.status==DEMANDE_INVITATION_EMISE,
        AccountRequest.invitation_token_hash.is_not(None), AccountRequest.invitation_expires_at >= now()).limit(1)) is None)
    token = iam.new_token()
    request = AccountRequest(kind=DEMANDE_KIND_FORMATION,first_name=first_name,last_name=last_name,company_name=company_name,email=email,
        motif='Invitation pédagogique administrative',consentement=False,status=DEMANDE_INVITATION_EMISE,
        invitation_token_hash=iam.token_hash(token),invitation_expires_at=now()+timedelta(hours=settings.invitation_hours),
        assigned_roles='[]',assigned_company_ids='[]',decided_by=actor_id,decided_at=now())
    db.add(request); db.flush()
    db.add(TrainingInvitation(request_id=request.id,kind=kind,space_id=space_id,space_name=space_name,options_json=json.dumps(individual_options) if individual_options is not None else None,
                              issued_by_delegation_id=delegation.id if role == 'delegue' else None)); db.flush()
    subject, text, html = mail_content.invitation(first_name,token,'Formateur' if kind=='trainer' else 'Stagiaire')
    queue_email(db,to_email=email,subject=subject,body_text=text,body_html=html,kind='invitation',dedupe_key=f'invit-demande-{request.id}')
    log_action(db,'TRAINING_INVITATION_ISSUED','AccountRequest',request.id,user_id=actor_id,payload={'kind':kind,'space_id':space_id,'role':role,'delegation_id':delegation.id if role == 'delegue' else None})
    # Plain token is not returned to the interface; existing transactional outbox delivers it.
    return request


def _assert_issuer(db, actor_id, invitation):
    """Revalidation de l'émetteur à l'acceptation : droits effectifs, périmètre et habilitation courants.

    Une invitation émise sous une habilitation révoquée ou expirée reste invalide pour toujours.
    """
    if invitation.issued_by_delegation_id is None:
        _admin(db, actor_id)
        return 'admin'
    _require(enabled() and _identity(db, actor_id) is not None and not is_platform_admin(db, actor_id))
    row = db.execute(select(TrainingTrainerDelegation).where(TrainingTrainerDelegation.id == invitation.issued_by_delegation_id)
                     .with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    _require(row is not None and row.user_id == actor_id and row.revoked_at is None and row.expires_at > now())
    if invitation.space_id is not None:
        s = _space(db, invitation.space_id)
        _require(s.archived_at is None and s.closed_at is None and s.responsible_trainer_id == actor_id)
        m = db.get(TrainingMember, (s.id, actor_id), populate_existing=True)
        _require(m is not None and m.kind == 'trainer' and not m.revoked)
    return 'delegue'


def accept_invitation(db, request, invitation, password_hash):
    """Called only by IAM after token lock, status and expiry checks."""
    from app.models import DEMANDE_KIND_FORMATION, DEMANDE_INVITATION_EMISE
    from app.services import account_requests as iam
    _require(request.kind==DEMANDE_KIND_FORMATION and request.status==DEMANDE_INVITATION_EMISE and request.created_user_id is None)
    _require(request.decided_by is not None and request.assigned_roles=='[]' and request.assigned_company_ids=='[]')
    issuer_role = _assert_issuer(db, request.decided_by, invitation)
    if invitation.kind=='individual':
        _require(invitation.space_id is None and bool(invitation.space_name))
    else:
        _require(invitation.kind in ('learner','trainer') and invitation.space_id is not None and invitation.space_name is None)
        s = _space(db,invitation.space_id,lock=True)
        _require(_enrollable(s) and s.closed_at is None and s.parent_group_id is None and (invitation.kind!='learner' or s.kind=='group'))
        # Revérifier le responsable et son appartenance après verrouillage du groupe,
        # car une révocation administrative peut intervenir avant ce verrou.
        if issuer_role == 'delegue':
            _assert_issuer(db, request.decided_by, invitation)
    iam._verrou_email(db,request.email)
    _require(not iam._compte_existant(db,request.email))
    user=User(email=request.email,full_name=f'{request.first_name} {request.last_name}'[:150],password_hash=password_hash,
              is_superadmin=False,status='actif',email_verified_at=now(),created_via_request_id=request.id)
    db.add(user); db.flush()
    if invitation.kind=='individual':
        options=parameters(**json.loads(invitation.options_json)) if invitation.options_json else None
        s=create_space(db,request.decided_by,invitation.space_name,'individual',user.id,options=options,
                       invited_identity=(issuer_role == 'delegue'))
        invitation.space_id=s.id
    else:
        # Acceptation valide d'une invitation stagiaire : le moteur unique de provisionnement
        # crée le dossier comptable individuel dans la même transaction (aucun doublon possible).
        _enroll(db,request.decided_by,s,user.id,invitation.kind)
    # Expiration is scoped to the space; no global privileges or legacy associations.
    request.invitation_token_hash=None;request.created_user_id=user.id
    db.flush()
    _audit(db,'TRAINING_INVITATION_ACCEPTED',s,user.id,{'request_id':request.id})
    return request,user


def revoke_invitation(db,actor_id,request_id):
    from app.models import AccountRequest, DEMANDE_INVITATION_EMISE, DEMANDE_EXPIREE
    role, delegation = scope(db, actor_id)
    request=db.execute(select(AccountRequest).where(AccountRequest.id==request_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    invitation = db.get(TrainingInvitation, request_id, populate_existing=True)
    _require(request is not None and invitation is not None and request.status==DEMANDE_INVITATION_EMISE and request.created_user_id is None and request.invitation_token_hash is not None)
    if role == 'delegue':
        _require(invitation.issued_by_delegation_id == delegation.id)
        if invitation.space_id is not None:
            _manage(db, actor_id, _space(db, invitation.space_id), role, delegation)
    request.status=DEMANDE_EXPIREE;request.invitation_token_hash=None;request.updated_at=now()
    db.flush()
    log_action(db,'TRAINING_INVITATION_REVOKED','AccountRequest',request.id,user_id=actor_id,payload={'role':role})
