"""A1 preview policy. All identities, compositions and label data are synthetic."""
from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

import pytest

from eda_menu_preferences import Composition, Food, Goals, Profile, check_menu, rank_candidates
from test_menu_contract import menu_examples, menu_schema


@pytest.fixture
def preview(menu_examples):
    data = deepcopy(menu_examples)
    foods, facts = {}, {}
    for option in data['catalog']['options']:
        food_id, revision = option['food_id'], option['food_revision']
        food = foods.setdefault(food_id, Food(option['name'], revision))
        if option['product_id'] is not None:
            food.products[option['product_id']] = option['product_revision']
        facts[food_id, revision] = Composition()
    profile = Profile(dict(allergies=[], preferences=[], unwanted=[]), [], foods)
    return data['catalog'], data['cases'], profile, facts


def choice(group, key, name, kind='food'):
    return dict(list_name=group, kind=kind, id=key, name=name)


def install_preview(c, catalog):
    """Load A1 into an isolated test schema with identical product IDs in two profiles."""
    root, child, other = (uuid4() for _ in range(3))
    c.execute("""INSERT INTO food_categories(category_id, parent_id, name) VALUES
                 (%s, NULL, 'Тест замены'), (%s, %s, 'Гарнир'), (%s, NULL, 'Остальные')""",
              (root, child, root, other))
    for item in catalog['options']:
        category = child if item['option_id'] == 'boiled' else other
        c.execute("""INSERT INTO catalog_foods(food_id, category_id, name, revision, calories_kcal,
                                              protein_g, fat_g, carbs_g, source)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (food_id) DO NOTHING""",
                  (item['food_id'], category, item['name'], item['food_revision'],
                   *(item['nutrition'][k] for k in ('calories_kcal', 'protein_g', 'fat_g', 'carbs_g', 'source'))))
        if item['product_id']:
            c.execute("""INSERT INTO products(user_id, product_id, name, food_id, revision)
                         SELECT id, %s, %s, %s, %s FROM users""",
                      (item['product_id'], item['name'], item['food_id'], item['product_revision']))
    return root, child, other


def test_select_replace_and_recheck_actual_dish(preview, menu_schema):
    catalog, cases, profile, facts = preview
    dry, boiled = catalog['options'][:2]
    profile.choices.append(choice('unwanted', boiled['food_id'], 'Варёный рис'))
    for stage in ('request', 'dish'):
        for name in ('select', 'replace'):
            pair = cases[name]
            dish = pair['response']['dish'] if stage == 'dish' else None
            result = check_menu(profile, catalog, pair['request'], facts, dish=dish)
            if name == 'select':
                assert result['status'] == 'ok' and not result['issues']
            else:
                assert result['status'] == 'infeasible' and not result['favorites']
                assert result['issues'][0]['line_id'] == 'side'
                assert result['issues'][0]['field'] == 'unwanted'
                response = {k: pair['request'][k] for k in ('input_version', 'schema_version', 'request_id')}
                menu_schema.evolve(schema={'$ref': '#/$defs/response'}).validate(
                    dict(response, status=result['status'], issues=result['issues']))
    # A previous success cannot be used to pass an unannounced substitution.
    pair = cases['select']
    changed = deepcopy(pair['response']['dish'])
    changed['ingredients'][0]['option'] = boiled
    assert check_menu(profile, catalog, pair['request'], facts, dish=changed)['unchecked'] == ['side']
    profile.lists['allergies'] = ['яйцо']
    assert check_menu(profile, catalog, cases['replace']['request'], facts)['issues'][0]['field'] == 'allergies'
    assert pair['response']['dish']['ingredients'][0]['option'] == dry


