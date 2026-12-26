"""Exercise real, unprivileged PostgreSQL sessions in a disposable schema."""
import secrets

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from eda_invites import enable_data
from eda_mcp_roles import SERVICES, check_login, logins, setup
from eda_state import load_state, save_state
from eda_users import bind_service
from test_access import ISSUER, MAIL, access
from test_users import database, migration


def passwords():
    return {s: secrets.token_hex(24) for s in SERVICES}


def provision_logins(d):
    credentials = passwords()
    with psycopg.connect(d.admin) as c:
        schema = c.execute('SELECT current_schema()').fetchone()[0]
        names = logins(schema)
        setup(c, credentials)
        setup(c, credentials)
    d.extra_roles.extend(names.values())
    return {k: make_conninfo(d.admin, user=v, password=credentials[k]) for k, v in names.items()}


def runtime(monkeypatch, service, dsn):
    monkeypatch.delenv('EDA_MCP_ADMIN', raising=False)
    monkeypatch.setenv('EDA_MCP_SERVICE', service)
    monkeypatch.setenv('EDA_LOCAL_OWNER_MODE', '1')
    monkeypatch.setenv('EDA_DATABASE_URL', dsn)


def denied(c, query, params=None):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
        c.execute(query, params)


def test_logins_are_restricted_before_application_code(database):
    d = database
    dsns = provision_logins(d)
    for service, dsn in dsns.items():
        with psycopg.connect(dsn) as c:
            check_login(c, service)
            schema, initial, effective = c.execute(
                'SELECT current_schema(), session_user, current_user').fetchone()
            roles = logins(schema)
            assert initial == effective == roles[service]
            c.execute('RESET ROLE')
            check_login(c, service)
            denied(c, 'CREATE TABLE denied(id int)')
            denied(c, 'ALTER TABLE stock ADD COLUMN forbidden text')
            denied(c, 'TRUNCATE connector_state')
            denied(c, 'SET ROLE eda')
            for other in SERVICES:
                if service != other:
                    denied(c, sql.SQL('SET ROLE {}').format(sql.Identifier(roles[other])))
            for table, owner in [('operations', 'pantry'), ('events', 'pantry'), ('meal_operations', 'meals')]:
                grants = c.execute("""SELECT has_table_privilege(%s, 'SELECT'), has_table_privilege(%s, 'INSERT'),
                                             has_any_column_privilege(%s, 'UPDATE'), has_table_privilege(%s, 'DELETE')
                                      """, (table,) * 4).fetchone()
                assert grants == (service == owner, service == owner,
                                  service == 'pantry' and table == 'operations', False), (service, table)
            denied(c, 'UPDATE operations SET fingerprint=fingerprint')
            if service != 'pantry':
                denied(c, 'SELECT quantity FROM stock')
                denied(c, 'UPDATE stock SET quantity=NULL')
                denied(c, 'SELECT * FROM events')
            if service != 'meals':
                denied(c, 'SELECT * FROM meals')
                denied(c, 'SELECT * FROM recipe_templates')
                denied(c, 'SELECT * FROM nutrition_goals')
            else:
                denied(c, 'DELETE FROM recipe_templates')
                denied(c, 'DELETE FROM nutrition_goals')
                denied(c, 'UPDATE nutrition_goals SET singleton=false')
                denied(c, "INSERT INTO nutrition_goals(settings,revision) VALUES ('{}',7)")
            if service in ('pantry', 'meals'):
                denied(c, 'SELECT * FROM connector_state')
            else:
                denied(c, 'SELECT * FROM stock')
    with psycopg.connect(d.admin) as c:
        with pytest.raises(PermissionError):
            check_login(c, 'pantry')
        c.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(roles['pantry'])))
        with pytest.raises(PermissionError):
            check_login(c, 'pantry')


