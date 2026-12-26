"""T2 acceptance against the real K1 seed in isolated owner and guest profiles."""
from copy import deepcopy
from decimal import Decimal
import json

import psycopg
from psycopg import sql
import pytest

from eda_culinary import decide, menu_options, recipe_cards, recipe_option
from eda_menu_profile import current_profile
from eda_nutrition_goals import Settings
from eda_products import enable_diet_catalog
from eda_users import as_user
from meals.recipes import Selection
from meals.variants import RULES, _bind, _rules, preview, preview_recipe_variants
from test_culinary import access, database, directory, review, session
from test_menu_contract import CONTRACT, menu_schema

FORMS = [form for definition in RULES.values() for r in definition['roles'] for form in r['forms']]


@pytest.fixture
def profiles(directory):
    d = directory
    with psycopg.connect(d.admin) as c:
        c.execute(sql.SQL("""
            CREATE TABLE eda_food_preferences(user_id uuid PRIMARY KEY, allergies text[], preferences text[],
                                               unwanted text[], share_mcp boolean);
            ALTER TABLE eda_food_preferences ENABLE ROW LEVEL SECURITY;
            CREATE POLICY own ON eda_food_preferences USING (user_id=current_setting('eda.user_id')::uuid);
            GRANT SELECT ON eda_food_preferences TO {};
            INSERT INTO eda_food_preferences SELECT id, '{{}}', '{{}}', '{{}}', true FROM users
        """).format(sql.Identifier(d.oauth_role)))
        enable_diet_catalog(c, d.oauth_role)
    return d


@pytest.fixture
def linked(profiles):
    with session(profiles) as c:
        for form in FORMS:
            decide(c, **review(c, form))
    return profiles


def variants(d, name, guest=False, **kwargs):
    with as_user(d.guest if guest else d.owner, data_dsn=d.login):
        return preview_recipe_variants(name, **kwargs)


def items(result, index=0):
    return [Selection(line_id=l['line_id'], option_id=l['option']['option_id'],
                      quantity=l['quantity'], unit=l['unit']) for l in result['variants'][index]['ingredients']]


def test_native_portion_rules_match_t1():
    examples = json.loads((CONTRACT / 'recipes.json').read_text(encoding='utf-8'))
    assert len(set(FORMS)) == len(FORMS) == 13
    for name, recipe in examples.items():
        for actual, expected in zip(RULES[name]['roles'], recipe['roles'], strict=True):
            for key, value in expected.items():
                if key != 'options':
                    assert actual.get(key) == value


def test_three_complete_compositions(linked, menu_schema):
    schema = menu_schema.evolve(schema={'$ref': '#/$defs/ingredient', '$defs': menu_schema.schema['$defs']})
    cases = {
        'oatmeal': (['173904', '172205', '171688', '170187'], ['50', '190', '80', '5'],
                    ['358.8', '326.1', '362.8', '330.1'], ['13.8', '10.4', '54.7']),
        'omelet': (['171287', '170108', '171025'], ['120', '100', '10'], ['286.0', '278.0'],
                   ['16.1', '21.7', '6.9']),
        'poultry': (['171098', '169756', '172233'], ['150', '60', '5'],
                    ['392.2', '390.0', '393.4', '391.2'], ['39.9', '2.7', '48.5']),
    }
    with session(linked) as c:
        trusted = {str(r['food_id']): r['form_id'] for r in c.execute(
            "SELECT food_id, form_id FROM culinary_links WHERE status='confirmed'")}
    for name, (ids, grams, kcal, macros) in cases.items():
        result = variants(linked, name)
        assert result['status'] == 'ok' and not result['issues']
        assert result == variants(linked, name)
        dishes = result['variants']
        assert [d['nutrition']['calories_kcal'] for d in dishes] == kcal
        assert [dishes[0]['nutrition'][k] for k in ('protein_g', 'fat_g', 'carbs_g')] == macros
        assert [l['grams'] for l in dishes[0]['ingredients']] == grams
        assert [l['option']['nutrition']['source'] for l in dishes[0]['ingredients']] == [
            'USDA SR Legacy · FDC ' + f for f in ids]
        for dish in dishes:
            assert not dish['nutrition']['estimated']
            for line in dish['ingredients']:
                schema.validate(line)
                option = line['option']
                assert trusted[option['food_id']] == option['option_id'].split(':')[0]
                assert option['food_revision'] == 1 and line['unit'] == 'g'
                assert line['grams'] == line['quantity'] and option['grams_per_unit'] == '1'
    with session(linked) as c:
        for table in ('meals', 'stock', 'events', 'recipe_templates'):
            assert not c.execute(sql.SQL('SELECT 1 FROM {}').format(sql.Identifier(table))).fetchall()


