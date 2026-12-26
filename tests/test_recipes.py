"""T1 acceptance cases. Only the synthetic v1 options and disposable schemas."""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import psycopg
import pytest
from pydantic import ValidationError

from eda_invites import enable_data
from eda_users import as_user
from meals.recipes import Recipe
from test_access import access
from test_mcp_roles import provision_logins, runtime
from test_menu_contract import CONTRACT, menu_schema
from test_users import database, db

EXAMPLES = json.loads((CONTRACT / 'recipes.json').read_text(encoding='utf-8'))


def choices(template):
    return [r.base() for r in template.roles]


@pytest.mark.parametrize('name', EXAMPLES)
def test_round_trip_and_invalid_compositions(database, menu_schema, name):
    s = database.m
    template = Recipe.model_validate(EXAMPLES[name])
    saved = s.save_recipe(template, 'create')
    rid = saved['id']
    assert saved['revision'] == 1
    s.initialize()
    assert s.get_recipe(rid) == dict(id=rid, revision=1, template=EXAMPLES[name])
    for term in (template.name.upper(), template.method, template.protein_source, template.side,
                 template.taste, template.dish_type, template.cuisine):
        assert s.list_recipes(term)['items'][0]['id'] == rid
    assert s.list_recipes(offset=1) == dict(total=1, items=[])
    assert s.list_recipes('%')['total'] == 0
    valid = choices(template)
    preview = s.preview_recipe(rid, 1)
    assert s.preview_recipe(rid, 1, list(reversed(valid))) == preview
    schema = menu_schema.evolve(schema={'$ref': '#/$defs/ingredient', '$defs': menu_schema.schema['$defs']})
    for line in preview['recipe_origin']['ingredients']:
        schema.validate(line)
    assert preview['nutrition']['estimated']
    assert s.meals_status()['count'] == 0

    # A missing mandatory role, a different form, an over-sized serving and duplicates.
    first, *rest = valid
    wrong_form = deepcopy(valid)
    index, form = {'oatmeal': (0, 'cooked-flakes'), 'omelet': (0, 'boiled-egg'),
                   'poultry': (1, 'boiled')}[name]
    wrong_form[index].option_id = form
    invalid = [
        rest, wrong_form,
        [first.model_copy(update={'quantity': '999'}), *rest], [first, *valid],
        [first.model_copy(update={'unit': 'ml'}), *rest],
    ]
    for items in invalid:
        with pytest.raises(ValueError):
            s.preview_recipe(rid, 1, items)
        with pytest.raises(ValueError):
            s.save_recipe_portion(rid, 1, 'portion', items)
    assert s.meals_status()['count'] == 0
    meal = s.save_recipe_portion(rid, 1, 'portion', valid)['items'][0]
    assert meal['recipe_origin'] == preview['recipe_origin']
    assert meal['nutrition'] == preview['nutrition']
    assert meal['grams'] is None and meal['status'] == 'planned'
    assert all(i['nutrition']['source'] for i in meal['ingredients'])
    assert database.p.stock_history()['events'] == []


@pytest.mark.parametrize('name,index,quantity,error', [
    ('oatmeal', 1, '140', 'пропорция'),  # ml per g of flakes
    ('oatmeal', 0, '52', 'шаг'),
    ('omelet', 0, '1.5', 'шаг'),
    ('omelet', 0, '3', 'пропорция'),  # 100 g < 3 * 40 g per egg
    ('omelet', 2, '9', 'закреплены'),
    ('poultry', 1, '62', 'шаг'),
    ('poultry', 1, '80', 'пропорция'),  # dry rice vs raw poultry
])
def test_native_units(name, index, quantity, error):
    template = Recipe.model_validate(EXAMPLES[name])
    items = choices(template)
    items[index].quantity = quantity
    with pytest.raises(ValueError, match=error):
        template.compose(items)


def test_alternate_fruit_optional_topping_and_explicit_mass():
    template = Recipe.model_validate(EXAMPLES['oatmeal'])
    items = choices(template)
    items[2].option_id = 'pear'
    items[3].quantity = '0'
    lines = template.compose(items)
    assert lines == template.compose(items[:-1])
    assert [i['grams'] for i in lines] == ['50', '185.4', '80']
    assert lines[-1]['option']['ingredient_id'] == 'pear'
    assert lines[-1]['option']['weighing_basis'] == 'as_served'


def test_pinned_variant_cannot_be_substituted():
    sample = deepcopy(EXAMPLES['omelet'])
    options = sample['roles'][2]['options']
    options.append(dict(options[0], option_id='alternative'))
    template = Recipe.model_validate(sample)
    items = choices(template)
    items[2].option_id = 'alternative'
    with pytest.raises(ValueError, match='закреплены'):
        template.compose(items)


def test_invalid_templates():
    sample = EXAMPLES['omelet']
    for change in (dict(step='0'), dict(step='0.5'), dict(max='2.5'),
                   dict(quantity='0'), dict(ratio={'to': 'absent', 'min': '1', 'max': '2'}),
                   dict(line_id='fat')):
        bad = deepcopy(sample)
        bad['roles'][0].update(change)
        with pytest.raises(ValidationError):
            Recipe.model_validate(bad)
    for change in (dict(grams_per_unit=None), dict(grams_per_unit='0'), dict(option_id='oil'),
                   dict(nutrition={}), dict(product_id='other'), dict(food_revision=0)):
        bad = deepcopy(sample)
        bad['roles'][0]['options'][0].update(change)
        with pytest.raises(ValidationError):
            Recipe.model_validate(bad)


