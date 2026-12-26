"""Shared, synthetic preview examples. No database or running services required."""
import json
from decimal import Decimal
from importlib import import_module
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / 'contracts/menu/v1'


@pytest.fixture(scope='module')
def menu_schema():
    schema = json.loads((CONTRACT / 'schema.json').read_text(encoding='utf-8'))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


@pytest.fixture(scope='module')
def menu_examples(menu_schema):
    examples = json.loads((CONTRACT / 'examples.json').read_text(encoding='utf-8'))
    menu_schema.validate(examples)
    return examples


def index(rows, key='line_id'):
    result = {row[key]: row for row in rows}
    assert len(result) == len(rows), f'Duplicate {key}'
    return result


def test_catalog(menu_examples):
    options = index(menu_examples['catalog']['options'], 'option_id')
    dry, boiled = options['dry'], options['boiled']
    assert dry['ingredient_id'] == boiled['ingredient_id'] == 'rice'
    assert (dry['state'], dry['weighing_basis']) == ('dry', 'before_cooking')
    assert (boiled['state'], boiled['weighing_basis']) == ('boiled', 'after_cooking')
    assert dry['food_id'] != boiled['food_id']
    assert dry['nutrition']['calories_kcal'] != boiled['nutrition']['calories_kcal']
    assert dry['product_id'] and dry['product_id'] != dry['food_id']
    assert set(index(dry['lots'], 'stock_id')) == {'lot-a', 'lot-b'}
    assert boiled['product_id'] is None and not boiled['lots']


def check_amount(line, option):
    assert line['unit'] == option['unit']
    factor = option['grams_per_unit']
    if line['quantity'] is None or factor is None:
        assert line['grams'] is None
        return
    quantity = Decimal(line['quantity'])
    if line['unit'] == 'pcs':
        assert quantity == int(quantity)
    assert Decimal(line['grams']) == quantity * Decimal(factor)


@pytest.mark.parametrize('case', ['select', 'replace', 'missing_data', 'infeasible', 'timeout'])
def test_exchange(menu_examples, case):
    catalog = menu_examples['catalog']
    options = index(catalog['options'], 'option_id')
    pair = menu_examples['cases'][case]
    request, response = pair['request'], pair['response']
    assert request['input_version'] == response['input_version'] == catalog['input_version']
    assert request['request_id'] == response['request_id']
    assert request['operation'] == ('replace' if case == 'replace' else 'select')
    requested = index(request['ingredients'])
    for line in requested.values():
        check_amount(line, options[line['option_id']])
    if case not in ('select', 'replace'):
        assert response['status'] == case
        for issue in response['issues']:
            if 'line_id' in issue:
                assert issue['line_id'] in requested
        return

    assert response['status'] == 'ok'
    actual = index(response['dish']['ingredients'])
    assert actual.keys() == requested.keys()
    for key, row in actual.items():
        spec = requested[key]
        assert row['option'] == options[spec['option_id']]
        check_amount(row, row['option'])
        assert row['pinned'] == spec['pinned']
        if spec['pinned']:
            assert (row['quantity'], row['grams']) == (spec['quantity'], spec['grams'])
        quantity = Decimal(row['quantity'])
        minimum = Decimal(spec['min'])
        assert minimum <= quantity <= Decimal(spec['max'])
        assert (quantity - minimum) % Decimal(spec['step']) == 0


@pytest.mark.parametrize('case', ['select', 'replace'])
def test_portion_and_deviation(menu_examples, case):
    # Docker copies meals-mcp to /app/meals. Only use the pure calculation module.
    nutrition = import_module('meals-mcp.nutrition' if (ROOT / 'meals-mcp').is_dir() else 'meals.nutrition')

    pair = menu_examples['cases'][case]
    request, dish = pair['request'], pair['response']['dish']
    ingredients = [dict(grams=row['grams'], nutrition=nutrition.Label(**row['option']['nutrition']).model_dump())
                   for row in dish['ingredients']]
    result = nutrition.portion(ingredients)
    assert dish['nutrition'] == {key: result[key] for key in nutrition.NUTRIENTS}
    assert Decimal(result['calories_kcal']) <= Decimal(request['max_calories_kcal'])
    for key in nutrition.NUTRIENTS:
        assert Decimal(dish['deviation'][key]) == Decimal(result[key]) - Decimal(request['targets'][key])


def test_replacement_preserves_pins(menu_examples):
    cases = menu_examples['cases']
    previous = cases['select']['response']
    request = cases['replace']['request']
    assert request['previous_request_id'] == previous['request_id'] != request['request_id']
    before = index(previous['dish']['ingredients'])
    after = index(cases['replace']['response']['dish']['ingredients'])
    target = request['replace_line_id']
    assert not before[target]['pinned']
    assert (before[target]['option']['state'], after[target]['option']['state']) == ('dry', 'boiled')
    assert {key for key, row in before.items() if row['pinned']} == {'protein', 'fat'}
    assert {key for key in before if before[key] != after[key]} == {target}


def test_refusals(menu_examples):
    cases = menu_examples['cases']
    missing = cases['missing_data']
    rows = index(missing['request']['ingredients'])
    assert rows['protein']['grams'] is None and rows['fat']['grams'] == '0'
    issue = missing['response']['issues'][0]
    assert (issue['line_id'], issue['field']) == ('protein', 'grams')

    conflict = cases['infeasible']
    issue = conflict['response']['issues'][0]
    fixed = index(conflict['request']['ingredients'])[issue['line_id']]
    assert fixed['pinned'] and issue['field'] == 'max_calories_kcal'
    option = index(menu_examples['catalog']['options'], 'option_id')[fixed['option_id']]
    calories = Decimal(fixed['grams']) * Decimal(option['nutrition']['calories_kcal']) / 100
    assert calories > Decimal(conflict['request']['max_calories_kcal'])

    timeout = cases['timeout']
    assert timeout['response']['issues'][0]['field'] == 'time_limit_ms'
    assert timeout['request']['time_limit_ms'] < cases['select']['request']['time_limit_ms']


def test_reject_ambiguous_messages(menu_examples, menu_schema):
    cases = menu_examples['cases']
    success = cases['select']['response']
    failure = cases['timeout']['response']
    response = menu_schema.evolve(schema={'$ref': '#/$defs/response'})
    assert response.is_valid(success) and response.is_valid(failure)
    assert not response.is_valid(dict(success, issues=failure['issues']))
    assert not response.is_valid(dict(failure, dish=success['dish']))
    assert not response.is_valid(dict(failure, issues=[]))
    assert not response.is_valid(dict(failure, schema_version=2))
    line = menu_schema.evolve(schema={'$ref': '#/$defs/requestedLine'})
    measured = cases['missing_data']['request']['ingredients'][-1]
    assert line.is_valid(measured)
    assert not line.is_valid(dict(measured, grams=0))
    assert not line.is_valid({k: v for k, v in measured.items() if k != 'grams'})
