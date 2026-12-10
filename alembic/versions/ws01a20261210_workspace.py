"""WORKSPACE-01: additive migration, explicitly gated for DEMO release.

Ordinary Alembic invocations and LIVE remain blocked. The DEMO caller must
be the controlled deployment procedure, after verified backup and quiescence.
The separate synthetic qualification path is unchanged.
"""
from __future__ import annotations
import csv
import hashlib
import io
import os
from pathlib import Path
import sqlalchemy as sa
from alembic import op

revision = 'ws01a20261210'
down_revision = 'f1a2b3c4d5e6'
branch_labels = None
depends_on = None
PLAN_SHA256 = '0939a021ff5c0f8de66af4049c451b9a22ef8babda2696dafbf7b3539276de16'

USAGE = '''SELECT e.company_id, l.account_number AS number FROM entry_lines l JOIN entries e ON e.id=l.entry_id
UNION SELECT company_id, account_number FROM third_parties
UNION SELECT company_id, account_number FROM assets
UNION SELECT company_id, account_number FROM bank_statements
UNION SELECT i.company_id, l.account_number FROM invoice_lines l JOIN invoices i ON i.id=l.invoice_id
UNION SELECT company_id, treasury_account FROM payments
UNION SELECT company_id, stock_account FROM stock_items
UNION SELECT company_id, purchase_account FROM stock_items
UNION SELECT company_id, sale_account FROM stock_items
UNION SELECT company_id, tva_compte FROM assets
UNION SELECT p.company_id, l.compte FROM payslip_lines l JOIN payslips p ON p.id=l.payslip_id'''

class MigrationHold(RuntimeError):
    pass


def standard_numbers(path: Path) -> set[str]:
    data = path.read_bytes().replace(b'\r\n', b'\n')
    if hashlib.sha256(data).hexdigest() != PLAN_SHA256:
        raise MigrationHold('CGNC_REFERENCE_CHANGED')
    rows = list(csv.DictReader(io.StringIO(data.decode('utf-8-sig')), delimiter=';'))
    values = {r['number'].strip() for r in rows}
    if len(values) != 890 or len(rows) != len(values) or '' in values:
        raise MigrationHold('CGNC_REFERENCE_INVALID')
    return values


def preflight(db, standard: set[str]):
    """No writes. Determine private ownership without guessing from IDs or names."""
    companies = set(db.execute(sa.text('SELECT id FROM companies')).scalars())
    accounts = list(db.execute(sa.text('SELECT id, number, label, is_collectif, is_active FROM accounts ORDER BY id')).mappings())
    private = {r['number']: set() for r in accounts if r['number'] not in standard}
    for company, number in db.execute(sa.text(USAGE)):
        if number in private:
            private[number].add(company)
    if any(len(owners) != 1 or not owners <= companies for owners in private.values()):
        raise MigrationHold('PRIVATE_ACCOUNT_OWNERSHIP_UNRESOLVED')
    return companies, accounts, {n: next(iter(owners)) for n, owners in private.items()}


