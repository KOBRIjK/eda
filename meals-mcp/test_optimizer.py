"""Synthetic A1 snapshots. No server, database, network or user profile required."""
from copy import deepcopy
from decimal import Decimal
from importlib import import_module
from itertools import product
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = 'meals-mcp' if (ROOT / 'meals-mcp').is_dir() else 'meals'
CONTRACT = (ROOT if PACKAGE == 'meals-mcp' else Path('/')) / 'contracts/menu/v1'
optimizer = import_module(PACKAGE + '.optimizer')
cp_sat = import_module(PACKAGE + '.cp_sat')
optimize_meal = optimizer.optimize_meal
Ratio = optimizer.Ratio


@pytest.fixture
def data():
    return json.loads((CONTRACT / 'examples.json').read_text(encoding='utf-8'))


@pytest.fixture
def meal(data):
    return data['cases']['select']['request'], data['catalog']


def validate(response):
    schema = json.loads((CONTRACT / 'schema.json').read_text(encoding='utf-8'))
    Draft202012Validator(schema).evolve(schema={'$ref': '#/$defs/response'}).validate(response)


@pytest.mark.parametrize('case,objective', [('select', ('8.9', '5')), ('replace', ('4', '5'))])
def test_a1_matches_preview_without_writes(data, case, objective, monkeypatch):
    # A connection attempt would fail even when the suite runs in a configured stack.
    monkeypatch.delenv('EDA_DATABASE_URL', raising=False)
    before = deepcopy(data)
    pair = data['cases'][case]
    result = optimize_meal(pair['request'], data['catalog'], name=pair['response']['dish']['name'])
    assert result.search_status == 'optimal'
    assert result.response == pair['response']
    validate(result.response)
    assert result.objective == objective and not result.estimated
    assert data == before
    result.response['dish']['ingredients'][0]['option']['lots'].clear()
    assert data == before


@pytest.mark.parametrize('case,field,line_id', [('missing_data', 'grams', 'protein'),
                                                ('infeasible', 'max_calories_kcal', 'fat')])
def test_a1_issues(data, case, field, line_id):
    result = optimize_meal(data['cases'][case]['request'], data['catalog'])
    assert result.search_status == result.response['status'] == case
    assert result.objective is None
    validate(result.response)
    assert [(issue['field'], issue['line_id']) for issue in result.response['issues']] == [(field, line_id)]


def quantities(result):
    return {row['line_id']: Decimal(row['quantity']) for row in result.response['dish']['ingredients']}


@pytest.mark.parametrize('kcal,protein,cap', [('375', '11', '400'), ('509', '20', '550'),
                                             ('552', '26', '470'), ('321', '9', '320')])
def test_optimum_against_exhaustive_search(meal, kcal, protein, cap):
    request, catalog = meal
    request['targets'].update(calories_kcal=kcal, protein_g=protein)
    request['max_calories_kcal'] = cap
    side, egg, _ = request['ingredients']
    side.update(min='42', max='84')
    egg.update(pinned=False, min='0.5', max='3', step='0.5')
    result = optimize_meal(request, catalog, ratios=[Ratio('side', 'protein', '0.55', '1.4')],
                           bounds={'fat_g': ('14', '30')})
    # Enumerate independently in grams, with exact labels and HALF_UP only on the sum.
    weights = {'calories_kcal': 1, 'protein_g': 4, 'fat_g': 9, 'carbs_g': 4}
    options = {o['option_id']: o['nutrition'] for o in catalog['options']}
    labels = [options[row['option_id']] for row in request['ingredients']]
    candidates = {}
    for rice, eggs in product(range(42, 85, 5), (1, 2, 3)):
        masses = (rice, 50 * eggs, 10)
        if not 55 * masses[1] <= 100 * rice <= 140 * masses[1]:
            continue
        totals = {k: sum(Decimal(label[k]) * g / 100 for g, label in zip(masses, labels)) for k in weights}
        if totals['calories_kcal'] > Decimal(cap) or not 14 <= totals['fat_g'] <= 30:
            continue
        cost = sum(w * abs(totals[k].quantize(Decimal('0.1'), rounding='ROUND_HALF_UP')
                           - Decimal(request['targets'][k])) for k, w in weights.items())
        candidates[rice, eggs] = (cost, abs(rice - 55) + abs(eggs - 1) * 50)
    if not candidates:
        assert result.search_status == 'infeasible'
        return
    chosen = quantities(result)
    assert result.search_status == 'optimal' and chosen['fat'] == 10
    assert tuple(map(Decimal, result.objective)) == min(candidates.values())
    assert candidates[chosen['side'], chosen['protein']] == min(candidates.values())


