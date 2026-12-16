"""Read-only presentation of the existing effective permissions, not an RBAC policy."""
from datetime import datetime, timezone
from sqlalchemy import select
from app.core.workspace_policy import accessible_company_ids, effective_roles, is_platform_admin, _identity
from app.models import COMPTE_STATUT_LABELS
from app.models.training import TrainingMember, TrainingSpace
from app.models.user import ROLE_LABELS
from app.services.workspace_admin import managed_organizations


def account_state(user, moment=None):
    moment = moment or datetime.now(timezone.utc).replace(tzinfo=None)
    state = user.status or 'actif'
    if state == 'actif':
        if not user.is_active:
            state = 'inactif'
        elif user.expires_at is not None and user.expires_at.replace(tzinfo=None) <= moment:
            state = 'expire'
        elif user.created_via_request_id is not None and user.email_verified_at is None:
            state = 'non_verifie'
    return state


def state_label(state):
    return COMPTE_STATUT_LABELS.get(state, {'inactif': 'Inactif', 'non_verifie': 'E-mail non vérifié'}.get(state, state))


def identity_display(db, user):
    state = account_state(user)
    result = {'state': state, 'state_label': state_label(state), 'functions': [], 'roles': [], 'label': '', 'home': 'Tableau de bord'}
    if _identity(db, user.id) is None:
        result['label'] = 'Aucun accès actif — ' + result['state_label']
        return result
    platform = is_platform_admin(db, user.id)
    if platform:
        result['functions'].append('Administrateur plateforme')
    else:
        kinds = {o.kind for o in managed_organizations(db, user.id)}
        for kind, label in [('enterprise', 'Responsable entreprise'), ('cabinet', 'Responsable fiduciaire'), ('legacy', 'Responsable d’organisation')]:
            if kind in kinds:
                result['functions'].append(label)
    ids = accessible_company_ids(db, user.id)
    roles = set()
    training_roles = set()
    pedagogical = list(db.execute(select(TrainingSpace.company_id, TrainingMember.kind).join(TrainingMember, TrainingMember.space_id == TrainingSpace.id).where(TrainingMember.user_id == user.id, TrainingMember.revoked.is_(False), TrainingSpace.company_id.in_(ids))))
    training_ids = {cid for cid, _ in pedagogical}
    for cid, kind in pedagogical:
        if effective_roles(db, user.id, cid):
            training_roles.add(kind)
    if 'trainer' in training_roles:
        result['functions'].append('Formateur')
    if 'learner' in training_roles:
        result['functions'].append('Stagiaire')
    for cid in ids - training_ids:
        roles.update(effective_roles(db, user.id, cid))
    result['roles'] = [ROLE_LABELS.get(code, code) for code in sorted(roles)]
    if 'trainer' in training_roles:
        result['roles'].append('Lecture comptable pédagogique')
    if 'learner' in training_roles:
        result['roles'].append('Comptabilité pédagogique')
    result['label'] = ' · '.join(result['functions'] + ([] if platform else result['roles'])) or 'Utilisateur sans affectation active'
    if not platform and not ids and not result['functions']:
        result['home'] = 'Mon espace'
    return result