def create_structures(ops):
    """Add columns and tables, no destructive DDL."""
    ops.create_table('organizations',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('name', sa.String(180), nullable=False),
        sa.Column('is_active', sa.Boolean, nullable=False, server_default=sa.true()))
    ops.add_column('companies', sa.Column('organization_id', sa.Integer, nullable=True))
    ops.create_index('uq_ws_company_org', 'companies', ['id', 'organization_id'], unique=True)
    ops.create_index('ix_ws_company_org', 'companies', ['organization_id'])
    ops.create_table('organization_memberships',
        sa.Column('organization_id', sa.Integer, sa.ForeignKey('organizations.id'), primary_key=True),
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id'), primary_key=True),
        sa.Column('is_active', sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column('is_org_admin', sa.Boolean, nullable=False, server_default=sa.false()))
    ops.create_table('company_role_assignments',
        sa.Column('company_id', sa.Integer, primary_key=True),
        sa.Column('user_id', sa.Integer, primary_key=True),
        sa.Column('role_id', sa.Integer, sa.ForeignKey('roles.id'), primary_key=True),
        sa.Column('organization_id', sa.Integer, nullable=False),
        sa.ForeignKeyConstraint(['company_id','organization_id'], ['companies.id','companies.organization_id'], name='fk_ws_assignment_company_org'),
        sa.ForeignKeyConstraint(['organization_id','user_id'], ['organization_memberships.organization_id','organization_memberships.user_id'], name='fk_ws_assignment_membership'))
    ops.create_index('ix_ws_assignment_user', 'company_role_assignments', ['user_id','company_id'])
    ops.create_table('platform_admin_assignments',
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id'), primary_key=True))
    ops.add_column('accounts', sa.Column('is_standard', sa.Boolean, nullable=True))
    ops.create_table('company_accounts',
        sa.Column('company_id', sa.Integer, sa.ForeignKey('companies.id'), primary_key=True),
        sa.Column('account_id', sa.Integer, sa.ForeignKey('accounts.id'), primary_key=True),
        sa.Column('label', sa.String(180), nullable=False),
        sa.Column('is_collectif', sa.Boolean, nullable=False),
        sa.Column('is_active', sa.Boolean, nullable=False))
    ops.add_column('audit_log', sa.Column('organization_id', sa.Integer, nullable=True))
    ops.create_index('ix_ws_audit_org', 'audit_log', ['organization_id'])


def backfill(db, plan, standard):
    """One isolated initial workspace per legacy company; no new org admins.
    New organization identifiers generated by DB, no DEMO-specific IDs.
    Preserve legacy global ADMIN explicitly. Never promote to superadmin.
    """
    companies, accounts, private = plan
    orgs = sa.table('organizations', sa.column('id', sa.Integer), sa.column('name', sa.String), sa.column('is_active', sa.Boolean))
    for company_id in sorted(companies):
        org_id = db.execute(orgs.insert().values(name=f'Espace dossier {company_id}', is_active=True).returning(orgs.c.id)).scalar_one()
        db.execute(sa.text('UPDATE companies SET organization_id=:o WHERE id=:c'), {'o':org_id,'c':company_id})
    db.execute(sa.text('''INSERT INTO organization_memberships(organization_id,user_id,is_active,is_org_admin)
        SELECT DISTINCT c.organization_id,uc.user_id,true,false FROM user_companies uc JOIN companies c ON c.id=uc.company_id'''))
    db.execute(sa.text('''INSERT INTO company_role_assignments(company_id,organization_id,user_id,role_id)
        SELECT uc.company_id,c.organization_id,uc.user_id,ur.role_id FROM user_companies uc JOIN companies c ON c.id=uc.company_id JOIN user_roles ur ON ur.user_id=uc.user_id'''))
    db.execute(sa.text("""INSERT INTO platform_admin_assignments(user_id)
        SELECT DISTINCT ur.user_id FROM user_roles ur JOIN roles r ON r.id=ur.role_id WHERE r.code='ADMIN'"""))
    for a in accounts:
        if a['number'] in standard:
            db.execute(sa.text('UPDATE accounts SET is_standard=true WHERE id=:id'), {'id':a['id']})
            continue
        db.execute(sa.text('''INSERT INTO company_accounts(company_id,account_id,label,is_collectif,is_active)
            VALUES(:c,:id,:label,:collectif,:active)'''), {'c':private[a['number']], 'id':a['id'], 'label':a['label'], 'collectif':a['is_collectif'], 'active':a['is_active']})
        # Keep the original PK, number and class. Move sensitive attributes to owner.
        db.execute(sa.text('UPDATE accounts SET is_standard=false,label=:label,is_collectif=false,is_active=true WHERE id=:id'), {'label':'Compte privé','id':a['id']})
    expected = db.execute(sa.text('SELECT COUNT(*) FROM user_companies uc JOIN user_roles ur ON ur.user_id=uc.user_id')).scalar_one()
    actual = db.execute(sa.text('SELECT COUNT(*) FROM company_role_assignments')).scalar_one()
    if expected != actual or db.execute(sa.text('SELECT COUNT(*) FROM company_accounts')).scalar_one() != len(private):
        raise MigrationHold('BACKFILL_COUNTS_MISMATCH')
    if db.execute(sa.text('SELECT COUNT(*) FROM companies WHERE organization_id IS NULL')).scalar_one() or db.execute(sa.text('SELECT COUNT(*) FROM accounts WHERE is_standard IS NULL')).scalar_one():
        raise MigrationHold('BACKFILL_INCOMPLETE')


def finalize_postgresql(ops):
    ops.create_foreign_key('fk_ws_company_org', 'companies', 'organizations', ['organization_id'], ['id'])
    ops.alter_column('companies', 'organization_id', existing_type=sa.Integer(), nullable=False)
    ops.alter_column('accounts', 'is_standard', existing_type=sa.Boolean(), nullable=False)
    ops.create_foreign_key('fk_ws_audit_org', 'audit_log', 'organizations', ['organization_id'], ['id'])


def authorize_demo_release(db, settings, guard):
    """Fail closed. The caller is responsible for real backup and writer-stop proof.

    This is not a backup verification mechanism or a replacement for the
    deployment preflight. Only explicit in-process Alembic attributes qualify.
    """
    required = {'database', 'username', 'server_addr', 'port',
                'backup_verified', 'writers_stopped'}
    if (not isinstance(guard, dict) or set(guard) != required
            or guard['backup_verified'] is not True or guard['writers_stopped'] is not True
            or not settings.is_demo or settings.environment != 'production'
            or not settings.mail_simulation or settings.is_sqlite
            or (settings.public_base_url or '').rstrip('/') != 'https://demo.lacompta.ma'
            or os.environ.get('DEMO_SEED_ENABLED', '').lower() != 'false'
            or db.dialect.name != 'postgresql' or not db.in_transaction()):
        raise MigrationHold('DEMO_RELEASE_GUARD_REFUSED')
    if (not all(isinstance(guard[k], str) and guard[k].strip()
                for k in ('database', 'username', 'server_addr'))
            or type(guard['port']) is not int or not 1 <= guard['port'] <= 65535
            or guard['database'] in ('postgres', 'template0', 'template1', 'lac_ws01_legacy_qa', 'compta_ma_test')):
        raise MigrationHold('DEMO_RELEASE_IDENTITY_INVALID')
    from sqlalchemy.engine import make_url
    runtime = make_url(settings.database_url)
    migration = make_url(settings.alembic_database_url)
    if (runtime.get_backend_name() != 'postgresql' or migration.get_backend_name() != 'postgresql'
            or runtime.database != guard['database'] or migration.database != guard['database']
            or runtime.host != migration.host or (runtime.port or 5432) != (migration.port or 5432)
            or migration.username != guard['username']):
        raise MigrationHold('DEMO_RELEASE_URL_SCOPE_MISMATCH')
    actual = db.execute(sa.text('SELECT current_database(), current_user, host(inet_server_addr()), inet_server_port()')).one()
    if tuple(actual) != (guard['database'], guard['username'], guard['server_addr'], guard['port']):
        raise MigrationHold('DEMO_RELEASE_DATABASE_IDENTITY_MISMATCH')
    if db.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() != down_revision:
        raise MigrationHold('DEMO_RELEASE_REVISION_MISMATCH')


def upgrade():
    # Qualification only: an explicitly authorized, isolated temporary cluster.
    # Ordinary Alembic invocations (including DEMO/LIVE) remain blocked.
    from app.core.config import settings
    db = op.get_bind()
    cfg = op.get_context().config
    guard = cfg.attributes.get('lac_ws01_qualification') if cfg else None
    demo_guard = cfg.attributes.get('lac_ws01_demo_release') if cfg else None
    if demo_guard is not None:
        if guard is not None:
            raise MigrationHold('CONFLICTING_MIGRATION_GUARDS')
        authorize_demo_release(db, settings, demo_guard)
        proposed_upgrade(op, settings.data_dir / 'plan_comptable_cgnc.csv')
        return
    if (not guard or db.dialect.name != 'postgresql' or settings.environment != 'test'
            or settings.is_demo or not settings.mail_simulation):
        raise MigrationHold('HOLD_RELEASE_QUALIFICATION')
    name, username, addr, port = db.execute(sa.text(
        'SELECT current_database(), current_user, host(inet_server_addr()), inet_server_port()')).one()
    directory = Path(db.exec_driver_sql('SHOW data_directory').scalar_one()).resolve()
    if (name != guard['database'] or name not in ('lac_ws01_legacy_qa', 'compta_ma_test')
            or username != 'lac_ws01_qa' or addr != '127.0.0.1' or port != guard['port']
            or directory != Path(guard['data_directory']).resolve()):
        raise MigrationHold('QUALIFICATION_DATABASE_IDENTITY_MISMATCH')
    proposed_upgrade(op, settings.data_dir / 'plan_comptable_cgnc.csv')


def proposed_upgrade(ops, plan_path: Path):
    """Shared qualified migration; call only after the selected guard passes."""
    db = ops.get_bind()
    if db.dialect.name != 'postgresql' or not db.in_transaction():
        raise MigrationHold('POSTGRESQL_TRANSACTION_REQUIRED')
    # Release execution must additionally ensure all application writers stopped.
    db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    db.execute(sa.text('LOCK TABLE companies, users, roles, user_roles, user_companies, accounts, entry_lines, entries, third_parties, assets, bank_statements, invoices, invoice_lines, payments, stock_items, payslips, payslip_lines, audit_log IN ACCESS EXCLUSIVE MODE'))
    standard = standard_numbers(plan_path)
    plan = preflight(db, standard)
    create_structures(ops)
    backfill(db, plan, standard)
    finalize_postgresql(ops)


def downgrade():
    raise MigrationHold('NO_DESTRUCTIVE_DOWNGRADE_RESTORE_QUALIFIED_BACKUP')
