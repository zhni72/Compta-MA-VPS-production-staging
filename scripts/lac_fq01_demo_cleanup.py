"""FQ01: plan et répétition atomique sur copie de DEMO, jamais sur base active.

Exécution CLI exclusivement sur PostgreSQL avec nom de copie lac_fq01_qa_*.
Le wrapper opérateur crée/restaure la copie à partir de DEMO vérifiée.
Aucun accès SMTP, aucun commit interne, aucune purge. PLAN par défaut.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from datetime import datetime, timezone
from sqlalchemy import create_engine, select, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.core.config import settings
from app.db.base import Base
from app.models import User, Company, Role, FiscalYear
from app.models.workspace import Organization, OrganizationMembership, CompanyRoleAssignment, PlatformAdminAssignment
from app.models.training import TrainingSpace, TrainingMember
from app.models.iam import AccountRequest, UserSession, UserTotp
from app.models.audit import AuditLog
from app.core.workspace_policy import _identity, is_platform_admin, effective_roles, accessible_company_ids
from app.core.audit import log_action
from app.services import training, workspace_admin
from app.services.sessions import revoke_all_user_sessions

USERS = ['Demo Admin 1 (formation)', 'Demo Admin 2 (formation)', 'Demo Comptable 1 (formation)', 'Demo Comptable 2 (formation)', 'Demo Lecture (formation)', 'zhni ali', 'Formateur Recette', 'stagier recette', 'ali ali', 'Responsable Recette', 'Comptable Recette']
ORGS = ['Espace dossier 1','Espace dossier 2','FORMATION FICTIVE - RECETTE FORMATION 2026','FORMATION FICTIVE - CAS PRATIQUE 01','FORMATION FICTIVE - RECETTE IAM FINAL 03','RECETTE ENTREPRISE 2026','RECETTE FIDUCIAIRE 2026']
COMPANIES = ['SOCIETE RECETTE MAROC SARL AU','SOCIETE DEMO PAIE SARL (fictive)','FORMATION FICTIVE - RECETTE FORMATION 2026','FORMATION FICTIVE - CAS PRATIQUE 01','FORMATION FICTIVE - RECETTE IAM FINAL 03','SOCIETE TEST ENTREPRISE SARL','SOCIETE TEST CLIENT A SARL','SOCIETE TEST CLIENT B SARL']
CASE_NAME='CAS PRATIQUE DEMO FQ01'
MARKER='FQ01_DEMO_CLEANUP_COMPLETED'

class Hold(RuntimeError): pass

def require(condition, code):
    if not condition: raise Hold(code)

class AtomicSession(Session):
    def commit(self):
        raise Hold('INTERNAL_COMMIT_FORBIDDEN')


def snapshot(db):
    """Compare each existing row/column, never print contents or secrets."""
    result = {}
    for table in Base.metadata.sorted_tables:
        keys = tuple(c.name for c in table.primary_key.columns)
        require(bool(keys), 'MISSING_PRIMARY_KEY_'+table.name)
        result[table.name] = {tuple(row[k] for k in keys): dict(row) for row in db.execute(table.select()).mappings()}
    return result


def digest(rows):
    return hashlib.sha256(json.dumps(sorted([(repr(k),v) for k,v in rows.items()]),sort_keys=True,default=str,ensure_ascii=False).encode()).hexdigest()


def check_preservation(before, after, case):
    # Only exact rows/columns of the approved plan can change. All others must be equal.
    mutable = {
        'users': {(4,):{'status'}},
        'organizations': {(7,):{'is_active'}},
        'organization_memberships': {(1,3):{'is_active','is_org_admin'},(2,3):{'is_active','is_org_admin'},(7,10):{'is_active','is_org_admin'},(7,11):{'is_active','is_org_admin'}},
        'training_spaces': {(2,):{'archived_at'},(3,):{'responsible_trainer_id'}},
    }
    for key,row in before['user_sessions'].items():
        if row['user_id'] in (3,4): mutable.setdefault('user_sessions',{})[key]={'revoked_at','revoked_reason'}
    def added_ok(table,row):
        if table=='audit_log': return row['user_id'] in (1,7)
        if table=='organizations': return row['id']==case.organization_id
        if table=='companies': return row['id']==case.company_id and row['organization_id']==case.organization_id
        if table in ('fiscal_years','journals'): return row['company_id']==case.company_id
        if table=='training_spaces': return row['id']==case.id
        if table=='training_members': return row['space_id'] in (3,case.id) and row['user_id'] in (7,8)
        if table=='organization_memberships': return (row['organization_id'],row['user_id']) in {(6,3),(5,7),(5,8),(case.organization_id,7),(case.organization_id,8)}
        if table=='company_role_assignments': return (row['company_id'],row['user_id']) in {(6,3),(8,11),(5,7),(5,8),(case.company_id,7),(case.company_id,8)}
        return False
    require(set(before)==set(after),'SCHEMA_CHANGED')
    for table,rows in before.items():
        for key,row in rows.items():
            if key not in after[table]:
                require(table=='company_role_assignments' and row['user_id']==3 and row['company_id'] in (1,2),'DELETION_'+table)
                continue
            changed={col for col in row if row[col]!=after[table][key][col]}
            require(changed<=mutable.get(table,{}).get(key,set()),'UNEXPECTED_CHANGE_'+table)
        for key,row in after[table].items():
            if key not in rows: require(added_ok(table,row),'UNEXPECTED_INSERT_'+table)
    return {table:{'before':digest(rows),'after':digest(after[table]),'unchanged':rows==after[table]} for table,rows in before.items()}


def one_case(db):
    rows=list(db.scalars(select(TrainingSpace).where(TrainingSpace.parent_group_id==3)))
    require(len(rows)==1 and rows[0].owner_id==8 and rows[0].name==CASE_NAME,'CASE_SCOPE')
    return rows[0]


def verify_target(db):
    case=one_case(db)
    require(is_platform_admin(db,1) and is_platform_admin(db,2),'ADMIN_PROTECTION')
    require(db.get(User,4).status=='suspendu' and not accessible_company_ids(db,4),'SUSPENSION')
    require(accessible_company_ids(db,3)=={6} and effective_roles(db,3,6)=={'COMPTABLE'},'ENTREPRISE_ROLES')
    require(db.get(OrganizationMembership,(6,3)).is_org_admin,'ENTREPRISE_ADMIN')
    require(accessible_company_ids(db,5)=={1,2} and all(effective_roles(db,5,c)=={'LECTEUR'} for c in (1,2)),'LECTURE')
    require(db.get(Organization,7).is_active and not db.get(Company,7).is_active,'CABINET_STATE')
    require(db.get(OrganizationMembership,(7,10)).is_org_admin and workspace_admin.may_administer_organization(db,10,7),'CABINET_ADMIN')
    require(not accessible_company_ids(db,10) and accessible_company_ids(db,11)=={8} and effective_roles(db,11,8)=={'COMPTABLE'},'CABINET_ROLES')
    require(db.get(TrainingSpace,1).archived_at is not None and db.get(TrainingSpace,2).archived_at is not None,'ARCHIVE_STATE')
    require(db.get(TrainingSpace,3).responsible_trainer_id==7,'TRAINER')
    for user,role in ((7,'LECTEUR'),(8,'COMPTABLE')):
        require(accessible_company_ids(db,user)=={5,case.company_id},'TRAINING_SCOPE')
        require(all(effective_roles(db,user,c)=={role} for c in (5,case.company_id)),'TRAINING_ROLE')
    require(not accessible_company_ids(db,9) and not workspace_admin.managed_organizations(db,9),'PERSONAL_SCOPE')
    return case


def check_identity(db,initial):
    users=list(db.scalars(select(User).order_by(User.id)))
    require([(u.id,u.full_name) for u in users]==list(enumerate(USERS,1)),'USER_INVENTORY_DRIFT')
    require({u.id for u in users if u.is_superadmin}==set(),'SUPERADMIN_DRIFT')
    require(set(db.scalars(select(PlatformAdminAssignment.user_id)))=={1,2},'PLATFORM_SCOPE')
    require(all(is_platform_admin(db,i) and (m:=db.get(UserTotp,i)) is not None and m.enabled for i in (1,2)),'ADMIN_MFA_SCOPE')
    for i,name in enumerate(ORGS,1): require((o:=db.get(Organization,i)) is not None and o.name==name and o.kind==('enterprise' if i==6 else 'cabinet' if i==7 else 'legacy'),'ORGANIZATION_DRIFT')
    for i,name in enumerate(COMPANIES,1): require((c:=db.get(Company,i)) is not None and c.name==name and c.organization_id==min(i,7) and c.is_active==(i!=7),'COMPANY_DRIFT')
    for i,name in enumerate(('RECETTE FORMATION 2026','CAS PRATIQUE 01','RECETTE IAM FINAL 03'),1):
        s=db.get(TrainingSpace,i);require(s is not None and s.name==name and s.company_id==i+2 and s.organization_id==i+2,'FORMATION_DRIFT')
    a,b,g=[db.get(TrainingSpace,i) for i in (1,2,3)]
    require(a.kind=='group' and a.archived_at is not None and b.kind=='individual' and b.parent_group_id==1 and b.owner_id==8 and g.kind=='group' and g.parent_group_id is None and training._open(g),'FORMATION_SCOPE_OR_DATES')
    if not initial: return
    require(len(list(db.scalars(select(Organization))))==7 and len(list(db.scalars(select(Company))))==8 and len(list(db.scalars(select(TrainingSpace))))==3,'INVENTORY_DRIFT')
    require(not db.get(Organization,7).is_active and all(db.get(Organization,i).is_active for i in range(1,7)),'ORG_STATE_DRIFT')
    require(b.archived_at is None and g.responsible_trainer_id is None,'TRAINING_STATE_DRIFT')
    require(all(_identity(db,i) is not None for i in (3,4,5,7,8,9,10,11)),'IDENTITY_DRIFT')
    require(users[5].expires_at==datetime(2026,12,16,21,8,25,453288),'PROSPECT_EXPIRY_DRIFT')
    memberships={(m.organization_id,m.user_id,m.is_active,m.is_org_admin) for m in db.scalars(select(OrganizationMembership))}
    expected={(1,i,True,False) for i in range(1,7)}|{(2,i,True,False) for i in range(1,6)}|{(3,i,True,False) for i in (7,8,9)}|{(4,i,True,False) for i in (7,8)}|{(5,9,True,False),(7,10,True,True),(7,11,False,False)}
    require(memberships==expected,'MEMBERSHIP_DRIFT')
    roles={(a.company_id,a.organization_id,a.user_id,code) for a,code in db.execute(select(CompanyRoleAssignment,Role.code).join(Role,Role.id==CompanyRoleAssignment.role_id))}
    expected_roles={(c,c,u,r) for c in (1,2) for u,r in [(1,'ADMIN'),(2,'ADMIN'),(3,'COMPTABLE'),(4,'COMPTABLE'),(5,'LECTEUR')]}|{(1,1,6,'LECTEUR'),(3,3,7,'LECTEUR'),(3,3,8,'COMPTABLE'),(3,3,9,'COMPTABLE'),(4,4,7,'LECTEUR'),(4,4,8,'COMPTABLE'),(5,5,9,'LECTEUR')}
    require(roles==expected_roles,'ROLE_DRIFT')
    members={(m.space_id,m.user_id,m.kind,m.revoked) for m in db.scalars(select(TrainingMember))}
    require(members=={(1,7,'trainer',False),(1,8,'learner',False),(1,9,'learner',True),(2,7,'trainer',False),(2,8,'learner',False),(3,9,'trainer',True)},'TRAINING_MEMBERS_DRIFT')
    require({(r.id,r.created_user_id,r.status) for r in db.scalars(select(AccountRequest))}=={(1,None,'en_attente')}|{(i,i+4,'invitation_emise') for i in range(2,8)},'REQUEST_DRIFT')


def execute_plan(db,apply=False):
    existing=list(db.scalars(select(AuditLog).where(AuditLog.action==MARKER)))
    require(len(existing)<=1,'DUPLICATE_MARKER')
    check_identity(db,not existing)
    if existing:
        verify_target(db)
        return {'status':'ALREADY_APPLIED','changes':0}
    if not apply:
        return {'status':'PLAN_PASS','actions':['suspendre 4','réaffecter 3 à entreprise 6','réactiver cabinet 7 avec périmètre explicite 10/11','archiver cas 2','affecter 7/8 au groupe 3','distribuer un cas unique'],'request_1':'PRESERVED_PENDING','prospect_6':'NATURAL_EXPIRY'}
    before=snapshot(db)
    # Preserve historical legacy links, but remove operational grants of user 3.
    for org,cid in ((1,1),(2,2)):
        workspace_admin.replace_company_roles(db,1,org,cid,3,[])
        workspace_admin.set_membership(db,1,org,3,active=False)
    workspace_admin.set_membership(db,1,6,3,active=True,org_admin=True)
    workspace_admin.replace_company_roles(db,1,6,6,3,['COMPTABLE'])
    revoke_all_user_sessions(db,3,'fq01_scope_changed',commit=False)
    u=db.get(User,4);u.status='suspendu'
    n=revoke_all_user_sessions(db,4,'account_suspended',commit=False)
    log_action(db,'ACCOUNT_SUSPENDED','User',4,user_id=1,payload={'sessions_revoquees':n,'reason':'FQ01'})
    # No pre-existing role in cabinet, only the two verified memberships.
    # Reactivation cannot grant access implicitly beyond the explicit manager.
    org=db.get(Organization,7);org.is_active=True;db.flush()
    log_action(db,'FQ01_ORGANIZATION_REACTIVATED','Organization',7,user_id=1,organization_id=7,payload={'scope':'explicit_10_11','inactive_company':7})
    workspace_admin.set_membership(db,1,7,10,active=True,org_admin=True)
    workspace_admin.set_membership(db,1,7,11,active=True,org_admin=False)
    workspace_admin.replace_company_roles(db,1,7,8,11,['COMPTABLE'])
    training.archive(db,1,2)
    training.enroll(db,1,3,7,'trainer')
    training.enroll(db,1,3,8,'learner')
    case=training.distribute_case(db,7,3,8,CASE_NAME)
    db.flush();verify_target(db)
    log_action(db,MARKER,'TrainingSpace',case.id,user_id=1,payload={'scope':'DEMO','request_1':'preserved','prospect_6':'natural_expiry'})
    db.flush()
    after=snapshot(db)
    evidence=check_preservation(before,after,case)
    return {'status':'APPLY_PASS','case_id':case.id,'case_company_id':case.company_id,'protected_rows':'PASS','tables':evidence}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('mode',nargs='?',choices=('plan','apply'),default='plan');parser.add_argument('--copy',required=True);parser.add_argument('--server-ip',required=True);args=parser.parse_args()
    engine=None
    try:
        require(re.fullmatch(r'lac_fq01_qa_[0-9]+_[0-9]+',args.copy),'COPY_NAME')
        url=make_url(settings.database_url)
        require(settings.is_demo and settings.environment=='production' and (settings.public_base_url or '').rstrip('/')=='https://demo.lacompta.ma','DEMO_MARKERS')
        require(url.get_backend_name()=='postgresql' and url.database=='compta_ma' and url.username=='compta_ma_app','SOURCE_URL')
        engine=create_engine(url.set(database=args.copy),connect_args={'options':'-c lock_timeout=5000 -c statement_timeout=120000'})
        with engine.begin() as conn:
            conn.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'+(', READ ONLY' if args.mode=='plan' else ''))
            require(tuple(conn.exec_driver_sql('SELECT current_database(), current_user, host(inet_server_addr()), inet_server_port()').one())==(args.copy,'compta_ma_app',args.server_ip,5432),'DATABASE_IDENTITY')
            require(conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one()=='ws04a20261215','REVISION')
            require(not conn.exec_driver_sql('SELECT rolsuper FROM pg_roles WHERE rolname=current_user').scalar_one(),'SUPERUSER_FORBIDDEN')
            require(set(inspect(conn).get_table_names(schema='public'))==set(Base.metadata.tables)|{'alembic_version'},'SCHEMA_COVERAGE')
            require(conn.exec_driver_sql("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'").scalar_one()==0,'OTHER_WRITERS')
            with AtomicSession(bind=conn,join_transaction_mode='rollback_only',autoflush=False) as db:
                result=execute_plan(db,args.mode=='apply');db.flush()
        print(json.dumps(result,ensure_ascii=False,sort_keys=True));return 0
    except Exception as e:
        print('CLEANUP_HOLD='+ (str(e) if isinstance(e,Hold) else type(e).__name__),file=sys.stderr);return 1
    finally:
        if engine: engine.dispose()

if __name__=='__main__': sys.exit(main())