def test_whole_recipe_including_zero_and_pinned_lines(meal):
    request, catalog = meal
    request['max_calories_kcal'] = None
    request['targets'].update(calories_kcal='673', protein_g='19.8', fat_g='30.3', carbs_g='79.2')
    rice, egg, oil = request['ingredients']
    rice.update(quantity='50', grams='50', max='120')
    egg.update(pinned=False, max='3')
    oil.update(pinned=False, max='30')
    request['ingredients'].append(dict(oil, line_id='optional', quantity='0', grams='0'))
    result = optimize_meal(request, catalog, scale_recipe=True)
    assert quantities(result) == {'side': 100, 'protein': 2, 'fat': 20}
    assert result.objective == ('0', '110')
    oil['pinned'] = True
    assert quantities(optimize_meal(request, catalog, scale_recipe=True)) == {'side': 50, 'protein': 1, 'fat': 10}


def test_soft_bands_keep_original_without_relaxing_hard_limits(meal):
    request, catalog = meal
    bands = {'calories_kcal': '25', 'protein_g': '1', 'fat_g': '1', 'carbs_g': '5'}
    result = optimize_meal(request, catalog, tolerances=bands)
    assert quantities(result)['side'] == 55 and result.objective == ('0', '0')
    request['max_calories_kcal'] = '350'
    result = optimize_meal(request, catalog, bounds={'calories_kcal': (None, '500')}, tolerances=bands)
    assert quantities(result)['side'] == 50
    assert optimize_meal(request, catalog, bounds={'protein_g': ('15', None)}).search_status == 'infeasible'


def test_exact_ratio_uses_mass_not_piece_count(meal):
    request, catalog = meal
    ratio = Ratio('side', 'protein', '1.1', '1.1')
    assert quantities(optimize_meal(request, catalog, ratios=[ratio]))['side'] == 55
    off_grid = Ratio('side', 'protein', '1.100001', '1.199999')
    assert optimize_meal(request, catalog, ratios=[off_grid]).search_status == 'infeasible'


def test_fractional_coefficients_and_true_limit_before_rounding(meal):
    request, catalog = meal
    row = request['ingredients'][0]
    row.update(unit='ml', quantity='1.25', grams='1', min='1.25', max='1.49', step='0.125')
    request['ingredients'] = [row]
    option = catalog['options'][0]
    option.update(unit='ml', grams_per_unit='0.8')
    option['nutrition'].update(calories_kcal='50.000001', protein_g='4.545454', fat_g='0', carbs_g='0',
                               estimated=True)
    request['targets'].update(calories_kcal='0.6', protein_g='0', fat_g='0', carbs_g='0')
    result = optimize_meal(request, catalog)
    assert result.estimated and result.objective == ('0', '0.1')
    dish = result.response['dish']
    assert dish['ingredients'][0]['quantity'] == '1.375' and dish['ingredients'][0]['grams'] == '1.1'
    assert dish['nutrition']['calories_kcal'] == '0.6'  # 0.550000011
    assert dish['nutrition']['protein_g'] == '0.0'  # 0.049999994
    validate(result.response)
    request['max_calories_kcal'] = '0.55'
    assert quantities(optimize_meal(request, catalog)) == {'side': Decimal('1.25')}
    request['max_calories_kcal'] = '0.5'
    assert optimize_meal(request, catalog).search_status == 'infeasible'  # 0.50000001


def test_sum_before_half_up_and_explicit_zero(meal):
    request, catalog = meal
    rice, _, oil = request['ingredients']
    rice.update(quantity='0.025', grams='0.025', min='0', max='1', step='0.001', pinned=True)
    oil.update(quantity='0', grams='0')
    request['ingredients'] = [rice, dict(rice, line_id='second'), oil]
    catalog['options'][0]['nutrition'].update(calories_kcal='100', protein_g='0', fat_g='0', carbs_g='0')
    request['targets'].update(calories_kcal='0.1', protein_g='0', fat_g='0', carbs_g='0')
    result = optimize_meal(request, catalog)
    assert result.objective == ('0', '0')
    assert set(quantities(result)) == {'side', 'second'}
    assert result.response['dish']['nutrition']['calories_kcal'] == '0.1'
    request['ingredients'] = [oil]
    assert optimize_meal(request, catalog).search_status == 'infeasible'


