"""Profile goals. All data and PostgreSQL schemas are disposable fixtures."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import psycopg
import pytest
from psycopg import sql

from eda_invites import enable_data
from eda_menu_profile import optimize_mcp_menu
from eda_nutrition_goals import Settings, resolve, validate
from eda_products import enable_products
from eda_users import as_user, bind_user
from meals.optimizer import optimize_meal
from test_access import ISSUER, MAIL, access
from test_mcp_roles import provision_logins, runtime
from test_menu_contract import menu_examples, menu_schema
from test_menu_preferences import install_preview, preview
from test_personal import call, exercise, personal
from test_users import database, db


DAILY = dict(calories_kcal=dict(target='2200', minimum='1800', maximum='2400', tolerance='100'),
             protein_g=dict(minimum='80'), fat_g=dict(target='65.5'))
SAVED = dict(daily=DAILY, meals_per_day=dict(target=3, minimum=2),
             cooking_minutes_per_day=dict(target=30, maximum=45),
             budget_rub=dict(period_days=7, target='3500.50', maximum='4000'))


def test_preview_is_sparse_and_only_tightens_bounds():
    saved = Settings(**SAVED)
    once = Settings(daily=dict(calories_kcal=dict(target='2000', maximum='3000'),
                               fat_g=dict(tolerance='2.5')),
                    meals_per_day=dict(target=4), cooking_minutes_per_day=dict(maximum=35),
                    budget_rub=dict(period_days=7, maximum='3800'))
    result = resolve(saved, once)
    assert result['daily'] == dict(DAILY, calories_kcal=dict(DAILY['calories_kcal'], target='2000'),
                                   fat_g=dict(target='65.5', tolerance='2.5'))
    assert result['meals_per_day'] == dict(target=4, minimum=2)
    assert result['cooking_minutes_per_day'] == dict(target=30, maximum=35)
    assert result['budget_rub'] == dict(period_days=7, target='3500.50', maximum='3800')
    assert saved.payload() == SAVED and once.daily.calories_kcal.maximum == '3000'
    assert resolve(saved, Settings()) == SAVED
    tight = resolve(saved, Settings(daily=dict(calories_kcal=dict(maximum='2000'))))
    assert tight['daily']['calories_kcal'] == dict(DAILY['calories_kcal'], maximum='2000')
    with pytest.raises(ValueError):
        resolve(saved, Settings(daily=dict(protein_g=dict(maximum='70'))))
    with pytest.raises(ValueError):
        resolve(saved, Settings(budget_rub=dict(period_days=1, target='500')))


@pytest.mark.parametrize('bad', [
    dict(daily=dict(calories_kj=dict(target='8000'))),
    dict(portion=dict(protein_g=dict(target='20', unit='kg'))),
    dict(portion=dict(carbs_g=dict(maximum='1.1234567'))),
    dict(portion=dict(fat_g=dict(target='NaN'))),
    dict(daily=dict(fat_g=dict(target=12.3))),
    dict(daily=dict(calories_kcal=dict(target='0'))),
    dict(daily=dict(calories_kcal=dict(tolerance='30'))),
    dict(daily=dict(protein_g=dict(target='20', tolerance='-1'))),
    dict(portion=dict(fat_g=dict(minimum='10', maximum='9.99'))),
    dict(meals_per_day=dict(target=True)), dict(meals_per_day=dict(target=0)),
    dict(meals_per_day=dict(target=3, minimum=4)), dict(meals_per_day=dict(target=2.5)),
    dict(cooking_minutes_per_day=dict(maximum=1441)),
    dict(budget_rub=dict(target='2000')), dict(budget_rub=dict(period_days=0, maximum='5')),
    dict(budget_rub=dict(period_days=7, target='10.001')),
    dict(budget_rub=dict(period_days=7, maximum='100', currency='USD')),
    dict(budget_rub=dict(period_days=7, maximum='10', target='11')),
    dict(user_id='other'),
])
def test_invalid_settings(bad):
    with pytest.raises(ValueError):
        validate(Settings(**bad).payload())


def test_profile_tools_replay_and_reset(personal):
    d = personal

    async def check(client):
        read, write = 'get_nutrition_goals', 'set_nutrition_goals'
        params = dict(settings=SAVED, expected_revision=0, operation_key='first')
        initial = dict(settings={}, revision=0)
        assert await call(client, d.friend, read) == initial
        first = await call(client, d.friend, write, **params)
        assert first == dict(settings=SAVED, revision=1, operation_key='first', already_applied=False)
        assert await call(client, d.local, read) == initial
        owner = dict(daily=dict(carbs_g=dict(target='0')))
        await call(client, d.local, write, **dict(params, settings=owner))
        assert await call(client, d.local, read) == dict(settings=owner, revision=1)
        once = dict(daily=dict(calories_kcal=dict(target='1900')))
        result = await call(client, d.friend, read, overrides=once)
        assert result['effective']['daily']['calories_kcal']['target'] == '1900'
        assert 'carbs_g' not in result['effective']['daily']
        assert result['settings'] == SAVED
        await call(client, d.friend, write, fail=True, **dict(params, settings=owner))
        await call(client, d.friend, write, fail=True, **dict(params, operation_key='stale'))
        await call(client, d.friend, write, fail=True, settings=dict(daily=dict(fat_g=dict(target='-5'))),
                   operation_key='reset', expected_revision=1)
        assert await call(client, d.friend, read) == dict(settings=SAVED, revision=1)
        await call(client, d.friend, write, settings={}, expected_revision=1, operation_key='reset')
        assert await call(client, d.friend, write, **params) == dict(first, already_applied=True)
        assert await call(client, d.friend, read) == dict(settings={}, revision=2)
        assert await call(client, d.local, read) == dict(settings=owner, revision=1)
        assert (await call(client, d.friend, 'meals_status'))['count'] == 0

    exercise(d, check)


def test_concurrent_updates_and_storage_guards(db):
    def update(key):
        with as_user(db.a):
            try:
                return db.m.set_nutrition_goals(Settings(meals_per_day=dict(target=key)), 1, str(key))['revision']
            except ValueError as error:
                assert 'устарела' in str(error)
                return 0

    with as_user(db.a):
        db.m.set_nutrition_goals(Settings(**SAVED), 0, 'start')
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(update, (3, 4))) == [0, 2]
    with as_user(db.b), psycopg.connect(db.runtime) as c:
        bind_user(c)
        assert not c.execute('SELECT * FROM nutrition_goals').fetchall()
        assert c.execute("UPDATE nutrition_goals SET settings='{}'").rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("INSERT INTO nutrition_goals(user_id,settings) VALUES (%s,'{}')", (db.a,))
    with psycopg.connect(db.admin) as c:
        assert c.execute('SELECT count(*) FROM meal_operations').fetchone() == (2,)
        c.execute('ALTER TABLE nutrition_goals DISABLE ROW LEVEL SECURITY')
    with as_user(db.b):
        with pytest.raises(PermissionError):
            db.m.get_nutrition_goals()
        with pytest.raises(PermissionError):
            db.m.set_nutrition_goals(Settings(), 0, 'start')
    with psycopg.connect(db.admin) as c, pytest.raises(PermissionError):
        db.m.goals.prepare_schema(c)


@pytest.mark.parametrize('first', ['setup-mcp', 'enable-data'])
def test_upgrade_preserves_old_meals_and_versions(access, monkeypatch, first):
    d = access
    with psycopg.connect(d.admin) as c:
        c.execute('DROP TABLE nutrition_goals')
        c.execute("""INSERT INTO meals(user_id, id, name, meal, note, revision)
                     VALUES (%s,'old','Рис','Обед','',7)""", (d.owner,))
        c.execute("""INSERT INTO meal_ingredients(user_id, meal_id, position, name, note)
                     VALUES (%s,'old',0,'Рис','')""", (d.owner,))
    old = d.m.get_meal('old')
    assert old['revision'] == 7 and old['ingredients'][0]['grams'] is None
    with pytest.raises(ValueError, match='обновить схему'):
        d.m.get_nutrition_goals()
    if first == 'setup-mcp':
        dsns = provision_logins(d)
    else:
        with psycopg.connect(d.admin) as c:
            enable_data(c, d.oauth_role)
    d.m.set_nutrition_goals(Settings(**SAVED), 0, 'original')
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_data(c, d.oauth_role)
    if first == 'enable-data':
        dsns = provision_logins(d)
    with psycopg.connect(d.login) as c:
        assert c.execute("""SELECT has_column_privilege('nutrition_goals','settings','INSERT'),
                                   has_column_privilege('nutrition_goals','revision','INSERT'),
                                   has_table_privilege('nutrition_goals','DELETE')""").fetchone() == (True, False, False)
    d.m.DATABASE_URL = dsns['meals']
    runtime(monkeypatch, 'meals', dsns['meals'])
    assert d.m.get_nutrition_goals() == dict(revision=1, settings=SAVED)
    assert d.m.set_nutrition_goals(Settings(**SAVED), 0, 'original')['already_applied']
    assert d.m.get_meal('old') == old


def test_optimization_reads_only_portion_and_rechecks_revision(personal, preview):
    d = personal
    catalog, cases, _, facts = preview
    request = dict(cases['select']['request'], targets={'calories_kcal': '375'})
    with psycopg.connect(d.login) as c:
        uid, = c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, 'friend', MAIL)).fetchone()
    with psycopg.connect(d.admin) as c:
        c.execute(sql.SQL("""
            CREATE TABLE eda_food_preferences(user_id uuid PRIMARY KEY, allergies text[], preferences text[],
                unwanted text[], share_mcp boolean);
            ALTER TABLE eda_food_preferences ENABLE ROW LEVEL SECURITY;
            CREATE POLICY own ON eda_food_preferences USING (user_id=current_setting('eda.user_id')::uuid);
            GRANT SELECT ON eda_food_preferences TO {};
            INSERT INTO eda_food_preferences SELECT id, '{{}}', '{{}}', '{{}}', true FROM users
        """).format(sql.Identifier(d.oauth_role)))
        enable_products(c, d.oauth_role)
        install_preview(c, catalog)

    with as_user(uid, data_dsn=d.login):
        d.m.set_nutrition_goals(Settings(**SAVED), 0, 'day')
        missing = optimize_mcp_menu(catalog, request, facts)
        assert missing.search_status == 'missing_data'
        assert {i['field'] for i in missing.response['issues']} == {
            'targets.protein_g', 'targets.fat_g', 'targets.carbs_g'}
        portion = {key: dict(target=value) for key, value in cases['select']['request']['targets'].items()}
        portion['calories_kcal'] = dict(target='340', maximum='360', tolerance='2')
        settings = Settings(**SAVED, portion=portion)
        d.m.set_nutrition_goals(settings, 1, 'portion')
        with patch('meals.optimizer.optimize_meal', wraps=optimize_meal) as solve:
            result = optimize_mcp_menu(catalog, request, facts)
        assert solve.call_args.kwargs['tolerances'] == {'calories_kcal': '2'}
        assert result.response['dish']['nutrition']['calories_kcal'] == '354.0'
        assert result.response['dish']['deviation']['calories_kcal'] == '-21.0'
        assert d.m.get_nutrition_goals() == dict(settings=settings.payload(), revision=2)

        def edit(*args, **kwargs):
            solved = optimize_meal(*args, **kwargs)
            # Even a change masked by the request must invalidate the old snapshot.
            updated = dict(portion, calories_kcal=dict(portion['calories_kcal'], target='350'))
            d.m.set_nutrition_goals(Settings(**SAVED, portion=updated), 2, 'edit')
            return solved

        with patch('meals.optimizer.optimize_meal', side_effect=edit):
            stale = optimize_mcp_menu(catalog, request, facts)
        assert stale.search_status == 'missing_data' and 'dish' not in stale.response
        assert stale.response['issues'][0]['field'] == 'targets'
