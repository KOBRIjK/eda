"""Cross-account checks in a disposable schema and a unique NOLOGIN test role."""
import importlib.util
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

import eda_state
from eda_users import as_user, bind_user, enable_user_isolation, has_users


def service(name):
    spec = importlib.util.spec_from_file_location(name, f'/app/{name}/server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def database(monkeypatch, tmp_path):
    base = os.environ['EDA_DATABASE_URL']
    schema = 'users_test_' + uuid4().hex
    role = 'runtime_' + uuid4().hex
    with psycopg.connect(base) as c:
        c.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        c.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(role)))
    try:
        admin = make_conninfo(base, options=f'-csearch_path={schema}')
        runtime = make_conninfo(base, options=f'-csearch_path={schema} -crole={role}')
        monkeypatch.setenv('EDA_DATABASE_URL', admin)
        monkeypatch.setenv('PANTRY_SCHEMA', schema)
        monkeypatch.setenv('MEALS_SCHEMA', schema)
        monkeypatch.setenv('PANTRY_BACKUP_DIR', str(tmp_path))
        pantry, meals = service('pantry'), service('meals')
        pantry.initialize()
        meals.initialize()
        yield SimpleNamespace(p=pantry, m=meals, admin=admin, runtime=runtime, role=role)
    finally:
        with psycopg.connect(base) as c:
            c.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
            c.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))


@pytest.fixture
def db(database, monkeypatch):
    d = database
    d.a, d.b = uuid4(), uuid4()
    with psycopg.connect(d.admin) as c:
        enable_user_isolation(c, d.role)
        for uid, name in [(d.a, 'a'), (d.b, 'b')]:
            c.execute('INSERT INTO users(id, auth_subject, email) VALUES (%s,%s,%s)',
                      (uid, name, name + '@example.invalid'))
        enable_user_isolation(c, d.role)
    monkeypatch.setenv('EDA_DATABASE_URL', d.runtime)
    d.p.DATABASE_URL = d.m.DATABASE_URL = d.runtime
    d.p.initialize()
    d.m.initialize()
    eda_state.initialize_state()
    return d


def test_existing_data_requires_separate_migration(database):
    d = database
    item = d.p.receive_stock([d.p.StockInput(name='A', unit='g')], 'one', 'test')
    with psycopg.connect(d.admin) as c:
        with pytest.raises(RuntimeError, match='owner migration'):
            enable_user_isolation(c, d.role)
        assert not has_users(c)
    assert d.p.list_stock()['items'] == item['items']
    with as_user(uuid4()), pytest.raises(PermissionError):
        d.p.list_stock()


def test_identity_and_role_checks(db):
    with pytest.raises(PermissionError):
        db.m.list_meals()
    with as_user(uuid4()), pytest.raises(PermissionError):
        eda_state.load_state('x')
    with as_user(db.a), psycopg.connect(db.admin) as c, pytest.raises(PermissionError):
        bind_user(c)
    with psycopg.connect(db.admin) as c:
        c.execute('UPDATE users SET is_active=false WHERE id=%s', (db.a,))
    with as_user(db.a), pytest.raises(PermissionError):
        db.p.pantry_status()
    with as_user(db.b):
        assert db.p.pantry_status()['stock_batches'] == 0
    with pytest.raises(PermissionError):
        db.p.pantry_status()


def test_isolated_stock_history_and_snapshot(db):
    p = db.p
    with as_user(db.a):
        a = p.receive_stock([p.StockInput(name='A', unit='g')], 'same', 'test')['items'][0]
        assert 'user_id' not in a
    with as_user(db.b):
        assert p.list_stock()['items'] == []
        items = [p.StockInput(name='B', unit='g', quantity='4')]
        b = p.receive_stock(items, 'same', 'test')['items'][0]
        assert p.receive_stock(items, 'same', 'test')['already_applied']
        with pytest.raises(ValueError):
            p.change_stock([p.StockChange(stock_id=i, action='consume', quantity='1')
                            for i in [b['id'], a['id']]], 'change', 'test')
        assert p.list_stock()['items'] == [b]
        assert p.stock_history(a['id'])['events'] == []
        assert [e['stock_id'] for e in p.stock_history()['events']] == [b['id']]
        snapshot = Path(p.backup_pantry()['backup']).read_text(encoding='utf-8')
        assert a['id'] not in snapshot and 'user_id' not in snapshot
        assert json.loads(snapshot)['stock'][0]['id'] == b['id']
    with as_user(db.a):
        assert p.list_stock()['items'] == [a]


def test_meals_and_ingredients(db):
    m = db.m
    with as_user(db.a):
        a = m.save_meals([m.Meal(name='A', ingredients=[m.Ingredient(name='x')])], 'same')['items'][0]
        assert 'user_id' not in a
    with as_user(db.b):
        assert m.list_meals()['total'] == 0
        with pytest.raises(ValueError):
            m.get_meal(a['id'])
        with pytest.raises(ValueError):
            m.save_meals([m.Meal(name='B', meal_id=a['id'], expected_revision=1)], 'edit')
        b = m.save_meals([m.Meal(name='B')], 'same')['items'][0]
        assert m.list_meals()['items'] == [b]
        with psycopg.connect(db.runtime) as c, pytest.raises(psycopg.errors.ForeignKeyViolation):
            bind_user(c)
            c.execute("INSERT INTO meal_ingredients(meal_id,position,name,note) VALUES (%s,1,'x','')",
                      (a['id'],))
    with as_user(db.a):
        assert m.get_meal(a['id']) == a


def test_state_and_concurrent_contexts(db):
    def write(uid, label):
        with as_user(uid):
            eda_state.save_state('shared', label, only_if_absent=True)
            with pytest.raises(ValueError):
                eda_state.save_state('shared', 'replacement', only_if_absent=True)
            eda_state.save_state('shared', label + '2')
            return eda_state.load_state('shared')

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(write, (db.a, db.b), ('A', 'B'))) == ['A2', 'B2']
    with as_user(db.a):
        with as_user(db.b):
            assert eda_state.load_state('shared') == 'B2'
        assert eda_state.load_state('shared') == 'A2'


def test_database_enforces_policy_without_application_filters(db):
    with psycopg.connect(db.runtime) as c:
        with as_user(db.a), c.transaction():
            bind_user(c)
            c.execute("INSERT INTO connector_state(key,value) VALUES ('x','1')")
            assert c.execute('SELECT id FROM users').fetchall() == [(db.a,)]
        assert not c.execute('SELECT * FROM connector_state').fetchall()
        c.commit()
        with as_user(db.b), c.transaction():
            bind_user(c)
            assert c.execute("UPDATE connector_state SET value='2'").rowcount == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute("INSERT INTO connector_state(user_id,key,value) VALUES (%s,'y','1')", (db.a,))
