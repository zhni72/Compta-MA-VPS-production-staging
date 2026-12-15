"""Professional scope; additive DEMO-only guarded migration. Legacy rows preserved."""
import os
import re
from pathlib import Path
from alembic import op
import sqlalchemy as sa

revision = 'ws03a20261214'
down_revision = 'ws02b20261211'
branch_labels = None
depends_on = None


def create_structures(ops):
    ops.add_column('organizations', sa.Column('kind', sa.String(20), nullable=False, server_default='legacy'))
    ops.create_check_constraint(ops.f('ck_organizations_ck_workspace_org_kind'), 'organizations', "kind IN ('legacy','enterprise','cabinet')")
    ops.create_table('professional_invitations',
        sa.Column('request_id', sa.Integer(), sa.ForeignKey('account_requests.id'), primary_key=True),
        sa.Column('organization_id', sa.Integer(), sa.ForeignKey('organizations.id'), nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=True),
        sa.Column('role_code', sa.String(30), sa.ForeignKey('roles.code'), nullable=True),
        sa.Column('org_admin', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.ForeignKeyConstraint(['company_id','organization_id'],['companies.id','companies.organization_id'],name='fk_pro_inv_company_org'),
        sa.CheckConstraint("(company_id IS NULL AND role_code IS NULL AND org_admin) OR (company_id IS NOT NULL AND role_code IS NOT NULL AND NOT org_admin)", name=ops.f('ck_professional_invitations_ck_pro_inv_scope')))


class MigrationHold(RuntimeError):
    pass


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
            or guard['username'] != 'compta_ma_migrator'
            or not (guard['database'] == 'compta_ma' or re.fullmatch(r'lac_ws03_restore_[0-9]+_[0-9]+', guard['database']))):
        raise MigrationHold('DEMO_RELEASE_IDENTITY_INVALID')
    from sqlalchemy.engine import make_url
    runtime = make_url(settings.database_url)
    migration = make_url(settings.alembic_database_url)
    if (runtime.get_backend_name() != 'postgresql' or migration.get_backend_name() != 'postgresql'
            or runtime.database != guard['database'] or migration.database != guard['database']
            or runtime.host != migration.host or (runtime.port or 5432) != (migration.port or 5432)
            or runtime.username != 'compta_ma_migrator' or migration.username != guard['username']):
        raise MigrationHold('DEMO_RELEASE_URL_SCOPE_MISMATCH')
    actual = db.execute(sa.text('SELECT current_database(), current_user, host(inet_server_addr()), inet_server_port()')).one()
    if tuple(actual) != (guard['database'], guard['username'], guard['server_addr'], guard['port']):
        raise MigrationHold('DEMO_RELEASE_DATABASE_IDENTITY_MISMATCH')
    if db.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() != down_revision:
        raise MigrationHold('DEMO_RELEASE_REVISION_MISMATCH')


def upgrade():
    from app.core.config import settings
    cfg = op.get_context().config
    guard = cfg.attributes.get('lac_ws03_qualification') if cfg else None
    demo_guard = cfg.attributes.get('lac_ws03_demo_release') if cfg else None
    if demo_guard is not None:
        if guard is not None:
            raise MigrationHold('CONFLICTING_MIGRATION_GUARDS')
        db = op.get_bind()
        authorize_demo_release(db, settings, demo_guard)
        db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
        create_structures(op)
        return
    if not guard or settings.environment != 'test' or settings.is_demo or not settings.mail_simulation:
        raise RuntimeError('WS03_QUALIFICATION_REQUIRED')
    db = op.get_bind()
    if db.dialect.name != 'postgresql' or not db.in_transaction():
        raise RuntimeError('WS03_POSTGRESQL_TRANSACTION_REQUIRED')
    name, role, address, port = db.execute(sa.text('SELECT current_database(), current_user, host(inet_server_addr()), inet_server_port()')).one()
    directory = Path(db.exec_driver_sql('SHOW data_directory').scalar_one()).resolve()
    if (name != guard['database'] or name not in ('lac_ws01_legacy_qa','compta_ma_test') or role != 'lac_ws01_qa'
            or address != '127.0.0.1' or port != guard['port'] or directory != Path(guard['data_directory']).resolve()):
        raise RuntimeError('WS03_QUALIFICATION_DATABASE_IDENTITY_MISMATCH')
    if db.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() != down_revision:
        raise RuntimeError('WS03_REVISION_MISMATCH')
    db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    create_structures(op)


def downgrade():
    raise RuntimeError('WS03_DESTRUCTIVE_DOWNGRADE_FORBIDDEN')