def test_nested_sauce_banned_even_when_favorite_or_goal_is_impossible(preview):
    catalog, cases, profile, facts = preview
    sauce = catalog['options'][0]
    sauce['name'] = 'Соус'
    root = sauce['food_id'], sauce['food_revision']
    paste, nut = (str(uuid4()), 1), (str(uuid4()), 2)
    profile.foods[root[0]] = Food('Соус', root[1], products={'my-rice': 3})
    profile.foods[paste[0]] = Food('Паста', 1)
    profile.foods[nut[0]] = Food('Арахис сырой', 2, ('nuts', 'peanuts'))
    facts[root] = Composition(parts=(paste,))
    facts[paste] = Composition(parts=(nut,))
    facts[nut] = Composition(aliases=('Земляной орех',))
    profile.lists['allergies'] = ['ЗЕМЛЯНОЙ   орех']
    profile.choices.append(choice('preferences', nut[0], 'Арахис'))
    request = cases['infeasible']['request']
    result = check_menu(profile, catalog, request, facts)
    assert result['status'] == 'infeasible' and result['favorites'] == []
    assert 'Арахис сырой' in result['reason'] and 'ЗЕМЛЯНОЙ' in result['reason']
    assert result['issues'][0]['line_id'] == 'side'
    assert result['goals']['maximum'] == {'calories_kcal': '80'}
    profile.lists['allergies'].clear()
    profile.choices.append(choice('allergies', 'nuts', 'Орехи', 'category'))
    result = check_menu(profile, catalog, request, facts)
    assert 'Орехи' in result['reason'] and not result['favorites']
    assert rank_candidates({'sauce': result}) == dict(status='infeasible', candidates=[], issues=result['issues'])
    # An incomplete label cannot hide a known exclusion.
    facts[paste] = Composition(parts=(nut,), complete=False)
    partial = check_menu(profile, catalog, request, facts)
    assert partial['status'] == 'infeasible' and partial['unchecked'] == ['side']


@pytest.mark.parametrize('defect', ['missing', 'partial', 'cycle', 'unknown_part', 'stale_food', 'stale_product'])
def test_unchecked_ingredients_require_clarification(preview, defect):
    catalog, cases, profile, facts = preview
    option = catalog['options'][0]
    key = option['food_id'], option['food_revision']
    if defect == 'missing':
        del facts[key]
    elif defect == 'partial':
        facts[key] = Composition(complete=False)
    elif defect == 'cycle':
        facts[key] = Composition(parts=(key,))
    elif defect == 'unknown_part':
        facts[key] = Composition(parts=((str(uuid4()), 1),))
    elif defect == 'stale_food':
        option['food_revision'] += 1
    else:
        option['product_revision'] += 1
    result = check_menu(profile, catalog, cases['select']['request'], facts)
    assert result['status'] == 'missing_data' and result['unchecked'] == ['side']
    assert result['reason'] and result['issues'][0]['suggestion']
    assert rank_candidates({'unknown': result})['status'] == 'missing_data'


def test_unknown_mass_and_pinned_zero(preview):
    catalog, cases, profile, facts = preview
    profile.lists['unwanted'] = ['масло']
    request = cases['missing_data']['request']
    result = check_menu(profile, catalog, request, facts)
    assert result['status'] == 'missing_data' and result['unchecked'] == ['protein']
    assert result['issues'][0]['field'] == 'grams'
    request['ingredients'][-1]['pinned'] = False
    result = check_menu(profile, catalog, request, facts)
    assert result['status'] == 'infeasible' and result['unchecked'] == ['protein']


def test_ranking_only_counts_distinct_permitted_matches(preview):
    catalog, cases, profile, facts = preview
    profile.lists.update(preferences=['Рис сухой', 'Гриль', 'Итальянская'], unwanted=['лук', 'рисовый'])
    request = cases['select']['request']
    first = check_menu(profile, catalog, request, facts, tags=('Гриль', 'гриль', 'Итальянская'))
    assert first['favorites'] == ['Гриль', 'Итальянская', 'Рис сухой']
    second = check_menu(profile, catalog, cases['replace']['request'], facts)
    profile.lists['allergies'] = ['рис']
    banned = check_menu(profile, catalog, request, facts)
    assert banned['status'] == 'infeasible' and not banned['favorites']
    result = rank_candidates(dict(blocked=banned, second=second, first=first, tied=second))
    assert result['candidates'] == ['first', 'second', 'tied']
    unknown = check_menu(None, catalog, request, facts)
    assert unknown['unchecked'] == ['side', 'protein', 'fat'] and unknown['goals'] is None
    assert rank_candidates(dict(banned=banned, unknown=unknown))['status'] == 'missing_data'
    assert rank_candidates({})['issues'][0]['suggestion']