def test_candidates_missing_roles_and_profile_priority(profiles):
    d = profiles
    missing = variants(d, 'oatmeal')
    assert missing['status'] == 'missing_data' and missing['variants'] == []
    assert missing['unfilled_roles'] == ['grain', 'liquid', 'fruit']
    assert {i['line_id'] for i in missing['issues']} == {'grain', 'liquid', 'fruit', 'topping'}
    assert all('не подтверждена' in i['message'] for i in missing['issues'])
    with session(d) as c:
        for form in ('fdc-173904', 'fdc-172205', 'fdc-171688'):
            decide(c, **review(c, form))
    one, = variants(d, 'oatmeal')['variants']
    assert [l['line_id'] for l in one['ingredients']] == ['grain', 'liquid', 'fruit']
    with session(d, guest=True) as c:
        decide(c, **review(c, 'fdc-171688', 'personal', 'rejected'))
    result = variants(d, 'oatmeal', guest=True)
    assert not result['variants'] and any(i['line_id'] == 'fruit' and 'отклонена' in i['message']
                                          for i in result['issues'])
    assert variants(d, 'oatmeal')['variants'] == [one]


def test_portion_limits_apply_to_full_variants_and_replacements(linked):
    d = linked
    before = variants(d, 'omelet')
    settings = Settings(portion=dict(calories_kcal=dict(minimum='275', maximum='280')),
                        daily=dict(protein_g=dict(minimum='100')))
    with as_user(d.owner, data_dsn=d.login):
        d.m.set_nutrition_goals(settings, 0, 'cap')
    stale = variants(d, 'omelet', items=items(before), input_version=before['input_version'])
    assert stale['issues'][0]['field'] == 'input_version'
    allowed = variants(d, 'omelet')
    assert allowed['variants'] == before['variants'][1:]
    assert allowed['variants'][0]['nutrition']['calories_kcal'] == '278.0'
    blocked = variants(d, 'omelet', items=items(allowed), input_version=allowed['input_version'],
                       replacement=items(before)[1])
    assert not blocked['variants'] and blocked['status'] == 'infeasible'
    assert blocked['issues'][0]['field'] == 'calories_kcal'
    assert variants(d, 'omelet', guest=True)['variants'] == before['variants']
    # 120 g of egg and 100 g of pepper give 16.062 g of protein, displayed as 16.1.
    assert before['variants'][0]['nutrition']['protein_g'] == '16.1'
    with as_user(d.owner, data_dsn=d.login):
        precise = Settings(portion=dict(protein_g=dict(minimum='16.08')))
        d.m.set_nutrition_goals(precise, 1, 'protein')
    rejected = variants(d, 'omelet')
    assert not rejected['variants'] and '16.062' in rejected['issues'][0]['message']


