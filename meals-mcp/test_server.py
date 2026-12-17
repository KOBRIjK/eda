"""All writes are confined to a unique temporary PostgreSQL schema."""
import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest


@pytest.fixture
def service():
    spec = importlib.util.spec_from_file_location('meals_server', '/app/meals/server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.SCHEMA = 'meals_test_' + uuid4().hex
    with psycopg.connect(module.DATABASE_URL, autocommit=True) as c:
        c.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(module.SCHEMA)))
    try:
        module.initialize()
        yield module
    finally:
        with psycopg.connect(module.DATABASE_URL, autocommit=True) as c:
            c.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(module.SCHEMA)))


def test_persistence_retry_and_search(service):
    s = service
    meal = s.Meal(name='Каша', grams='250.5', date='2026-12-05', meal='Завтрак',
                  ingredients=[s.Ingredient(name='Крупа', grams='50'), s.Ingredient(name='Вода')])
    first = s.save_meals([meal], 'one')
    saved = first['items'][0]
    s.initialize()
    assert s.get_meal(saved['id']) == saved
    assert saved['ingredients'][1]['grams'] is None
    assert s.list_meals('КАША', '2026-12-05')['items'] == [saved]
    assert s.list_meals(date_filter='2026-12-06')['total'] == 0
    assert s.save_meals([meal], 'one')['already_applied']
    with pytest.raises(ValueError, match='operation_key'):
        s.save_meals([s.Meal(name='Другое')], 'one')
    assert s.meals_status()['count'] == 1


def test_atomic_update_and_revision(service):
    s = service
    original = s.save_meals([s.Meal(name='Суп', ingredients=[s.Ingredient(name='Вода')])], 'create')['items'][0]
    update = s.Meal(name='Суп новый', meal_id=original['id'], expected_revision=1,
                    ingredients=[s.Ingredient(name='Картофель', grams='120')])
    missing = s.Meal(name='Нет', meal_id='missing', expected_revision=1)
    with pytest.raises(ValueError):
        s.save_meals([update, missing], 'fail')
    assert s.get_meal(original['id']) == original
    with s.connect() as c:
        assert c.execute("SELECT count(*) AS n FROM meal_operations WHERE key='fail'").fetchone()['n'] == 0
    def attempt(key):
        try:
            return s.save_meals([update], key)
        except ValueError:
            return None
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, ['update-a', 'update-b']))
    assert sum(r is not None for r in results) == 1
    saved = s.get_meal(original['id'])
    assert saved['revision'] == 2
    assert [i['name'] for i in saved['ingredients']] == ['Картофель']


def test_concurrent_retry(service):
    s = service
    def save(_):
        return s.save_meals([s.Meal(name='Омлет')], 'same')
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(save, range(2)))
    assert results[0]['items'] == results[1]['items']
    assert s.meals_status()['count'] == 1


@pytest.mark.parametrize('weight', ['-1', '0', 'NaN', 'Infinity', 'abc', '0.0000001', '1000000001'])
def test_invalid_weight(service, weight):
    s = service
    with pytest.raises(ValueError):
        s.save_meals([s.Meal(name='Ок'), s.Meal(name='Ошибка', ingredients=[s.Ingredient(name='Рис', grams=weight)])], 'bad')
    assert s.meals_status()['count'] == 0


def test_database_errors_redacted(service):
    service.DATABASE_URL = 'postgresql://secret-user:secret-password@127.0.0.1:1/private?connect_timeout=1'
    try:
        with pytest.raises(RuntimeError) as error:
            service.meals_status()
        assert 'secret' not in str(error.value)
    finally:
        service.DATABASE_URL = os.environ['EDA_DATABASE_URL']


def test_upgrade_preserves_old_meal_and_operation(service):
    s = service
    with s.connect(True) as c:
        c.execute('ALTER TABLE meals DROP COLUMN status, DROP COLUMN recipe, DROP COLUMN nutrition')
        c.execute('ALTER TABLE meal_ingredients DROP COLUMN nutrition')
    original = s.Meal(name='Суп', grams='350', note='Варить 15 минут.',
                      ingredients=[s.Ingredient(name='Рис', grams='25')])
    old = s.save_meals([original], 'legacy')['items'][0]
    assert 'status' not in old
    s.initialize()
    s.initialize()
    assert s.get_meal(old['id']) == dict(old, status='planned', recipe='', nutrition=None)
    replay = s.save_meals([original], 'legacy')
    assert replay['already_applied'] and replay['items'] == [old]


def test_meal_card_edits_and_replay(service):
    s = service
    meal = s.Meal(name='Каша', date='2026-12-17', meal='Завтрак', grams='320', note='Заметка',
                  ingredients=[s.Ingredient(name='Вода'), s.Ingredient(name='Овёс', grams='55')],
                  recipe='Добавить воду.\nВарить.', nutrition=dict(calories_kcal='200', fat_g='0'))
    first = s.save_meals([meal], 'new')['items'][0]
    mid = first['id']
    assert first['nutrition']['fat_g'] == '0' and first['nutrition']['carbs_g'] is None
    assert first['status'] == 'planned'
    cooked = s.MealDetails(status='cooked')
    eaten = s.MealDetails(status='eaten')
    edited = s.update_meal_card(mid, 1, cooked, 'cook')['items'][0]
    assert edited == dict(first, status='cooked', revision=2, updated_at=edited['updated_at'])
    assert s.update_meal_card(mid, 1, cooked, 'cook')['already_applied']
    with pytest.raises(ValueError, match='operation_key'):
        s.update_meal_card(mid, 1, eaten, 'cook')
    with pytest.raises(ValueError, match='устарела'):
        s.update_meal_card(mid, 1, eaten, 'stale')
    assert s.get_meal(mid) == edited
    replacement = s.Meal(name=meal.name, ingredients=meal.ingredients, meal_id=mid, expected_revision=2)
    after = s.save_meals([replacement], 'replace')['items'][0]
    assert after['status'] == 'cooked' and after['recipe'] == meal.recipe
    assert after['nutrition'] == first['nutrition']
    s.update_meal_card(mid, 3, eaten, 'eat')
    assert s.list_meals()['items'][0]['status'] == 'eaten'
    s.update_meal_card(mid, 4, s.MealDetails(status='planned', nutrition=None), 'correct')
    assert s.get_meal(mid)['nutrition'] is None and s.get_meal(mid)['status'] == 'planned'


