"""Cross-account checks in a disposable schema and a unique NOLOGIN test role."""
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
from meals import server as meals
from pantry import migrate_owner as migration, server as pantry


@pytest.fixture
def database(monkeypatch, tmp_path):
    base = os.environ['EDA_DATABASE_URL']
    schema = 'users_test_' + uuid4().hex
    role = 'runtime_' + uuid4().hex
    with psycopg.connect(base) as c:
        c.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        c.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(role)))
    owner = uuid4()
    extra_roles = []
    try:
        admin = make_conninfo(base, options=f'-csearch_path={schema}')
        runtime = make_conninfo(base, options=f'-csearch_path={schema} -crole={role}')
        monkeypatch.setenv('EDA_DATABASE_URL', admin)
        monkeypatch.setenv('PANTRY_SCHEMA', schema)
        monkeypatch.setenv('MEALS_SCHEMA', schema)
        monkeypatch.setenv('PANTRY_BACKUP_DIR', str(tmp_path))
        for service in (pantry, meals):
            monkeypatch.setattr(service, 'DATABASE_URL', admin)
            monkeypatch.setattr(service, 'SCHEMA', schema)
            service.initialize()
        monkeypatch.setattr(migration, 'uuid4', lambda: owner)
        yield SimpleNamespace(p=pantry, m=meals, admin=admin, runtime=runtime, role=role, owner=owner,
                              extra_roles=extra_roles)
    finally:
        with psycopg.connect(base) as c:
            c.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
            for extra in extra_roles:
                c.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(extra)))
            c.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))
            c.execute(sql.SQL('DROP ROLE IF EXISTS {}').format(sql.Identifier(migration.local_role(owner))))


def test_fixture_uses_package_servers(database):
    assert database.p is pantry
    assert database.m is meals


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


def test_identical_retries_are_private_and_eaten_meals_do_not_move_stock(db):
    p, m = db.p, db.m
    inputs = [p.StockInput(name='Рис', unit='g', quantity='200')]
    meals = [m.Meal(name='Каша', status='eaten', ingredients=[dict(name='Рис', grams='30')],
                    nutrition=dict(calories_kcal='120', protein_g='4', fat_g='4', carbs_g='17'))]
    receipts, saved = {}, {}
    for uid in (db.a, db.b):
        with as_user(uid):
            receipts[uid] = p.receive_stock(inputs, 'same', 'test')
            saved[uid] = m.save_meals(meals, 'same')
            assert receipts[uid]['already_applied'] is False
            assert saved[uid]['already_applied'] is False
            assert saved[uid]['items'][0]['status'] == 'eaten'
    assert receipts[db.a]['items'][0]['id'] != receipts[db.b]['items'][0]['id']
    assert saved[db.a]['items'][0]['id'] != saved[db.b]['items'][0]['id']

    for uid in (db.b, db.a):
        with as_user(uid):
            assert p.receive_stock(inputs, 'same', 'test') == dict(receipts[uid], already_applied=True)
            assert m.save_meals(meals, 'same') == dict(saved[uid], already_applied=True)
            assert p.list_stock() == {'count': 1, 'items': receipts[uid]['items']}
            assert m.list_meals() == {'total': 1, 'items': saved[uid]['items']}
            # No application filters. Each journal must expose just this profile's original result.
            with psycopg.connect(db.runtime) as c:
                bind_user(c)
                assert c.execute('SELECT user_id,key,result::jsonb FROM operations').fetchall() == [
                    (uid, 'same', receipts[uid])]
                assert c.execute('SELECT user_id,key,result FROM meal_operations').fetchall() == [
                    (uid, 'same', saved[uid])]
                assert c.execute("""SELECT user_id,operation_key,stock_id,action,before_quantity,after_quantity
                                    FROM events""").fetchall() == [
                    (uid, 'same', receipts[uid]['items'][0]['id'], 'receive', None, '200')]


