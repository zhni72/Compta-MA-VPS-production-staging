"""Additive training structures; controlled DEMO release only.

Revision ID: ws02a20261211
Revises: ws01a20261210
"""
import os
import re
from alembic import op
import sqlalchemy as sa

revision = 'ws02a20261211'
down_revision = 'ws01a20261210'
branch_labels = None
depends_on = None


def create_structures(ops):
    ops.create_table('training_spaces',
        sa.Column('id',sa.Integer,primary_key=True),
        sa.Column('organization_id',sa.Integer,nullable=False,unique=True),
        sa.Column('company_id',sa.Integer,nullable=False,unique=True),
        sa.Column('name',sa.String(150),nullable=False),
        sa.Column('kind',sa.String(12),nullable=False),
        sa.Column('owner_id',sa.Integer,sa.ForeignKey('users.id')),
        sa.Column('parent_group_id',sa.Integer,sa.ForeignKey('training_spaces.id')),
        sa.Column('starts_at',sa.DateTime,nullable=False),
        sa.Column('ends_at',sa.DateTime,nullable=False),
        sa.Column('archived_at',sa.DateTime),
        sa.Column('created_by',sa.Integer,sa.ForeignKey('users.id'),nullable=False),
        sa.ForeignKeyConstraint(['company_id','organization_id'],['companies.id','companies.organization_id'],name='fk_training_company_org'),
        sa.CheckConstraint("(kind = 'individual' AND owner_id IS NOT NULL) OR (kind = 'group' AND owner_id IS NULL)",name='ck_training_space_kind'),
        sa.CheckConstraint('ends_at > starts_at',name='ck_training_space_dates'),
        sa.CheckConstraint("parent_group_id IS NULL OR kind = 'individual'",name='ck_training_parent_kind'),
        sa.UniqueConstraint('parent_group_id','owner_id',name='uq_training_group_owner'))
    ops.create_table('training_members',
        sa.Column('space_id',sa.Integer,sa.ForeignKey('training_spaces.id'),primary_key=True),
        sa.Column('user_id',sa.Integer,sa.ForeignKey('users.id'),primary_key=True),
        sa.Column('kind',sa.String(12),nullable=False),
        sa.Column('revoked',sa.Boolean,nullable=False,server_default=sa.false()),
        sa.CheckConstraint("kind IN ('learner', 'trainer')",name='ck_training_member_kind'))
    ops.create_index('ix_training_members_user','training_members',['user_id'])
    ops.create_table('training_tasks',
        sa.Column('id',sa.Integer,primary_key=True),
        sa.Column('space_id',sa.Integer,sa.ForeignKey('training_spaces.id'),nullable=False),
        sa.Column('title',sa.String(150),nullable=False),
        sa.Column('instructions',sa.Text,nullable=False),
        sa.Column('created_by',sa.Integer,sa.ForeignKey('users.id'),nullable=False),
        sa.Column('created_at',sa.DateTime,nullable=False))
    ops.create_index('ix_training_tasks_space_id','training_tasks',['space_id'])
    ops.create_table('training_submissions',
        sa.Column('task_id',sa.Integer,sa.ForeignKey('training_tasks.id'),primary_key=True),
        sa.Column('user_id',sa.Integer,sa.ForeignKey('users.id'),primary_key=True),
        sa.Column('answer',sa.Text,nullable=False),
        sa.Column('submitted_at',sa.DateTime,nullable=False),
        sa.Column('score',sa.Integer),sa.Column('feedback',sa.Text),
        sa.Column('reviewed_by',sa.Integer,sa.ForeignKey('users.id')),
        sa.Column('reviewed_at',sa.DateTime),
        sa.CheckConstraint('score IS NULL OR (score >= 0 AND score <= 20)',name='ck_training_score'))

    ops.create_table('training_invitations',
        sa.Column('request_id',sa.Integer,sa.ForeignKey('account_requests.id'),primary_key=True),
        sa.Column('kind',sa.String(12),nullable=False),
        sa.Column('space_id',sa.Integer,sa.ForeignKey('training_spaces.id')),
        sa.Column('space_name',sa.String(150)),
        sa.CheckConstraint("(kind = 'individual' AND space_name IS NOT NULL) OR (kind IN ('learner', 'trainer') AND space_id IS NOT NULL AND space_name IS NULL)",name='ck_training_invitation_scope'))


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
            or not (guard['database'] == 'compta_ma' or re.fullmatch(r'lac_ws02_restore_[0-9]+_[0-9]+', guard['database']))):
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
    # Only a separately identified temporary qualification cluster is permitted.
    from pathlib import Path
    from app.core.config import settings
    try:
        cfg = op.get_context().config
    except (NameError, AttributeError):
        raise RuntimeError('WS02_RELEASE_QUALIFICATION_REQUIRED') from None
    guard = cfg.attributes.get('lac_ws02_qualification') if cfg else None
    demo_guard = cfg.attributes.get('lac_ws02_demo_release') if cfg else None
    if demo_guard is not None:
        if guard is not None:
            raise MigrationHold('CONFLICTING_MIGRATION_GUARDS')
        db = op.get_bind()
        authorize_demo_release(db, settings, demo_guard)
        db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
        create_structures(op)
        return
    if not guard or settings.environment != 'test' or settings.is_demo or not settings.mail_simulation:
        raise RuntimeError('WS02_RELEASE_QUALIFICATION_REQUIRED')
    db = op.get_bind()
    if db.dialect.name != 'postgresql' or not db.in_transaction():
        raise RuntimeError('WS02_POSTGRESQL_TRANSACTION_REQUIRED')
    name, role, address, port = db.execute(sa.text('SELECT current_database(), current_user, host(inet_server_addr()), inet_server_port()')).one()
    directory = Path(db.exec_driver_sql('SHOW data_directory').scalar_one()).resolve()
    if (name != guard['database'] or name not in ('lac_ws01_legacy_qa','compta_ma_test') or role != 'lac_ws01_qa'
        or address != '127.0.0.1' or port != guard['port'] or directory != Path(guard['data_directory']).resolve()):
        raise RuntimeError('WS02_QUALIFICATION_DATABASE_IDENTITY_MISMATCH')
    db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    create_structures(op)


def downgrade():
    raise RuntimeError('WS02_DESTRUCTIVE_DOWNGRADE_FORBIDDEN')