def test_connector_keys_before_and_after_migration(database, monkeypatch):
    d = database
    dsns = provision_logins(d)
    with psycopg.connect(d.admin) as c:
        for name in ['fatsecret_credentials', 'fatsecret_weight_defaults', 'pantry_sqlite_import']:
            c.execute("INSERT INTO connector_state(key,value) VALUES (%s,'{}')", (name,))
    runtime(monkeypatch, 'fatsecret', dsns['fatsecret'])
    save_state('fatsecret_token', {'fixture': 1}, only_if_absent=True)
    with pytest.raises(ValueError):
        save_state('fatsecret_token', {}, only_if_absent=True)
    for isolated in (False, True):
        if isolated:
            with psycopg.connect(d.admin) as c:
                assert migration.migrate_owner(c)
        runtime(monkeypatch, 'lavka', dsns['lavka'])
        save_state('lavka_config', {'test': 'first'})
        save_state('lavka_config', {'test': 'updated'})
        assert load_state('lavka_config') == {'test': 'updated'}
        assert load_state('fatsecret_token') is None
        with psycopg.connect(dsns['lavka']) as c:
            assert bind_service(c) is isolated
            assert c.execute('SELECT key FROM connector_state').fetchall() == [('lavka_config',)]
            denied(c, "INSERT INTO connector_state(key,value) VALUES ('fatsecret_token','{}')")
            denied(c, "UPDATE connector_state SET key='other'")
        runtime(monkeypatch, 'fatsecret', dsns['fatsecret'])
        assert load_state('fatsecret_token') == {'fixture': 1}
        assert load_state('lavka_config') is None
        with psycopg.connect(dsns['fatsecret']) as c:
            bind_service(c)
            assert {r[0] for r in c.execute('SELECT key FROM connector_state')} == {
                'fatsecret_credentials', 'fatsecret_token', 'fatsecret_weight_defaults'}
            denied(c, "INSERT INTO connector_state(key,value) VALUES ('lavka_config','{}')")
            denied(c, "UPDATE connector_state SET value='{}'")


def test_product_binding_under_local_logins(access, monkeypatch):
    from eda_products import enable_products

    d = access
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_products(c, d.oauth_role)
    dsns = provision_logins(d)
    d.p.DATABASE_URL, d.m.DATABASE_URL = dsns['pantry'], dsns['meals']
    for service in ('pantry', 'meals', 'fatsecret', 'lavka'):
        with psycopg.connect(dsns[service]) as c:
            denied(c, 'SELECT * FROM products')
            denied(c, 'UPDATE products SET alias_of=NULL')
    runtime(monkeypatch, 'pantry', d.p.DATABASE_URL)
    stock = d.p.receive_stock([d.p.StockInput(name='Rice', unit='g')], 'one', 'test')['items'][0]
    runtime(monkeypatch, 'meals', d.m.DATABASE_URL)
    meal = d.m.Meal(name='Lunch', ingredients=[dict(name='RICE', grams='20'), dict(name='Milk')],
                    nutrition=dict(calories_kcal='120', protein_g='4', fat_g='4', carbs_g='17'))
    rice, milk = d.m.save_meals([meal], 'one')['items'][0]['ingredients']
    assert milk['product_id'] != rice['product_id'] == stock['product_id']


def test_original_login_cannot_switch_profile(access, monkeypatch):
    d = access
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
    d.manage('invite')
    with psycopg.connect(d.login) as c:
        guest = c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, 'friend', MAIL)).fetchone()[0]
        assert guest and guest != d.owner
    with psycopg.connect(d.admin) as c:
        c.execute("INSERT INTO connector_state(user_id,key,value) VALUES (%s,'lavka_config','{}')", (guest,))
        c.execute("""INSERT INTO stock(user_id,id,name,unit,location,note,external_ids,updated_at)
                     VALUES (%s,'other','guest','g','','','','')""", (guest,))
        c.execute("INSERT INTO meals(user_id,id,name,meal,note) VALUES (%s,'other','guest','','')", (guest,))
    dsns = provision_logins(d)
    for service, dsn in dsns.items():
        runtime(monkeypatch, service, dsn)
        with psycopg.connect(dsn) as c:
            assert bind_service(c)
            assert c.execute('SELECT id FROM users').fetchall() == [(d.owner,)]
            denied(c, 'SELECT * FROM eda_invitations')
            denied(c, 'SELECT email FROM users')
            denied(c, 'SELECT eda_admit_data(NULL,NULL,NULL)')
            if service != 'lavka':
                denied(c, 'SELECT eda_mcp_lavka_owner(NULL,NULL,NULL)')
            c.execute("SELECT set_config('eda.user_id',%s,true)", (str(guest),))
            assert not c.execute('SELECT id FROM users').fetchall()
            table = {'pantry': 'stock', 'meals': 'meals'}.get(service, 'connector_state')
            assert not c.execute(sql.SQL('SELECT * FROM {}').format(sql.Identifier(table))).fetchall()
            if service == 'lavka':
                denied(c, "INSERT INTO connector_state(key,value) VALUES ('lavka_config','{}')")
            if service == 'pantry':
                denied(c, """INSERT INTO stock(id,name,unit,location,note,external_ids,updated_at)
                             VALUES ('new','test','g','','','','')""")
    with psycopg.connect(d.admin) as c:
        c.execute('UPDATE users SET is_active=false WHERE local_owner')
    with psycopg.connect(dsns['lavka']) as c, pytest.raises(PermissionError):
        bind_service(c)