def test_ingredient_labels_respect_profile_and_ambiguous_lots(db):
    m, p = db.m, db.p
    label = dict(basis_quantity='100', source='label', calories_kcal='150',
                 protein_g='6', fat_g='2', carbs_g='27')
    meal = m.Meal(name='M', ingredients=[dict(name='grain', grams='50')])
    with as_user(db.a):
        lot = p.StockInput(name='grain', unit='g', quantity='100', nutrition=label)
        before = p.receive_stock([lot], 'one', 'test')['items']
        row = m.save_meals([meal], 'one')['items'][0]
        assert row['nutrition']['calories_kcal'] == '75.0'
        assert p.list_stock()['items'] == before
    with as_user(db.b):
        with pytest.raises(ValueError, match='КБЖУ'):
            m.save_meals([meal], 'one')
        assert m.meals_status()['count'] == 0
    with as_user(db.a):
        other = p.StockInput(name='grain', unit='g', nutrition=dict(label, calories_kcal='140'))
        p.receive_stock([other], 'two', 'test')
        with pytest.raises(ValueError, match='КБЖУ'):
            m.save_meals([meal], 'two')
        assert m.list_meals()['items'] == [row]


def test_gram_ingredients_use_label_unit_without_converting_stock(db):
    with as_user(db.a):
        label = dict(basis_quantity='100', source='label', calories_kcal='89',
                     protein_g='1.1', fat_g='0.3', carbs_g='23', estimated=True)
        lots = [db.p.StockInput(name='fruit', unit='pcs', quantity='4', nutrition=dict(label, unit='g')),
                db.p.StockInput(name='other', unit='g', quantity='125', nutrition=dict(label, unit='ml'))]
        before = db.p.receive_stock(lots, 'fruit', 'test')['items']
        meal = db.m.Meal(name='M', ingredients=[dict(name='fruit', grams='50')])
        row = db.m.save_meals([meal], 'one')['items'][0]
        assert row['nutrition']['calories_kcal'] == '44.5' and row['nutrition']['estimated']
        assert all(r['remaining_nutrition'] is None for r in before)
        assert db.p.list_stock()['items'] == before
        meal.ingredients[0].name = 'other'
        with pytest.raises(ValueError, match='КБЖУ'):
            db.m.save_meals([meal], 'two')


def test_meals_and_ingredients(db):
    m = db.m
    portion = dict(calories_kcal='40', protein_g='10', fat_g='0', carbs_g='0')
    with as_user(db.a):
        first = m.Meal(name='A', nutrition=portion, ingredients=[m.Ingredient(name='x')])
        a = m.save_meals([first], 'same')['items'][0]
        assert 'user_id' not in a
    with as_user(db.b):
        assert m.list_meals()['total'] == 0
        with pytest.raises(ValueError):
            m.get_meal(a['id'])
        with pytest.raises(ValueError):
            m.save_meals([m.Meal(name='B', nutrition=portion, meal_id=a['id'], expected_revision=1)], 'edit')
        b = m.save_meals([m.Meal(name='B', nutrition=portion)], 'same')['items'][0]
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


def snapshot(c, migrated=False):
    # Synthetic data only. Compare the full payload, including revision and history.
    projection = sql.SQL("to_jsonb(t) - 'user_id'") if migrated else sql.SQL("to_jsonb(t)")
    return {name: c.execute(sql.SQL('SELECT {} FROM {} t ORDER BY 1').format(
        projection, sql.Identifier(name))).fetchall() for name in migration.DATA_TABLES}


