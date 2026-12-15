"""WORKSPACE-03 — provisionnement privé, sans inscription publique ni droits implicites.
Les mutations sont auditées; l'appelant valide la transaction. DEMO/test uniquement.
"""
from datetime import date, timedelta
from sqlalchemy import select, func
from app.core.audit import log_action
from app.core.config import settings
from app.core.workspace_policy import is_platform_admin, _identity, _grant_company_roles
from app.db.seed import create_company, get_or_create_fiscal_year
from app.models import AccountRequest, Company, User, Role, DEMANDE_INVITATION_EMISE, DEMANDE_EXPIREE
from app.models.user import ROLE_LABELS
from app.models.workspace import Organization, OrganizationMembership, ProfessionalInvitation, CompanyRoleAssignment
from app.models.training import TrainingSpace
from app.services import account_requests as iam, workspace_admin as ws, mail_content
from app.services.mailer import valid_email, queue_email
from app.services.workspace_admin import WorkspaceDenied

KINDS = {'enterprise', 'cabinet'}
ORDINARY_ROLES = {'LECTEUR', 'COMPTABLE', 'CAISSIER', 'COMMERCIAL'}
INVITABLE_ROLES = ORDINARY_ROLES | {'EXPERT_COMPTABLE'}
KIND = 'professional'


def enabled():
    return settings.is_demo or settings.environment == 'test'


def require(condition, message):
    if not condition:
        raise WorkspaceDenied(message)


def text(value, maxlen, field):
    value = (value or '').strip()
    require(0 < len(value) <= maxlen, f'{field} : renseignez une valeur valide (maximum {maxlen} caractères).')
    return value


def scope(db, actor_id, org_id):
    require(enabled(), 'Provisionnement professionnel fermé dans cet environnement.')
    platform = ws._scope(db, actor_id, org_id)
    org = db.get(Organization, org_id, populate_existing=True)
    require(org.kind in KINDS, 'Organisation professionnelle requise.')
    return org, platform


def create_organization(db, actor_id, name, kind):
    require(enabled() and is_platform_admin(db, actor_id), 'Création réservée à la plateforme.')
    require(kind in KINDS, 'Type d’organisation invalide.')
    org = Organization(name=text(name, 180, 'Nom'), kind=kind)
    db.add(org); db.flush()
    log_action(db, 'PRO_ORGANIZATION_CREATED', 'Organization', org.id, user_id=actor_id, organization_id=org.id, payload={'kind':kind})
    return org


def company_in_scope(db, org, cid):
    company = db.get(Company, cid, populate_existing=True)
    require(company is not None and company.organization_id == org.id and company.is_active, 'Dossier non autorisé ou inactif.')
    require(db.scalar(select(TrainingSpace.id).where(TrainingSpace.company_id == cid)) is None, 'Dossier non autorisé.')
    return company


def create_dossier(db, actor_id, org_id, name, years, vat_regime, ice=None, legal_form=None, fiscal_id=None, rc=None, city=None, constitution=None, exploitation=None):
    org, _ = scope(db, actor_id, org_id)
    name = text(name, 180, 'Raison sociale')
    require(years and len(years) <= 3 and all(type(y) is int and 2000 <= y <= 2100 for y in years), 'Sélectionnez un à trois exercices valides.')
    require(vat_regime in {'mensuel','trimestriel'}, 'Régime TVA invalide.')
    ice = (ice or '').strip() or None
    require(ice is None or (ice.isascii() and ice.isdigit() and len(ice)==15), 'ICE : 15 chiffres requis si renseigné.')
    fiscal_id = (fiscal_id or '').strip() or None
    require(fiscal_id is None or (fiscal_id.isascii() and fiscal_id.isdigit() and len(fiscal_id) in (7,8)), 'Identifiant fiscal : 7 ou 8 chiffres requis si renseigné.')
    require(db.scalar(select(Company.id).where(Company.organization_id==org.id,func.lower(Company.name)==name.lower()).limit(1)) is None, 'Un dossier de même nom existe déjà dans cette organisation.')
    if ice is not None:
        require(db.scalar(select(Company.id).where(Company.organization_id==org.id,Company.ice==ice).limit(1)) is None, 'Un dossier avec cet ICE existe déjà dans cette organisation.')
    fields = {}
    for key, value, limit in [('legal_form',legal_form,40),('fiscal_id',fiscal_id,20),('rc',rc,30),('city',city,80)]:
        fields[key] = text(value,limit,key) if value and value.strip() else None
    require(not constitution or not exploitation or constitution <= exploitation, 'La date de début d’exploitation ne peut précéder la constitution.')
    c = create_company(db, name, year=min(years), organization_id=org.id, ice=ice, vat_regime=vat_regime, date_constitution=constitution, date_debut_exploitation=exploitation, **fields)
    for year in set(years):
        get_or_create_fiscal_year(db,c,year)
    log_action(db,'PRO_DOSSIER_CREATED','Company',c.id,user_id=actor_id,company_id=c.id,payload={'years':sorted(set(years))})
    return c


