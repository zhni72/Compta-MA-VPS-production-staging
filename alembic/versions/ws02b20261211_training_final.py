"""Paramétrage formation et confirmation administrative limitée à une session.

Migration DEMO explicite uniquement; LIVE interdit.
"""
import os
import re
from pathlib import Path
from alembic import op
import sqlalchemy as sa

revision = 'ws02b20261211'
down_revision = 'ws02a20261211'
branch_labels = None
depends_on = None


def create_structures(ops):
    ops.add_column('training_spaces', sa.Column('description', sa.Text(), nullable=False, server_default=''))
    ops.add_column('training_spaces', sa.Column('objectives', sa.Text(), nullable=False, server_default=''))
    ops.add_column('training_spaces', sa.Column('max_learners', sa.Integer(), nullable=True))
    ops.add_column('training_spaces', sa.Column('draft', sa.Boolean(), nullable=False, server_default=sa.false()))
    ops.add_column('training_spaces', sa.Column('responsible_trainer_id', sa.Integer(), nullable=True))
    ops.create_foreign_key('fk_training_responsible_trainer', 'training_spaces', 'users', ['responsible_trainer_id'], ['id'])
    ops.create_check_constraint('ck_training_capacity', 'training_spaces', "max_learners IS NULL OR (max_learners BETWEEN 1 AND 500 AND kind = 'group')")
    ops.add_column('training_invitations', sa.Column('options_json', sa.Text(), nullable=True))
    ops.create_table('training_admin_grants',
        sa.Column('jti', sa.String(64), sa.ForeignKey('user_sessions.jti', ondelete='CASCADE'), primary_key=True),
        sa.Column('expires_at', sa.DateTime(), nullable=False))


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
            or not (guard['database'] == 'compta_ma' or re.fullmatch(r'lac_ws02final_restore_[0-9]+_[0-9]+', guard['database']))):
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
    guard = cfg.attributes.get('lac_ws02_final_qualification') if cfg else None
    demo_guard = cfg.attributes.get('lac_ws02_final_demo_release') if cfg else None
    if demo_guard is not None:
        if guard is not None:
            raise MigrationHold('CONFLICTING_MIGRATION_GUARDS')
        db = op.get_bind()
        authorize_demo_release(db, settings, demo_guard)
        db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
        create_structures(op)
        return
    if not guard or settings.environment != 'test' or settings.is_demo or not settings.mail_simulation:
        raise RuntimeError('WS02_FINAL_QUALIFICATION_REQUIRED')
    db = op.get_bind()
    if db.dialect.name != 'postgresql' or not db.in_transaction():
        raise RuntimeError('WS02_FINAL_POSTGRESQL_TRANSACTION_REQUIRED')
    name, role, address, port = db.execute(sa.text('SELECT current_database(), current_user, host(inet_server_addr()), inet_server_port()')).one()
    directory = Path(db.exec_driver_sql('SHOW data_directory').scalar_one()).resolve()
    if (name != guard['database'] or name not in ('lac_ws01_legacy_qa','compta_ma_test') or role != 'lac_ws01_qa'
            or address != '127.0.0.1' or port != guard['port'] or directory != Path(guard['data_directory']).resolve()):
        raise RuntimeError('WS02_FINAL_QUALIFICATION_DATABASE_IDENTITY_MISMATCH')
    if db.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() != down_revision:
        raise RuntimeError('WS02_FINAL_REVISION_MISMATCH')
    db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    create_structures(op)


def downgrade():
    raise RuntimeError('WS02_FINAL_DESTRUCTIVE_DOWNGRADE_FORBIDDEN')