def test_missing_values_are_reported_together(meal):
    request, catalog = meal
    catalog['options'][0]['nutrition'].update(source=' ', protein_g=None)
    request['ingredients'][1]['option_id'] = 'unknown'
    request['ingredients'][2]['quantity'] = None
    result = optimize_meal(request, catalog)
    assert result.search_status == 'missing_data'
    assert {(i['line_id'], i['field']) for i in result.response['issues']} == {
        ('side', 'nutrition.source'), ('side', 'nutrition.protein_g'), ('protein', 'option_id'), ('fat', 'quantity')}
    assert 'dish' not in result.response
    validate(result.response)


def test_pins_cannot_override_grid_or_integer_units(meal):
    request, catalog = meal
    rice, egg, oil = request['ingredients']
    rice.update(pinned=True, quantity='56', grams='56')
    assert optimize_meal(request, catalog).search_status == 'infeasible'
    rice['pinned'] = False
    egg.update(quantity='1.5', grams='75', step='0.5')
    assert optimize_meal(request, catalog).search_status == 'infeasible'
    egg.update(pinned=False)
    oil.update(min='11', max='10')
    assert optimize_meal(request, catalog).search_status == 'infeasible'


def test_mixed_versions_units_and_ambiguous_quantities(meal):
    request, catalog = meal
    assert optimize_meal(request, dict(catalog, input_version='old')).search_status == 'missing_data'
    row = request['ingredients'][0]
    for changes in (dict(unit='pcs'), dict(grams='75'), dict(step='0'), dict(step='0.0000001')):
        with pytest.raises(ValueError):
            optimize_meal(dict(request, ingredients=[dict(row, **changes)]), catalog)
    with pytest.raises(ValueError):
        optimize_meal(request, catalog, ratios=[Ratio('side', 'missing', '0', '1')])
    with pytest.raises(ValueError):
        optimize_meal(request, catalog, bounds={'protein_g': '12'})
    with pytest.raises(ValueError):
        optimize_meal(dict(request, operation='replace', replace_line_id='fat'), catalog)


def test_oversized_model_is_not_reported_as_a_conflict(meal):
    request, catalog = meal
    request['ingredients'][0]['max'] = '999999999'
    catalog['options'][0]['nutrition']['calories_kcal'] = '350.000001'
    with pytest.raises(ValueError, match='CP-SAT'):
        optimize_meal(request, catalog)


@pytest.mark.parametrize('stop,expected', [('none', 'timeout'), ('incumbent', 'feasible'),
                                            ('second', 'feasible')])
def test_search_limit_with_and_without_incumbent(meal, monkeypatch, stop, expected):
    request, catalog = meal
    real_solve = cp_sat.cp_model.CpSolver.solve
    budgets = []

    def interrupted(solver, model):
        budgets.append(solver.parameters.max_time_in_seconds)
        if stop == 'none' or len(budgets) == 2:
            return cp_sat.cp_model.UNKNOWN
        assert real_solve(solver, model) == cp_sat.cp_model.OPTIMAL
        return cp_sat.cp_model.FEASIBLE if stop == 'incumbent' else cp_sat.cp_model.OPTIMAL

    monkeypatch.setattr(cp_sat.cp_model.CpSolver, 'solve', interrupted)
    monkeypatch.setattr(cp_sat, 'monotonic', iter([0, 0.125, 0.75]).__next__)
    result = optimize_meal(request, catalog)
    assert budgets == ([0.875, 0.25] if stop == 'second' else [0.875])
    assert result.search_status == expected
    validate(result.response)
    if expected == 'feasible':
        assert result.response['status'] == 'ok' and quantities(result)['side'] == 60
        assert result.objective == ('8.9', '5')
    else:
        assert result.response['issues'][0]['field'] == 'time_limit_ms'
        assert 'dish' not in result.response and result.objective is None