def test_two_portions_and_edit_preserve_snapshots(database):
    s = database.m
    template = Recipe.model_validate(EXAMPLES['omelet'])
    rid = s.save_recipe(template, 'new')['id']
    first = s.save_recipe_portion(rid, 1, 'first', grams='185', date='2026-12-28', meal='Завтрак')
    items = choices(template)
    items[0].quantity = '3'
    items[1].quantity = '150'
    second = s.save_recipe_portion(rid, 1, 'second', items, grams='280')
    a, b = first['items'][0], second['items'][0]
    assert a['id'] != b['id']
    assert [i['grams'] for i in a['ingredients']] == ['100', '100', '10']
    assert [i['grams'] for i in b['ingredients']] == ['150', '150', '10']
    assert (a['grams'], b['grams']) == ('185', '280')
    assert (a['nutrition']['calories_kcal'], b['nutrition']['calories_kcal']) == ('260.0', '345.0')
    assert a['recipe_origin']['ingredients'][0]['quantity'] == '2'
    assert b['recipe_origin']['ingredients'][0]['quantity'] == '3'
    assert a['recipe_origin']['revision'] == b['recipe_origin']['revision'] == 1
    assert b['recipe_origin']['ingredients'][2]['pinned']

    edited = template.model_copy(deep=True)
    edited.roles[0].options[0].nutrition.calories_kcal = '150'
    edited.roles[1].quantity = '120'
    edited.roles[1].options.reverse()
    edited.instructions = 'Новая инструкция'
    assert s.save_recipe(edited, 'edit', rid, 1)['revision'] == 2
    assert s.save_recipe(edited, 'edit', rid, 1)['already_applied']
    assert s.preview_recipe(rid, 2)['nutrition']['calories_kcal'] == '261.6'
    assert s.get_meal(a['id']) == a and s.get_meal(b['id']) == b
    assert s.save_recipe_portion(rid, 1, 'second', items, grams='280') == dict(second, already_applied=True)
    with pytest.raises(ValueError, match='устарела'):
        s.save_recipe_portion(rid, 1, 'stale')
    with pytest.raises(ValueError, match='operation_key'):
        s.save_recipe_portion(rid, 1, 'second', items, grams='281')
    with pytest.raises(ValueError, match='operation_key'):
        s.save_recipe(template, 'second')
    assert s.meals_status()['count'] == 2
    assert s.list_meals(date_filter='2026-12-28')['items'] == [a]


def test_concurrent_retries_and_writers(database):
    s = database.m
    template = Recipe.model_validate(EXAMPLES['poultry'])
    rid = s.save_recipe(template, 'create')['id']

    def edit(key):
        try:
            return s.save_recipe(template, key, rid, 1)['revision']
        except ValueError as exc:
            assert 'устарела' in str(exc)
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(edit, ['a', 'b'])) == [0, 2]
        saved = list(pool.map(lambda _: s.save_recipe_portion(rid, 2, 'same'), range(2)))
    assert saved[0]['items'] == saved[1]['items']
    assert s.meals_status()['count'] == 1


def test_isolation_and_old_schema_fail_closed(db):
    s = db.m
    template = Recipe.model_validate(EXAMPLES['poultry'])
    with as_user(db.a):
        rid = s.save_recipe(template, 'same')['id']
    with as_user(db.b):
        assert s.list_recipes()['total'] == 0
        with pytest.raises(ValueError, match='не найден'):
            s.get_recipe(rid)
        assert s.save_recipe(template, 'same')['id'] != rid
    with psycopg.connect(db.admin) as c:
        c.execute('ALTER TABLE recipe_templates DISABLE ROW LEVEL SECURITY')
    with as_user(db.b), pytest.raises(PermissionError):
        s.list_recipes()
    with psycopg.connect(db.admin) as c, pytest.raises(PermissionError):
        s.recipes.prepare_schema(c)


def test_upgrade_with_existing_profiles_and_local_login(access, monkeypatch):
    d = access
    with psycopg.connect(d.admin) as c:
        c.execute('DROP TABLE recipe_templates')
        c.execute('ALTER TABLE meals DROP COLUMN recipe_origin')
    assert d.m.list_meals()['total'] == 0
    with pytest.raises(ValueError, match='обновить схему'):
        d.m.list_recipes()
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_data(c, d.oauth_role)
    dsns = provision_logins(d)
    d.m.DATABASE_URL = dsns['meals']
    runtime(monkeypatch, 'meals', dsns['meals'])
    recipe = Recipe.model_validate(EXAMPLES['omelet'])
    rid = d.m.save_recipe(recipe, 'create')['id']
    assert d.m.save_recipe(recipe, 'update', rid, 1)['revision'] == 2
    assert d.m.save_recipe_portion(rid, 2, 'portion')['items'][0]['recipe_origin']['revision'] == 2
