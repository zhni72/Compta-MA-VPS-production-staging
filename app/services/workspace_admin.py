"""Administration contextuelle. Les mutations sont atomiques et auditées.

Un administrateur d'organisation gère uniquement les membres déjà rattachés
par la plateforme, et les rôles non ADMIN. Aucun changement IAM global.
"""
from sqlalchemy import select
from app.models import Company, User, Role
from app.models.workspace import Organization, OrganizationMembership, CompanyRoleAssignment, PlatformAdminAssignment
from app.core.workspace_policy import is_platform_admin, _identity
from app.core.audit import log_action
from app.models.training import TrainingSpace

class WorkspaceDenied(ValueError):
    pass


def managed_organizations(db, actor_id):
    if _identity(db, actor_id) is None:
        return []
    stmt = select(Organization).where(Organization.is_active.is_(True), ~Organization.id.in_(select(TrainingSpace.organization_id)))
    if not is_platform_admin(db, actor_id):
        stmt = stmt.join(OrganizationMembership, OrganizationMembership.organization_id == Organization.id).where(
            OrganizationMembership.user_id == actor_id, OrganizationMembership.is_active.is_(True),
            OrganizationMembership.is_org_admin.is_(True))
    return list(db.execute(stmt.order_by(Organization.name, Organization.id)).scalars())


def may_administer_organization(db, actor_id, org_id):
    return any(o.id == org_id for o in managed_organizations(db, actor_id))


def _scope(db, actor_id, org_id):
    # Toutes les mutations de cette organisation utilisent le même verrou.
    # Sous PostgreSQL, sérialise délégations et révocations concurrentes.
    org = db.execute(select(Organization).where(Organization.id == org_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if org is None or not may_administer_organization(db, actor_id, org_id):
        raise WorkspaceDenied('Organisation non autorisée')
    if org.kind != 'legacy':
        from app.core.config import settings
        if not (settings.is_demo or settings.environment == 'test'):
            raise WorkspaceDenied('Organisation professionnelle fermée dans cet environnement')
    return is_platform_admin(db, actor_id)


def _target(db, actor_id, target_id, platform):
    if actor_id == target_id:
        raise WorkspaceDenied('Auto-attribution interdite')
    target = db.get(User, target_id)
    if target is None or target.is_superadmin or db.get(PlatformAdminAssignment, target_id) is not None:
        raise WorkspaceDenied('Compte non administrable dans cet espace')
    return target


def organization_members(db, actor_id, org_id):
    if not may_administer_organization(db, actor_id, org_id):
        raise WorkspaceDenied('Organisation non autorisée')
    return list(db.execute(select(OrganizationMembership, User.id, User.full_name, User.email).join(
        User, User.id == OrganizationMembership.user_id).where(OrganizationMembership.organization_id == org_id).order_by(User.id)).all())


def set_membership(db, actor_id, org_id, target_id, *, active, org_admin=False):
    if not _scope(db, actor_id, org_id):
        raise WorkspaceDenied('Rattachement et délégation réservés à la plateforme')
    _target(db, actor_id, target_id, True)
    if org_admin and not active:
        raise WorkspaceDenied('Une délégation exige une appartenance active')
    m = db.get(OrganizationMembership, (org_id, target_id))
    before = None if m is None else {'active':m.is_active,'org_admin':m.is_org_admin}
    if m is None:
        m = OrganizationMembership(organization_id=org_id, user_id=target_id)
        db.add(m)
    org = db.get(Organization, org_id)
    if org.kind != 'legacy':
        if active and _identity(db, target_id) is None:
            raise WorkspaceDenied('Compte inactif ou non utilisable')
        if not active:
            # Retirer les rôles contextuels pour éviter une réactivation implicite.
            previous = list(db.scalars(select(CompanyRoleAssignment).where(CompanyRoleAssignment.organization_id==org_id, CompanyRoleAssignment.user_id==target_id)))
            for assignment in previous:
                db.delete(assignment)
            if before is not None:
                before['removed_assignments'] = [{'company_id':a.company_id,'role_id':a.role_id} for a in previous]
    m.is_active = bool(active)
    m.is_org_admin = bool(org_admin)
    db.flush()
    log_action(db, 'WORKSPACE_MEMBERSHIP_SET', 'OrganizationMembership', target_id, user_id=actor_id,
        organization_id=org_id, payload={'before':before,'active':m.is_active,'org_admin':m.is_org_admin})
    return m


def replace_company_roles(db, actor_id, org_id, company_id, target_id, codes):
    platform = _scope(db, actor_id, org_id)
    _target(db, actor_id, target_id, platform)
    c = db.get(Company, company_id)
    if c is None or c.organization_id != org_id or not c.is_active:
        raise WorkspaceDenied('Dossier non autorisé')
    m = db.get(OrganizationMembership, (org_id, target_id))
    if m is None or not m.is_active or (m.is_org_admin and not platform):
        raise WorkspaceDenied('Membre non administrable')
    codes = set(codes)
    roles = list(db.execute(select(Role).where(Role.code.in_(codes))).scalars())
    if {r.code for r in roles} != codes:
        raise WorkspaceDenied('Rôle inconnu')
    previous = list(db.execute(select(CompanyRoleAssignment, Role.code).join(Role, Role.id == CompanyRoleAssignment.role_id).where(
        CompanyRoleAssignment.company_id == company_id, CompanyRoleAssignment.organization_id == org_id,
        CompanyRoleAssignment.user_id == target_id)).all())
    old = {code for _,code in previous}
    if not platform and ('ADMIN' in codes or 'ADMIN' in old):
        raise WorkspaceDenied('Le rôle ADMIN dossier est réservé à la plateforme')
    if db.get(Organization, org_id).kind != 'legacy':
        if codes and _identity(db,target_id) is None:
            raise WorkspaceDenied('Compte inactif ou non utilisable')
        if not platform and 'EXPERT_COMPTABLE' in (codes | old):
            raise WorkspaceDenied('Le rôle expert-comptable est réservé à la plateforme')
    for assignment,code in previous:
        if code not in codes:
            db.delete(assignment)
    for role in roles:
        if role.code not in old:
            db.add(CompanyRoleAssignment(company_id=company_id,organization_id=org_id,user_id=target_id,role_id=role.id))
    db.flush()
    log_action(db, 'WORKSPACE_ROLES_SET','CompanyRoleAssignment',target_id,user_id=actor_id,
        company_id=company_id,payload={'before':sorted(old),'after':sorted(codes)})
