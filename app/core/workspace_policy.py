"""Droits contextuels: la session IAM doit déjà avoir été validée par l'appelant.
Aucun repli vers les rôles historiques. Les lectures sont faites à chaque appel.
"""
from __future__ import annotations
from datetime import datetime, timezone
from sqlalchemy import select
from app.models import Company, Role, User
from app.models.training import TrainingSpace, TrainingMember
from app.models.workspace import Organization, OrganizationMembership, CompanyRoleAssignment, PlatformAdminAssignment


def _identity(db, user_id):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return db.execute(select(User.id, User.is_superadmin).where(
        User.id == user_id, User.is_active.is_(True), User.status == 'actif',
        (User.expires_at.is_(None) | (User.expires_at > now)),
        (User.created_via_request_id.is_(None) | User.email_verified_at.is_not(None)),
    )).one_or_none()


def is_platform_admin(db, user_id):
    identity = _identity(db, user_id)
    return bool(identity and (identity.is_superadmin or db.execute(
        select(PlatformAdminAssignment.user_id).where(PlatformAdminAssignment.user_id == user_id)
    ).scalar_one_or_none() is not None))


def _active_companies():
    return select(Company.id).join(Organization, Organization.id == Company.organization_id).where(
        Company.is_active.is_(True), Organization.is_active.is_(True))


def accessible_company_ids(db, user_id):
    identity = _identity(db, user_id)
    if identity is None:
        return frozenset()
    query = _active_companies()
    if not identity.is_superadmin:
        query = query.join(CompanyRoleAssignment, (CompanyRoleAssignment.company_id == Company.id) & (CompanyRoleAssignment.organization_id == Company.organization_id)).join(
            OrganizationMembership, (OrganizationMembership.organization_id == CompanyRoleAssignment.organization_id) & (OrganizationMembership.user_id == CompanyRoleAssignment.user_id)).where(
            CompanyRoleAssignment.user_id == user_id, OrganizationMembership.is_active.is_(True))
    candidates = frozenset(db.execute(query.distinct()).scalars())
    training_ids = set(db.execute(select(TrainingSpace.company_id).where(TrainingSpace.company_id.in_(candidates))).scalars())
    return frozenset(cid for cid in candidates if cid not in training_ids or effective_roles(db, user_id, cid))


def effective_roles(db, user_id, company_id):
    identity = _identity(db, user_id)
    if identity is None or not db.execute(_active_companies().where(Company.id == company_id)).scalar_one_or_none():
        return frozenset()
    training = db.execute(select(TrainingSpace).where(TrainingSpace.company_id == company_id).execution_options(populate_existing=True)).scalar_one_or_none()
    allowed = None
    if training is not None:
        from app.core.config import settings
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        member = db.get(TrainingMember, (training.id, user_id), populate_existing=True)
        if (not (settings.is_demo or settings.environment == 'test') or training.archived_at is not None
                or training.draft or not training.starts_at <= now < training.ends_at or member is None or member.revoked):
            return frozenset()
        if member.kind == 'learner' and training.kind == 'individual' and training.owner_id == user_id:
            # Seul le dossier comptable individuel du stagiaire autorise la saisie.
            allowed = {'COMPTABLE'}
        elif member.kind in ('learner', 'trainer'):
            # Dossier collectif commun (et dossiers dérivés) : consultation seule, jamais de saisie.
            allowed = {'LECTEUR'}
        else:
            return frozenset()
        if training.parent_group_id is not None:
            parent = db.get(TrainingSpace, training.parent_group_id, populate_existing=True)
            if parent is None or parent.kind != 'group' or parent.parent_group_id is not None:
                return frozenset()
            # L'accès au dossier individuel dérivé suit l'appartenance effective au groupe parent :
            # le stagiaire y est lecteur du collectif, la saisie reste dans son propre dossier.
            parent_member = db.get(TrainingMember, (parent.id, user_id), populate_existing=True)
            if (parent_member is None or parent_member.revoked or parent_member.kind != member.kind
                    or not effective_roles(db, user_id, parent.company_id)):
                return frozenset()
    if identity.is_superadmin and training is None:
        return frozenset(db.execute(select(Role.code)).scalars())
    roles = frozenset(db.execute(select(Role.code).join(CompanyRoleAssignment, CompanyRoleAssignment.role_id == Role.id).join(
        OrganizationMembership, (OrganizationMembership.organization_id == CompanyRoleAssignment.organization_id) & (OrganizationMembership.user_id == CompanyRoleAssignment.user_id)).join(
        Company, (Company.id == CompanyRoleAssignment.company_id) & (Company.organization_id == CompanyRoleAssignment.organization_id)).where(
        CompanyRoleAssignment.user_id == user_id, CompanyRoleAssignment.company_id == company_id, OrganizationMembership.is_active.is_(True))).scalars())
    # Les anciennes affectations collectives portaient COMPTABLE. Les lire
    # comme LECTEUR sans modifier leurs lignes ni autoriser la saisie collective.
    if (training is not None and training.kind == 'group' and member.kind == 'learner'
            and 'COMPTABLE' in roles):
        return frozenset({'LECTEUR'})
    return roles if allowed is None else roles.intersection(allowed)


def can_access(db, user_id, company_id, *required_roles):
    return bool(effective_roles(db, user_id, company_id).intersection(required_roles))


def any_effective_roles(db, user_id):
    return frozenset(code for company_id in accessible_company_ids(db,user_id) for code in effective_roles(db,user_id,company_id))


def grant_company_roles(db, user_id, company_id, codes):
    """Ordinary provisioning cannot grant access to a pedagogical dossier."""
    if db.execute(select(TrainingSpace.id).where(TrainingSpace.company_id == company_id)).scalar_one_or_none() is not None:
        raise ValueError('Affectations pédagogiques réservées au service formation')
    company = db.get(Company, company_id)
    if company is not None and db.get(Organization, company.organization_id).kind != 'legacy':
        raise ValueError('Affectations professionnelles réservées au service organisations')
    _grant_company_roles(db, user_id, company_id, codes)


def _grant_company_roles(db, user_id, company_id, codes):
    """Internal provisioning, caller must authorize and audit the grant."""
    company = db.get(Company, company_id)
    if company is None or not company.is_active:
        raise ValueError('Dossier inactif ou inconnu')
    org = db.execute(select(Organization).where(Organization.id == company.organization_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if org is None or not org.is_active:
        raise ValueError('Organisation inactive ou inconnue')
    roles = list(db.execute(select(Role).where(Role.code.in_(set(codes)))).scalars())
    if {r.code for r in roles} != set(codes) or not roles:
        raise ValueError('Rôles invalides')
    db.flush()
    member = db.get(OrganizationMembership, (company.organization_id, user_id))
    if member is None:
        db.add(OrganizationMembership(organization_id=company.organization_id, user_id=user_id, is_active=True, is_org_admin=False))
        db.flush()
    elif not member.is_active:
        raise ValueError('Appartenance suspendue')
    for role in roles:
        if db.get(CompanyRoleAssignment, (company.id, user_id, role.id)) is None:
            db.add(CompanyRoleAssignment(company_id=company.id, user_id=user_id, role_id=role.id, organization_id=company.organization_id))
    db.flush()