@pytest.mark.parametrize('bad', [
    dict(status='unknown'), dict(recipe='x' * 8001), dict(nutrition={}),
    *(dict(nutrition=dict(protein_g=n)) for n in ('-1', 'Infinity', 'NaN', '1e10', '1e-7', 'x')),
])
def test_invalid_card(service, bad):
    with pytest.raises(ValueError):
        service.Meal(name='Каша', **bad)


LABEL = dict(calories_kcal='120', protein_g='10', fat_g='4', carbs_g='11', source='label')


def test_ingredients_recalculate_and_replace_old_values(service):
    s = service
    ingredients = [s.Ingredient(name='A', grams='50', nutrition=LABEL),
                   s.Ingredient(name='B', grams='50', nutrition=LABEL)]
    first = s.save_meals([s.Meal(name='M', ingredients=ingredients, nutrition={'fat_g': '999'})],
                         'new')['items'][0]
    assert first['nutrition'] == dict(calories_kcal='120.0', protein_g='10.0', fat_g='4.0',
                                      carbs_g='11.0', source='По ингредиентам',
                                      estimated=False, method='ingredients')
    mid = first['id']
    with pytest.raises(ValueError, match='автоматически'):
        s.update_meal_card(mid, 1, s.MealDetails(nutrition=None), 'manual')
    revised = s.Meal(name='M', meal_id=mid, expected_revision=1,
                     ingredients=[dict(name='A', grams='25'), dict(name='B', grams='50')])
    changed = s.save_meals([revised], 'change')['items'][0]
    assert changed['nutrition']['calories_kcal'] == '90.0'
    assert s.save_meals([revised], 'change')['already_applied']
    revised.expected_revision = 2
    revised.ingredients[0].grams = None
    assert s.save_meals([revised], 'unknown')['items'][0]['nutrition'] is None
    other = s.Meal(name='Copy', ingredients=[dict(name='A', grams='10')])
    assert s.save_meals([other], 'reuse')['items'][0]['nutrition']['protein_g'] == '1.0'
    other.ingredients[0].note = 'other preparation'
    assert s.save_meals([other], 'different')['items'][0]['nutrition'] is None


def test_units_round_once_and_exclusions(service):
    s = service
    small = dict(LABEL, protein_g='0.04')
    items = [dict(name='A', grams='100', nutrition=small),
             dict(name='B', nutrition=dict(small, unit='ml', quantity='100')),
             dict(name='C', nutrition=dict(small, unit='pcs', quantity='2', basis_quantity='2')),
             dict(name='D', nutrition=dict(exclude_reason='pinch'))]
    result = s.save_meals([s.Meal(name='M', ingredients=items)], 'new')['items'][0]
    assert result['nutrition']['protein_g'] == '0.1'
    assert result['nutrition']['calories_kcal'] == '360.0'
    assert result['nutrition']['estimated'] and result['ingredients'][1]['grams'] is None
    new = s.Meal(name='N', ingredients=[dict(name='B')])
    assert s.save_meals([new], 'no-quantity')['items'][0]['nutrition'] is None
    for bad in [dict(LABEL, basis_quantity='0'), dict(LABEL, unit='ml'),
                dict(LABEL, quantity='1'), dict(LABEL, carbs_g=None),
                dict(LABEL, unit='pcs', quantity='1'), dict(exclude_reason='pinch')]:
        with pytest.raises(ValueError):
            s.Ingredient(name='X', grams='1', nutrition=bad)


def test_backfill_versions_atomicity_and_retry(service, monkeypatch):
    from meals import backfill
    s = service
    monkeypatch.setattr(backfill, 'server', s)
    m = s.Meal(name='M', recipe='Mix', status='cooked', ingredients=[dict(name='A', grams='50')])
    rows = s.save_meals([m, m], 'create')['items']
    selection = {row['id']: dict(revision=1, totals=['60', '5', '2', '5.5']) for row in rows}
    plan = backfill.Plan(operation_key='fill', meals=selection, labels={'A': dict(LABEL, estimated=True)})
    assert backfill.run(plan, 'check') == dict(meals=2, ingredients=2, estimated=2)
    last = rows[-1]['id']
    for change in [dict(revision=2), dict(totals=['60', '5', '0', '5.5'])]:
        bad = plan.model_copy(deep=True)
        bad.meals[last] = bad.meals[last].model_copy(update=change)
        with pytest.raises(ValueError):
            backfill.run(bad, 'apply')
        assert [s.get_meal(row['id']) for row in rows] == rows
    assert not backfill.run(plan, 'apply')['already_applied']
    assert backfill.run(plan, 'apply')['already_applied']
    assert backfill.run(plan, 'verify')['ingredients'] == 2
    saved = s.get_meal(last)
    assert saved['revision'] == 2 and saved['recipe'] == 'Mix' and saved['status'] == 'cooked'
    assert saved['nutrition']['calories_kcal'] == '60.0'
    with pytest.raises(ValueError):
        backfill.run(plan, 'check')