def test_role_replacement_and_proportions(linked):
    result = variants(linked, 'omelet')
    original = items(result)
    before = deepcopy(original)
    other = items(result, 1)[1]

    def change(replacement, selected=original):
        return variants(linked, 'omelet', items=selected, input_version=result['input_version'],
                        replacement=replacement)

    replaced = change(other)
    assert replaced['variants'] == result['variants'][1:]
    assert original == before
    for wrong, reason in [
        (other.model_copy(update={'line_id': 'protein'}), 'вариант'),
        (other.model_copy(update={'quantity': '160'}), 'пропорция'),
        (other.model_copy(update={'quantity': '105'}), 'шаг'),
        (other.model_copy(update={'unit': 'ml'}), 'единица'),
        (original[2], 'закреплённая'),
    ]:
        with pytest.raises(ValueError, match=reason):
            change(wrong)
    with pytest.raises(ValueError, match='обязательная'):
        change(other, original[:-1])
    with pytest.raises(ValueError, match='Повтор'):
        change(other, original + [original[0]])
    assert variants(linked, 'omelet', items=original)['issues'][0]['field'] == 'input_version'
    assert variants(linked, 'omelet') == result


def test_authenticated_preview_and_replacement(linked, monkeypatch):
    from eda_access import create_mcp
    from test_access import CONFIG, offline_signer
    from test_personal import call, exercise

    d = linked
    d.app = create_mcp(CONFIG, data_dsn=d.login)
    sign = offline_signer(d.app, monkeypatch)
    headers = sign(scope='eda:access eda:data', email='owner@example.invalid', sub='owner')

    async def check(client):
        tool = 'preview_recipe_variants'
        result = await call(client, headers, tool, template_id='oatmeal')
        assert result == variants(d, 'oatmeal')
        params = dict(template_id='oatmeal', input_version=result['input_version'],
                      items=[i.model_dump() for i in items(result)])
        pear = items(result, 2)[2].model_dump()
        replaced = await call(client, headers, tool, **params, replacement=pear)
        assert replaced['variants'] == [result['variants'][2]]
        await call(client, headers, tool, **params, replacement=dict(pear, quantity='110'), fail=True)
        await call(client, headers, tool, **params, replacement=dict(pear, grams_per_unit='5'), fail=True)
        with session(d) as c:
            decide(c, **review(c, 'fdc-169118', decision='rejected'))
        stale = await call(client, headers, tool, **params, replacement=pear)
        assert not stale['variants'] and stale['issues'][0]['field'] == 'input_version'

    exercise(d, check)


def test_rice_must_be_weighed_dry_even_when_boiled_is_confirmed(linked):
    with session(linked) as c:
        decide(c, **review(c, 'fdc-169757'))
        cooked, = menu_options(c, group='side_grain', state='boiled', method='Разогрев')
        row = recipe_cards(c, ['fdc-169756'], None)['fdc-169756']
        rule = RULES['poultry']['roles'][1]
        for bad in (dict(state='boiled'), dict(weighing_basis='after_cooking'), dict(methods=['Разогрев']),
                    dict(groups=['porridge']), dict(linked_form='fdc-169757'), dict(ingredient_id='oats')):
            with pytest.raises(ValueError, match='форма'):
                recipe_option(dict(row, **bad), rule)
    result = variants(linked, 'poultry')
    original = items(result)
    dry = items(result, 2)[1]
    params = dict(input_version=result['input_version'], items=original)
    assert variants(linked, 'poultry', **params, replacement=dry)['variants'] == [result['variants'][2]]
    with pytest.raises(ValueError, match='форма'):
        variants(linked, 'poultry', **params, replacement=dry.model_copy(update={'option_id': cooked['option_id']}))
    with session(linked) as c:
        for form in ('fdc-169756', 'fdc-169703'):
            decide(c, **review(c, form, decision='rejected'))
    empty = variants(linked, 'poultry')
    assert not empty['variants'] and {i['line_id'] for i in empty['issues']} == {'side'}