def _invitation_scope(db, actor_id, org_id, company_id, role_code, org_admin):
    org, platform = scope(db, actor_id, org_id)
    if org_admin:
        require(platform and company_id is None and role_code is None, 'Délégation organisationnelle réservée à la plateforme, sans rôle comptable automatique.')
    else:
        company_in_scope(db, org, company_id)
        require(role_code in INVITABLE_ROLES and (platform or role_code in ORDINARY_ROLES), 'Rôle non délégable.')
        require(db.scalar(select(Role.id).where(Role.code == role_code)) is not None, 'Rôle inconnu.')
    return org


def issue_invitation(db, actor_id, org_id, email, first_name, last_name, company_id=None, role_code=None, org_admin=False):
    org = _invitation_scope(db, actor_id, org_id, company_id, role_code, org_admin)
    email = text(email,150,'Adresse e-mail').lower()
    require(valid_email(email), 'Adresse e-mail invalide.')
    first_name = text(first_name,80,'Prénom'); last_name = text(last_name,80,'Nom')
    require(1 <= settings.invitation_hours <= 24, 'Durée d’invitation non autorisée.')
    iam._verrou_email(db,email)
    require(not iam._compte_existant(db,email), 'Un compte existe déjà : utilisez le rattachement d’une identité existante.')
    require(db.scalar(select(AccountRequest.id).where(AccountRequest.email==email, AccountRequest.status==DEMANDE_INVITATION_EMISE, AccountRequest.invitation_token_hash.is_not(None), AccountRequest.invitation_expires_at>=iam._now()).limit(1)) is None, 'Une invitation est déjà active pour cette adresse.')
    token = iam.new_token()
    req = AccountRequest(kind=KIND,first_name=first_name,last_name=last_name,company_name=org.name[:150],email=email,motif='Invitation professionnelle privée',consentement=False,status=DEMANDE_INVITATION_EMISE,invitation_token_hash=iam.token_hash(token),invitation_expires_at=iam._now()+timedelta(hours=settings.invitation_hours),assigned_roles='[]',assigned_company_ids='[]',decided_by=actor_id,decided_at=iam._now())
    db.add(req); db.flush()
    db.add(ProfessionalInvitation(request_id=req.id,organization_id=org.id,company_id=company_id,role_code=role_code,org_admin=org_admin)); db.flush()
    subject,body,html=mail_content.invitation(first_name,token,'Responsable d’organisation' if org_admin else ROLE_LABELS[role_code])
    try:
        queued=queue_email(db,to_email=email,subject=subject,body_text=body,body_html=html,kind='invitation',dedupe_key=f'invit-demande-{req.id}')
    except Exception as exc:
        raise WorkspaceDenied('Invitation non créée : la mise en file de messagerie a échoué.') from exc
    require(queued is not None, 'Invitation non créée : la mise en file de messagerie a échoué.')
    log_action(db,'PRO_INVITATION_ISSUED','AccountRequest',req.id,user_id=actor_id,organization_id=org.id,payload={'company_id':company_id,'role':role_code,'org_admin':org_admin})
    return req


