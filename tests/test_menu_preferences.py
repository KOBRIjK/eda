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