@pytest.mark.parametrize('name,form,index,unit,factor,grams', [
    ('oatmeal', 'fdc-172205', 1, 'ml', '1.024', '184.32'),
    ('omelet', 'fdc-171287', 0, 'pcs', '54.5', '109'),
])
def test_exact_personal_factor_or_explicit_weighing(linked, name, form, index, unit, factor, grams):
    d = linked
    with session(d) as c:
        food = review(c, form)['food_id']
        key = c.execute("INSERT INTO products(name) VALUES ('Точный продукт') RETURNING product_id").fetchone()['product_id']
        c.execute('UPDATE products SET food_id=%s, revision=2', (food,))
    invalid = variants(d, name, product_id=key)
    assert not invalid['variants'] and invalid['issues'][0]['field'] == 'grams'
    assert items(variants(d, name))[index].unit == 'g'
    with session(d) as c:
        c.execute(sql.SQL('UPDATE products SET {}=%s,revision=3').format(sql.Identifier('grams_per_' + unit)),
                  (Decimal(factor),))
    result = variants(d, name, product_id=key)
    line = result['variants'][0]['ingredients'][index]
    assert line['grams'] == grams and line['unit'] == unit
    assert line['option']['product_id'] == key and line['option']['product_revision'] == 3
    assert line['option']['grams_per_unit'] == factor
    assert not variants(d, name, guest=True, product_id=key)['variants']
    if unit == 'pcs':
        with pytest.raises(ValueError, match='шаг'):
            variants(d, name, product_id=key, items=items(result), input_version=result['input_version'],
                     replacement=items(result)[0].model_copy(update={'quantity': '1.5'}))
    with session(d) as c:
        c.execute(sql.SQL('UPDATE products SET {}=2,revision=4').format(sql.Identifier('grams_per_' + unit)))
    stale = variants(d, name, product_id=key, items=items(result), input_version=result['input_version'])
    assert not stale['variants'] and stale['issues'][0]['field'] == 'input_version'
    with session(d) as c:
        c.execute('UPDATE products SET food_id=%s,revision=5', (review(c, 'fdc-169756')['food_id'],))
    assert not variants(d, name, product_id=key)['variants']


def test_profile_exclusions_and_mcp_consent(linked):
    d = linked
    with psycopg.connect(d.admin) as c:
        c.execute("UPDATE eda_food_preferences SET allergies=ARRAY['Орех грецкий'],unwanted=ARRAY['Груша']")
    result = variants(d, 'oatmeal')
    only, = result['variants']
    assert [i['option']['ingredient_id'] for i in only['ingredients']] == ['oats', 'milk', 'apple']
    with psycopg.connect(d.admin) as c:
        c.execute("UPDATE eda_food_preferences SET share_mcp=false")
    assert variants(d, 'oatmeal')['issues'][0]['field'] == 'preferences'
    with session(d) as c:
        assert preview(c, 'oatmeal', for_mcp=False) == result


def test_saved_portion_survives_review_and_revision_changes(linked):
    d = linked
    before = variants(d, 'poultry')
    with session(d) as c:
        rules = _rules('poultry', None)
        cards = recipe_cards(c, FORMS, None)
        profile = current_profile(c, [str(row['food_id']) for row in cards.values()], True)
        template, _, _, _ = _bind(rules, cards, profile)
    with as_user(d.owner, data_dsn=d.login):
        rid = d.m.save_recipe(template, 'template')['id']
        meal = d.m.save_recipe_portion(rid, 1, 'one')['items'][0]
        assert meal['nutrition'] == before['variants'][0]['nutrition']
    with session(d) as c:
        c.execute('UPDATE catalog_foods SET revision=revision+1 WHERE food_id=%s',
                  (review(c, 'fdc-169756')['food_id'],))
    result = variants(d, 'poultry')
    assert result['variants'] == before['variants'][2:]
    assert result['input_version'] != before['input_version']
    with session(d) as c:
        decide(c, **review(c, 'fdc-169756'))
    assert variants(d, 'poultry', items=items(before), input_version=before['input_version'])['status'] == 'missing_data'
    with as_user(d.owner, data_dsn=d.login):
        assert d.m.get_meal(meal['id']) == meal