def test_transfer_and_restart(database, monkeypatch):
    d = database
    monkeypatch.setenv('EDA_LOCAL_OWNER_MODE', '1')
    inputs = [d.p.StockInput(name='A', unit='g', quantity=None),
              d.p.StockInput(name='B', unit='g', quantity='30')]
    first = d.p.receive_stock(inputs, 'batch', 'test')
    key = first['items'][1]['id']
    d.p.change_stock([d.p.StockChange(stock_id=key, action='consume', quantity='5')], 'use', 'test')
    label = dict(calories_kcal='40', protein_g='10', fat_g='0', carbs_g='0', source='label')
    meals = [d.m.Meal(name='Lunch', ingredients=[d.m.Ingredient(name='A', grams='12', nutrition=label)])]
    meal = d.m.save_meals(meals, 'batch')['items'][0]
    sample = json.loads(Path('/contracts/menu/v1/recipes.json').read_text(encoding='utf-8'))['oatmeal']
    template = d.m.recipes.Recipe.model_validate(sample)
    recipe = d.m.save_recipe(template, 'template')
    goals = d.m.goals.Settings(daily={'protein_g': {'minimum': '70'}})
    saved_goals = d.m.set_nutrition_goals(goals, 0, 'goals')
    state = {'source': 'fixture'}
    eda_state.save_state('test_setting', state)
    eda_state.save_state('pantry_sqlite_import', {'digest': 'fixture'})
    history = d.p.stock_history()['events']
    stock = d.p.list_stock()['items']

    with psycopg.connect(d.admin) as c:
        before = snapshot(c)
        assert all(before.values())
        c.commit()
        assert migration.migrate_owner(c)
        assert snapshot(c, migrated=True) == before
        assert c.execute('SELECT id, is_admin, email, auth_subject FROM users').fetchall() == [
            (d.owner, True, None, None)]
    with psycopg.connect(d.admin) as c:
        assert not migration.migrate_owner(c)
        assert snapshot(c, migrated=True) == before

    d.p.initialize()
    d.m.initialize()
    assert d.p.list_stock()['items'] == stock
    assert d.p.stock_history()['events'] == history
    assert d.p.receive_stock(inputs, 'batch', 'test')['already_applied']
    assert d.m.save_meals(meals, 'batch')['already_applied']
    assert d.m.get_meal(meal['id']) == meal
    assert d.m.get_recipe(recipe['id'])['template'] == sample
    assert d.m.save_recipe(template, 'template')['already_applied']
    assert d.m.get_nutrition_goals() == dict(revision=1, settings=saved_goals['settings'])
    assert d.m.set_nutrition_goals(goals, 0, 'goals')['already_applied']
    assert eda_state.load_state('test_setting') == state
    with pytest.raises(ValueError):
        eda_state.save_state('test_setting', {}, only_if_absent=True)
    eda_state.save_state('test_setting', {'updated': True})
    assert eda_state.load_state('test_setting') == {'updated': True}
    d.p.change_stock([d.p.StockChange(stock_id=key, action='set', quantity='16',
                                     expected_revision=2)], 'count', 'test')
    assert d.p.stock_history()['events'][0]['id'] > history[0]['id']
    with d.p.connect() as c:
        assert c.execute("SELECT row_security_active('stock') AS active").fetchone()['active']
    monkeypatch.delenv('EDA_LOCAL_OWNER_MODE')
    with pytest.raises(PermissionError):
        d.p.list_stock()


def test_transfer_rollback(database, monkeypatch):
    d = database
    eda_state.save_state('test_setting', {'stored': True})

    def fail_verification(_):
        raise RuntimeError('simulated verification failure')

    monkeypatch.setattr(migration, 'bind_user', fail_verification)
    with psycopg.connect(d.admin) as c:
        with pytest.raises(RuntimeError, match='simulated verification failure'):
            migration.migrate_owner(c)
        assert not has_users(c)
        assert not c.execute('SELECT 1 FROM pg_roles WHERE rolname=%s',
                             (migration.local_role(d.owner),)).fetchone()
    assert eda_state.load_state('test_setting') == {'stored': True}


def test_no_owner_fallback_in_shared_schema(database, monkeypatch):
    d = database
    monkeypatch.setenv('EDA_LOCAL_OWNER_MODE', '1')
    with psycopg.connect(d.admin) as c:
        migration.migrate_owner(c)
        c.execute('UPDATE users SET is_active=false')
    with pytest.raises(PermissionError):
        eda_state.load_state('x')
    with psycopg.connect(d.admin) as c:
        c.execute('UPDATE users SET is_active=true')
        c.execute("INSERT INTO users(auth_subject,email) VALUES ('other','b@example.invalid')")
    with pytest.raises(PermissionError):
        d.p.list_stock()
    with psycopg.connect(d.admin) as c, pytest.raises(PermissionError):
        migration.migrate_owner(c)