@pytest.mark.parametrize('isolated', [False, True])
def test_local_writes_and_nutrition(database, monkeypatch, isolated):
    d = database
    if isolated:
        with psycopg.connect(d.admin) as c:
            migration.migrate_owner(c)
    dsns = provision_logins(d)
    d.p.DATABASE_URL, d.m.DATABASE_URL = dsns['pantry'], dsns['meals']
    runtime(monkeypatch, 'pantry', d.p.DATABASE_URL)
    d.p.initialize()
    label = dict(basis_quantity='100', source='label', calories_kcal='150',
                 protein_g='6', fat_g='2', carbs_g='27')
    items = [d.p.StockInput(name='grain', unit='g', quantity='100', nutrition=label)]
    stock = d.p.receive_stock(items, 'batch', 'test')['items'][0]
    assert d.p.receive_stock(items, 'batch', 'test')['already_applied']
    d.p.change_stock([d.p.StockChange(stock_id=stock['id'], action='consume', quantity='1')], 'use', 'test')
    assert len(d.p.stock_history()['events']) == 2
    runtime(monkeypatch, 'meals', d.m.DATABASE_URL)
    d.m.initialize()
    meals = [d.m.Meal(name='Lunch', ingredients=[dict(name='grain', grams='50')])]
    meal = d.m.save_meals(meals, 'meal')['items'][0]
    assert meal['nutrition']['calories_kcal'] == '75.0'
    assert d.m.save_meals(meals, 'meal')['already_applied']
    assert d.m.get_meal(meal['id']) == meal


def test_setup_removes_stale_grants_and_rejects_membership(database):
    d = database
    dsns = provision_logins(d)
    with psycopg.connect(d.admin) as c:
        roles = logins(c.execute('SELECT current_schema()').fetchone()[0])
        fs = sql.Identifier(roles['fatsecret'])
        c.execute(sql.SQL('GRANT SELECT ON stock TO {}').format(fs))
        c.execute(sql.SQL('GRANT UPDATE (result) ON operations TO {}').format(fs))
        setup(c, passwords())
    with psycopg.connect(dsns['fatsecret']) as c:
        denied(c, 'SELECT * FROM stock')
        denied(c, "UPDATE operations SET result='{}'")
    with psycopg.connect(d.admin) as c:
        c.execute(sql.SQL('GRANT {} TO {}').format(sql.Identifier(d.role), fs))
        with pytest.raises(RuntimeError):
            setup(c, passwords())
        c.rollback()


def test_setup_and_runtime_fail_closed(database, monkeypatch):
    d = database
    dsns = provision_logins(d)
    runtime(monkeypatch, 'pantry', d.admin)
    with psycopg.connect(d.admin) as c, pytest.raises(PermissionError):
        bind_service(c)
    with psycopg.connect(dsns['meals']) as c, pytest.raises(PermissionError):
        bind_service(c)
    with psycopg.connect(d.admin) as c:
        c.execute('ALTER TABLE connector_state DISABLE ROW LEVEL SECURITY')
    runtime(monkeypatch, 'lavka', dsns['lavka'])
    with pytest.raises(PermissionError):
        load_state('lavka_config')


def test_setup_rejects_reuse_and_unmanaged_role(database):
    d = database
    values = passwords()
    with psycopg.connect(d.admin) as c:
        for value in ('', values['pantry'], c.info.password):
            with pytest.raises(ValueError):
                setup(c, dict(values, meals=value))
        schema = c.execute('SELECT current_schema()').fetchone()[0]
        roles = logins(schema)
        c.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(roles['lavka'])))
        with pytest.raises(RuntimeError):
            setup(c, values)
        assert not c.execute('SELECT 1 FROM pg_roles WHERE rolname=%s',
                             (roles['pantry'],)).fetchone()
        c.rollback()
