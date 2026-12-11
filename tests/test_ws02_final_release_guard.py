"""DEMO migration guard only; no database connection and no real credentials."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

path = Path(__file__).resolve().parents[1] / 'alembic/versions/ws02b20261211_training_final.py'
spec = importlib.util.spec_from_file_location('ws02_final_release_guard_test', path)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

@pytest.fixture
def inputs(monkeypatch):
    monkeypatch.setenv('DEMO_SEED_ENABLED', 'false')
    settings = SimpleNamespace(is_demo=True, environment='production', mail_simulation=True,
        is_sqlite=False, public_base_url='https://demo.lacompta.ma',
        database_url='postgresql+psycopg://compta_ma_migrator@db/compta_ma',
        alembic_database_url='postgresql+psycopg://compta_ma_migrator@db/compta_ma')
    guard = dict(database='compta_ma', username='compta_ma_migrator', server_addr='172.19.0.2', port=5432,
        backup_verified=True, writers_stopped=True)
    db = Mock()
    db.dialect.name = 'postgresql'
    db.in_transaction.return_value = True
    db.execute.return_value.one.return_value = ('compta_ma', 'compta_ma_migrator', '172.19.0.2', 5432)
    db.exec_driver_sql.return_value.scalar_one.return_value = m.down_revision
    return db, settings, guard


def test_valid_demo_guard(inputs):
    m.authorize_demo_release(*inputs)


@pytest.mark.parametrize('key,value', [('is_demo',False), ('environment','test'),
    ('mail_simulation',False), ('is_sqlite',True), ('public_base_url','https://app.lacompta.ma')])
def test_environment_denied(inputs,key,value):
    db,settings,guard=inputs
    setattr(settings,key,value)
    with pytest.raises(m.MigrationHold,match='DEMO_RELEASE_GUARD_REFUSED'):
        m.authorize_demo_release(db,settings,guard)
    db.execute.assert_not_called()


@pytest.mark.parametrize('key,value', [('backup_verified',False), ('writers_stopped',False),
    ('backup_verified','true'), ('port',True), ('database','postgres'), ('username','')])
def test_bad_guard(inputs,key,value):
    db,settings,guard=inputs
    guard[key]=value
    with pytest.raises(m.MigrationHold):
        m.authorize_demo_release(db,settings,guard)
    db.execute.assert_not_called()


def test_seed_enabled_denied(inputs,monkeypatch):
    monkeypatch.setenv('DEMO_SEED_ENABLED','true')
    with pytest.raises(m.MigrationHold):
        m.authorize_demo_release(*inputs)


def test_missing_guard_denied(inputs):
    db,settings,_=inputs
    with pytest.raises(m.MigrationHold):
        m.authorize_demo_release(db,settings,None)


def test_wrong_runtime_database(inputs):
    db,settings,guard=inputs
    settings.database_url='postgresql+psycopg://app@db/live_db'
    with pytest.raises(m.MigrationHold,match='URL_SCOPE_MISMATCH'):
        m.authorize_demo_release(db,settings,guard)
    db.execute.assert_not_called()


def test_wrong_endpoint(inputs):
    db,settings,guard=inputs
    db.execute.return_value.one.return_value=('demo_db','migrator','172.19.0.3',5432)
    with pytest.raises(m.MigrationHold,match='DATABASE_IDENTITY_MISMATCH'):
        m.authorize_demo_release(db,settings,guard)


def test_wrong_revision(inputs):
    db,settings,guard=inputs
    db.exec_driver_sql.return_value.scalar_one.return_value='another_revision'
    with pytest.raises(m.MigrationHold,match='REVISION_MISMATCH'):
        m.authorize_demo_release(db,settings,guard)


def test_no_transaction(inputs):
    db,settings,guard=inputs
    db.in_transaction.return_value=False
    with pytest.raises(m.MigrationHold):
        m.authorize_demo_release(db,settings,guard)
    db.execute.assert_not_called()


def test_ordinary_upgrade_remains_blocked(inputs, monkeypatch):
    import sys
    db, settings, _ = inputs
    monkeypatch.setitem(sys.modules, 'app.core.config', SimpleNamespace(settings=settings))
    fake_op = Mock()
    fake_op.get_bind.return_value = db
    fake_op.get_context.return_value.config.attributes = {}
    monkeypatch.setattr(m, 'op', fake_op)
    with pytest.raises(RuntimeError, match='WS02_FINAL_QUALIFICATION_REQUIRED'):
        m.upgrade()
    db.execute.assert_not_called()


def test_conflicting_guards_denied(inputs, monkeypatch):
    import sys
    db, settings, guard = inputs
    monkeypatch.setitem(sys.modules, 'app.core.config', SimpleNamespace(settings=settings))
    fake_op = Mock()
    fake_op.get_bind.return_value = db
    fake_op.get_context.return_value.config.attributes = {
        'lac_ws02_final_qualification': {}, 'lac_ws02_final_demo_release': guard}
    monkeypatch.setattr(m, 'op', fake_op)
    with pytest.raises(m.MigrationHold, match='CONFLICTING_MIGRATION_GUARDS'):
        m.upgrade()
    db.execute.assert_not_called()


def test_rehearsal_database(inputs):
    db, settings, guard = inputs
    name = 'lac_ws02final_restore_20261211150000_1234'
    guard['database'] = name
    settings.database_url = settings.alembic_database_url = 'postgresql+psycopg://compta_ma_migrator@db/' + name
    db.execute.return_value.one.return_value = (name, guard['username'], guard['server_addr'], guard['port'])
    m.authorize_demo_release(db, settings, guard)


def test_unapproved_database_denied(inputs):
    db, settings, guard = inputs
    guard['database'] = 'other_db'
    with pytest.raises(m.MigrationHold):
        m.authorize_demo_release(db, settings, guard)
    db.execute.assert_not_called()


def test_runtime_role_denied(inputs):
    db, settings, guard = inputs
    settings.database_url = 'postgresql+psycopg://compta_ma_app@db/compta_ma'
    with pytest.raises(m.MigrationHold, match='URL_SCOPE_MISMATCH'):
        m.authorize_demo_release(db, settings, guard)


def test_demo_upgrade_dispatch(inputs, monkeypatch):
    import sys
    db, settings, guard = inputs
    monkeypatch.setitem(sys.modules, 'app.core.config', SimpleNamespace(settings=settings))
    fake_op = Mock()
    fake_op.get_bind.return_value = db
    fake_op.get_context.return_value.config.attributes = {'lac_ws02_final_demo_release': guard}
    monkeypatch.setattr(m, 'op', fake_op)
    create = Mock()
    monkeypatch.setattr(m, 'create_structures', create)
    m.upgrade()
    create.assert_called_once_with(fake_op)


def test_destructive_downgrade_denied():
    with pytest.raises(RuntimeError, match='WS02_FINAL_DESTRUCTIVE_DOWNGRADE_FORBIDDEN'):
        m.downgrade()