def test_one_off_targets_never_mutate_or_relax_profile_limits(preview):
    catalog, cases, profile, facts = preview
    saved = Goals(targets={'calories_kcal': '350', 'protein_g': '12'}, minimum={'fat_g': '12'},
                  maximum={'calories_kcal': '380', 'protein_g': '11'})
    profile = replace(profile, goals=saved)
    original = deepcopy(profile)
    request = cases['select']['request']
    dish = cases['select']['response']['dish']
    once = check_menu(profile, catalog, request, facts, dish=dish)
    assert once['status'] == 'ok' and once['goals']['targets'] == request['targets']
    assert once['goals']['maximum']['calories_kcal'] == '380'
    once['goals']['targets']['protein_g'] = '0'
    assert request['targets']['protein_g'] == '11'
    inherited = dict(request, max_calories_kcal=None)
    del inherited['targets']
    result = check_menu(profile, catalog, inherited, facts)
    assert result['goals']['targets'] == saved.targets and result['goals']['maximum'] == saved.maximum
    conflict = check_menu(profile, catalog, cases['infeasible']['request'], facts, dish=dish)
    assert conflict['status'] == 'infeasible' and '80' in conflict['reason'] and '371.5' in conflict['reason']
    assert profile == original


@pytest.mark.parametrize('value', ['-1', 'NaN', '1e5', '12.1234567', 4])
def test_bad_goals(value):
    with pytest.raises(ValueError):
        Goals(minimum={'fat_g': value})


def test_missing_or_conflicting_limits_and_snapshot(preview):
    catalog, cases, profile, facts = preview
    pair = cases['select']
    request, dish = pair['request'], pair['response']['dish']
    profile = replace(profile, goals=Goals(minimum={'calories_kcal': '401'}))
    assert check_menu(profile, catalog, request, facts)['status'] == 'infeasible'
    profile = replace(profile, goals=Goals(minimum={'protein_g': '12'}))
    result = check_menu(profile, catalog, request, facts, dish=dish)
    assert result['status'] == 'infeasible' and 'не менее 12' in result['reason']
    del dish['nutrition']['protein_g']
    result = check_menu(profile, catalog, request, facts, dish=dish)
    assert result['status'] == 'missing_data' and result['issues'][0]['field'] == 'protein_g'
    result = check_menu(profile, catalog, dict(request, input_version='old'), facts)
    assert result['unchecked'] == ['side', 'protein', 'fat']


def test_alias_matches_full_words_only(preview):
    catalog, cases, profile, facts = preview
    key = catalog['options'][0]['food_id']
    profile.lists['unwanted'] = ['лук']
    profile.foods[key] = replace(profile.foods[key], aliases=('Луковый',))
    assert check_menu(profile, catalog, cases['select']['request'], facts)['status'] == 'ok'
    profile.foods[key] = replace(profile.foods[key], aliases=('Красный ЛУК',))
    assert check_menu(profile, catalog, cases['select']['request'], facts)['status'] == 'infeasible'


def test_exact_limits_and_standard_nutrition_for_fractional_portion(preview):
    from meals import nutrition
    from meals.optimizer import optimize_meal

    catalog, cases, profile, facts = preview
    request = cases['select']['request']
    row = request['ingredients'][0]
    row.update(unit='ml', quantity='1.375', grams='1.1', min='1.375', max='1.375', step='0.125', pinned=True)
    request.update(ingredients=[row], max_calories_kcal='0.56')
    option = catalog['options'][0]
    option.update(unit='ml', grams_per_unit='0.8')
    option['nutrition'].update(calories_kcal='50.000001', protein_g='4.545454', estimated=True)
    standard = nutrition.portion([dict(grams='1.1', nutrition=option['nutrition'])])
    result = optimize_meal(request, catalog)
    dish = result.response['dish']
    assert dish['nutrition'] == {key: standard[key] for key in nutrition.NUTRIENTS}
    assert result.estimated == standard['estimated'] is True
    assert dish['nutrition']['calories_kcal'] == '0.6' and dish['nutrition']['protein_g'] == '0.0'
    allowed = replace(profile, goals=Goals(minimum={'protein_g': '0.049999'}))
    assert check_menu(allowed, catalog, request, facts, dish=dish)['status'] == 'ok'
    strict = replace(profile, goals=Goals(minimum={'calories_kcal': '0.550001'}, maximum={'protein_g': '0.049999'}))
    blocked = check_menu(strict, catalog, request, facts, dish=dish)
    assert blocked['status'] == 'infeasible'
    assert [i['field'] for i in blocked['issues']] == ['calories_kcal', 'protein_g']
    assert '0.550000011' in blocked['reason'] and '0.550001' in blocked['reason']
    assert '0.049999994' in blocked['issues'][1]['message']