def accept_invitation(db, req, inv, password_hash):
    # Caller IAM holds the request row lock and verified the one-use token/expiry.
    require(req.kind==KIND and req.status==DEMANDE_INVITATION_EMISE and req.created_user_id is None and req.assigned_roles=='[]' and req.assigned_company_ids=='[]' and req.decided_by is not None, 'Invitation non valide.')
    org = _invitation_scope(db,req.decided_by,inv.organization_id,inv.company_id,inv.role_code,inv.org_admin)
    iam._verrou_email(db,req.email)
    require(not iam._compte_existant(db,req.email), 'Compte existant.')
    user = User(email=req.email,full_name=f'{req.first_name} {req.last_name}'[:150],password_hash=password_hash,is_superadmin=False,status='actif',email_verified_at=iam._now(),created_via_request_id=req.id)
    db.add(user); db.flush()
    if inv.org_admin:
        db.add(OrganizationMembership(organization_id=org.id,user_id=user.id,is_active=True,is_org_admin=True)); db.flush()
    else:
        _grant_company_roles(db,user.id,inv.company_id,[inv.role_code])
    req.invitation_token_hash=None; req.created_user_id=user.id; db.flush()
    log_action(db,'PRO_INVITATION_ACCEPTED','AccountRequest',req.id,user_id=user.id,organization_id=org.id,payload={'company_id':inv.company_id,'role':inv.role_code,'org_admin':inv.org_admin})
    return req,user


def revoke_invitation(db, actor_id, org_id, request_id):
    req=db.scalar(select(AccountRequest).where(AccountRequest.id==request_id).with_for_update().execution_options(populate_existing=True))
    inv=db.get(ProfessionalInvitation,request_id)
    org,platform=scope(db,actor_id,org_id)
    require(req is not None and inv is not None and inv.organization_id==org.id and req.kind==KIND and req.status==DEMANDE_INVITATION_EMISE and req.invitation_token_hash is not None and req.created_user_id is None, 'Invitation non révocable.')
    require(platform or (not inv.org_admin and inv.role_code in ORDINARY_ROLES), 'Révocation réservée à la plateforme.')
    req.status=DEMANDE_EXPIREE;req.invitation_token_hash=None;req.updated_at=iam._now();db.flush()
    log_action(db,'PRO_INVITATION_REVOKED','AccountRequest',req.id,user_id=actor_id,organization_id=org.id)
    return [(req.email,req.first_name,'Votre invitation professionnelle a été révoquée.')]


def archive_dossier(db, actor_id, org_id, cid):
    org,_=scope(db,actor_id,org_id)
    c=company_in_scope(db,org,cid)
    users=list(db.scalars(select(User).join(CompanyRoleAssignment,CompanyRoleAssignment.user_id==User.id).where(CompanyRoleAssignment.company_id==cid).distinct()))
    c.is_active=False;db.flush()
    log_action(db,'PRO_DOSSIER_ARCHIVED','Company',cid,user_id=actor_id,company_id=cid)
    return [(u.email,u.full_name,'Un dossier professionnel auquel vous étiez affecté est archivé. Vos autres accès sont inchangés.') for u in users]


def archive_organization(db,actor_id,org_id):
    org,platform=scope(db,actor_id,org_id)
    require(platform,'Archivage organisationnel réservé à la plateforme.')
    users=list(db.scalars(select(User).join(OrganizationMembership,OrganizationMembership.user_id==User.id).where(OrganizationMembership.organization_id==org_id,OrganizationMembership.is_active.is_(True))))
    org.is_active=False;db.flush()
    log_action(db,'PRO_ORGANIZATION_ARCHIVED','Organization',org_id,user_id=actor_id,organization_id=org_id)
    return [(u.email,u.full_name,'Une organisation professionnelle à laquelle vous étiez rattaché est archivée. Vos autres accès sont inchangés.') for u in users]