@pytest.mark.parametrize('status', ['optimal', 'feasible'])
@pytest.mark.parametrize('line,value,options,field,expected,actual', [
    ('side', 61, {}, 'step', 'шаг 5 от 40', '61'),
    ('side', 35, {}, 'quantity', 'от 40 до 80', '35'),
    ('side', 85, {}, 'quantity', 'от 40 до 80', '85'),
    ('protein', 1.5, {}, 'quantity', 'целое число', '1.5'),
    ('fat', 9, {}, 'pinned', '10 g', '9'),
    ('fat', 0, {}, 'pinned', '10 g', '0'),
    ('side', 60, {'ratios': [Ratio('side', 'protein', '1', '1.1')]}, 'ratio', '55', '60'),
    ('side', 60, {'scale_recipe': True}, 'scale_recipe', '60 × 50 / 55', '50'),
    ('side', 70, {'bounds': {'calories_kcal': (None, '450')}}, 'calories_kcal', '400', '406.5'),
    ('side', 60, {'bounds': {'protein_g': ('10.620001', None)}}, 'protein_g', '10.620001', '10.62'),
    ('side', 60, {'bounds': {'carbs_g': (None, '47.449999')}}, 'carbs_g', '47.449999', '47.45'),
])
def test_bad_solver_candidate_is_never_returned(meal, monkeypatch, status, line, value, options,
                                                field, expected, actual):
    request, catalog = meal
    amounts = dict(side=60, protein=1, fat=10)
    amounts[line] = value
    quantities = {k: int(v * cp_sat.SCALE) for k, v in amounts.items()}
    monkeypatch.setattr(optimizer, 'solve_portion', lambda *args: cp_sat.Solution(status, quantities, (0, 0)))
    if 'ratios' in options:
        options = dict(options, ratios=iter(options['ratios']))
    result = optimize_meal(request, catalog, tolerances={k: '999' for k in request['targets']}, **options)
    assert result.search_status == 'rejected' and result.response['status'] == 'infeasible'
    assert 'dish' not in result.response and result.objective is None and result.estimated is None
    issue = next(i for i in result.response['issues'] if i['field'] == field)
    assert expected in issue['message'] and actual in issue['message']
    validate(result.response)


def test_solver_cannot_truncate_mass_or_drop_an_optional_line(meal, monkeypatch):
    request, catalog = meal
    request['ingredients'][0].update(unit='ml', quantity='50', grams='16.66665', min='0', step='0.5')
    catalog['options'][0].update(unit='ml', grams_per_unit='0.333333')
    values = dict(side=50500000, protein=1000000, fat=10000000)
    monkeypatch.setattr(optimizer, 'solve_portion', lambda *args: cp_sat.Solution('optimal', values, (0, 0)))
    result = optimize_meal(request, catalog)
    assert result.search_status == 'rejected'
    assert '16.8333165' in result.response['issues'][0]['message']
    del values['side']
    result = optimize_meal(request, catalog)
    assert result.search_status == 'missing_data' and 'dish' not in result.response


def test_all_missing_conversion_and_label_data_before_search(meal, monkeypatch):
    request, catalog = meal
    monkeypatch.setattr(optimizer, 'solve_portion', lambda *args: pytest.fail('incomplete input'))
    request['ingredients'][0].pop('unit')
    catalog['options'][0].update(weighing_basis=None, grams_per_unit=None)
    catalog['options'][0]['nutrition'].update(source=' ', protein_g=None, fat_g=None)
    catalog['options'][2]['unit'] = 'unknown'
    catalog['options'][-1]['nutrition']['unit'] = None
    result = optimize_meal(request, catalog)
    assert result.search_status == 'missing_data' and 'dish' not in result.response
    assert {(i['line_id'], i['field']) for i in result.response['issues']} == {
        ('side', 'unit'), ('side', 'option_id'), ('side', 'grams'), ('side', 'nutrition.source'),
        ('side', 'nutrition.protein_g'), ('side', 'nutrition.fat_g'), ('protein', 'unit'), ('fat', 'nutrition')}
    validate(result.response)


@pytest.mark.parametrize('defect', ['id', 'removed', 'quantity', 'unpinned', 'zero'])
def test_replacement_checks_original_pins_even_when_omitted_at_zero(data, monkeypatch, defect):
    previous = data['cases']['select']['request']
    request = data['cases']['replace']['request']
    request['ingredients'].reverse()
    oil = request['ingredients'][0]
    if defect == 'zero':
        for row in (previous['ingredients'][-1], oil):
            row.update(quantity='0', grams='0')
    before = deepcopy(previous)
    result = optimize_meal(request, data['catalog'], previous_request=previous)
    assert result.response['status'] == 'ok'
    if defect == 'id':
        request['previous_request_id'] = 'another'
    elif defect == 'removed':
        request['ingredients'].remove(oil)
    elif defect == 'unpinned':
        oil['pinned'] = False
    else:
        oil.update(quantity='9', grams='9')
    monkeypatch.setattr(optimizer, 'solve_portion', lambda *args: pytest.fail('invalid replacement'))
    result = optimize_meal(request, data['catalog'], previous_request=previous)
    assert result.search_status == 'missing_data' and 'dish' not in result.response
    assert result.response['issues'][0]['field'] == ('previous_request_id' if defect == 'id' else 'pinned')
    assert before == previous
    validate(result.response)