@pytest.mark.parametrize('defect,field', [
    ('grams', 'grams'), ('pinned', 'pinned'), ('unit', 'unit'), ('quantity', 'step'),
    ('state', 'option_id'), ('source', 'option_id'), ('label', 'option_id'),
    ('total', 'nutrition.fat_g'), ('deviation', 'deviation.protein_g'),
])
def test_recheck_rejects_tampered_replacement(preview, defect, field):
    catalog, cases, profile, facts = preview
    pair = cases['replace']
    dish = deepcopy(pair['response']['dish'])
    side, _, oil = dish['ingredients']
    if defect == 'state':
        side['option']['state'] = 'dry'
    elif defect == 'source':
        side['option']['nutrition']['source'] = 'Другая этикетка'
    elif defect == 'label':
        side['option']['nutrition']['protein_g'] = '50'
    elif defect == 'total':
        dish['nutrition']['fat_g'] = '0.0'
    elif defect == 'deviation':
        dish['deviation']['protein_g'] = '0'
    elif defect == 'quantity':
        side.update(quantity='164', grams='164')
    else:
        oil[defect] = {'grams': '9', 'pinned': False, 'unit': 'ml'}[defect]
    result = check_menu(profile, catalog, pair['request'], facts, dish=dish)
    assert result['status'] != 'ok' and result['issues'][0]['field'] == field
    assert not result['favorites']


@pytest.mark.parametrize('adapter', ['mcp', 'account'])
def test_replacement_checked_again_after_new_exclusion(preview, monkeypatch, adapter):
    import eda_menu_profile

    catalog, cases, profile, facts = preview
    request = cases['replace']['request']
    before = deepcopy(cases)
    checks = []

    def current(snapshot, incoming, compositions, *, read_goals, **options):
        dish = options.get('dish')
        if dish is not None:
            profile.lists['allergies'].append('рис отварной')
        checks.append(dish)
        return check_menu(profile, snapshot, incoming, compositions, **options)

    monkeypatch.setattr(eda_menu_profile, f'check_{adapter}_menu', current)
    optimize = getattr(eda_menu_profile, f'optimize_{adapter}_menu')
    result = optimize(catalog, request, facts, previous_request=cases['select']['request'])
    assert result.search_status == 'infeasible' and 'dish' not in result.response
    assert result.response['issues'][0]['field'] == 'allergies'
    assert result.response['issues'][0]['line_id'] == 'side'
    assert len(checks) == 2 and checks[0] is None
    original = cases['select']['response']['dish']['ingredients']
    assert [i for i in checks[1]['ingredients'] if i['pinned']] == [i for i in original if i['pinned']]
    checks.clear()
    assert optimize(catalog, request, facts).search_status == 'infeasible'
    assert checks == [None] and cases == before


def test_reported_numbers_compare_by_value_and_require_all_fields(preview):
    catalog, cases, profile, facts = preview
    request = cases['select']['request']
    dish = cases['select']['response']['dish']
    dish['nutrition']['calories_kcal'] = '371.500000'
    dish['deviation']['protein_g'] = '-0.40'
    request['max_calories_kcal'] = '371.5'
    assert check_menu(profile, catalog, request, facts, dish=dish)['status'] == 'ok'
    del dish['nutrition']['calories_kcal']
    del dish['deviation']['protein_g']
    del request['targets']['fat_g']
    result = check_menu(profile, catalog, request, facts, dish=dish)
    assert result['status'] == 'missing_data'
    assert {i['field'] for i in result['issues']} == {'calories_kcal', 'deviation.protein_g', 'targets.fat_g'}


def test_final_profile_check_repeats_template_constraints(preview):
    from meals.optimizer import Ratio

    catalog, cases, profile, facts = preview
    request = cases['select']['request']
    dish = cases['select']['response']['dish']
    result = check_menu(profile, catalog, request, facts, dish=dish,
                        ratios=[Ratio('side', 'protein', '1', '1.1')], scale_recipe=True)
    assert result['status'] == 'infeasible'
    assert {i['field'] for i in result['issues']} == {'ratio', 'scale_recipe'}
