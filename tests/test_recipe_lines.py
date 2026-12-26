"""Small invented examples. The pinned corpus is never copied into a test image."""
import json

import pytest

from eda_recipe_lines import analyze_lines, parse_line, parse_measure


def item(name='Картофель', quantity=1, unit='piece', note=None, **extra):
    return dict(id='sample', name={'ru': name}, quantity=quantity, unit=unit,
                scaling='linear', note={'ru': note} if note else None, **extra)


@pytest.mark.parametrize('text,unit,quantity,grams', [
    ('1 шт. (120 г)', 'pcs', '1', '120'),
    ('2 шт. по 75 г', 'pcs', '2', '150'),
    ('1,25 кг', 'g', '1250', '1250'),
    ('0.005 kg', 'g', '5', '5'),
    ('0,75 л', 'ml', '750', None),
    ('200 мл (180 г)', 'ml', '200', '180'),
    ('1 ст. л.', 'tbsp', '1', None),
    ('1 ч. л. (4,5 г)', 'tsp', '1', '4.5'),
    ('2 ст. л. (по 4,25 г)', 'tbsp', '2', '8.5'),
    ('По вкусу', 'toTaste', None, None),
])
def test_normalized_units(text, unit, quantity, grams):
    row = parse_measure(text)
    assert (row['unit'], row['quantity'], row['grams']) == (unit, quantity, grams)
    assert row['grams_range'] is None
    assert bool(row['mass_issue']) == (grams is None)


@pytest.mark.parametrize('text,issue', [
    ('0 г', 'invalid_amount'), ('-1 г', 'invalid_amount'), ('8–3 г', 'invalid_amount'),
    ('12 мерок', 'unknown_unit'), ('g', 'missing_quantity'), ('2 шт. (80 г)', 'ambiguous_equivalent'),
    ('1 стакан', 'no_mass_factor'), ('1 л', 'no_mass_factor'),
])
def test_unknown_is_not_zero(text, issue):
    row = parse_measure(text)
    assert row['mass_issue'] == issue
    assert row['grams'] is row['grams_range'] is None


def test_range_keeps_both_endpoints_without_a_midpoint():
    row = parse_measure('80–100 г')
    assert row['quantity_range'] == row['grams_range'] == ['80', '100']
    assert row['quantity'] is row['grams'] is None
    assert parse_measure('0,05—0,1 кг')['grams_range'] == ['50', '100']
    pieces = parse_line(item('Сырые овощи', 4, note='по 500-700 г'))
    assert pieces['piece_grams_range'] == ['500', '700']
    assert pieces['grams_range'] == ['2000', '2800']
    assert pieces['grams'] is None and 'mass_range' in pieces['proportion_exclusions']
    cuts = parse_line(item('Мясо', 800, 'g', 'по 150-200 г, отбить'))
    assert cuts['grams'] == '800' and cuts['piece_grams_range'] == ['150', '200']
    assert parse_line(item('Мясо', 1.5, 'kg', 'кусками по 200 г'))['grams'] == '1500'


def test_equivalence_is_line_local():
    measured = parse_line(item(note='(120 г)'))
    assert measured['grams'] == '120' and measured['mass_source'] == 'line_total'
    assert parse_line(item())['grams'] is None
    assert parse_line(item(quantity=2, note='по 120 г, очистить'))['grams'] == '240'
    assert parse_line(item(quantity=2, note='всего 120 г'))['grams'] == '120'
    for note in ['или 500 г масла', 'кусками по 100 г', 'около 80 г', 'по 10 см', '20 % жирности']:
        assert parse_line(item(note=note))['grams'] is None


@pytest.mark.parametrize('name,note,reason', [
    ('Чай или кофе', None, 'alternatives'),
    ('Фасоль', 'или 1 кг чечевицы', 'alternatives'),
    ('Груша', 'кубиками; можно яблоко', 'alternatives'),
    ('Соль и перец', None, 'mixture'),
    ('Лук, перец, морковь', None, 'mixture'),
    ('Смесь трав', None, 'mixture'),
    ('Коренья', 'по желанию', 'optional'),
])
def test_ambiguous_line_cannot_form_a_pair_or_assign_a_component_weight(name, note, reason):
    row = parse_line(item(name, 100, 'g', note))
    assert row['grams'] == '100'  # one total on the source line
    assert reason in row['combination_exclusions'] and reason in row['proportion_exclusions']
    assert reason in row['review_reasons']
    assert all(isinstance(label, str) for label in row['alternatives'] + row['components'])
    assert bool(row['alternatives']) == (reason == 'alternatives')


def test_state_section_and_edible_weight():
    served = parse_line(item('Картофель', 300, 'g', 'варёный, к подаче'))
    assert served['state'] == 'boiled' and served['section'] == 'к подаче'
    assert served['weighing_basis'] is None
    assert parse_line(item(note='вес до варки'))['weighing_basis'] == 'before_cooking'
    assert parse_line(item(note='вес после варки'))['weighing_basis'] == 'after_cooking'
    assert not served['proportion_exclusions']
    assert parse_line(item('Рис для начинки', note='отварить'))['section'] == 'для начинки'
    assert parse_line(item('Корень', section='Тесто'))['section'] == 'Тесто'
    assert parse_line(item('Курица, кусочками'))['components'] == []
    for name in ('Варенье', 'Сыр', 'Сухое вино', 'Щепа для копчения'):
        assert parse_line(item(name))['state'] is None
    for note in ('отварить', 'замочить на ночь', 'запечь'):
        assert parse_line(item(note=note))['state'] is None
    for name, state in [('Сухой рис', 'dry'), ('Рис вареный', 'boiled'), ('Рис сырой', 'raw')]:
        assert parse_line(item(name))['state'] == state
    for note in ('брутто', 'на кости', 'с отваром', 'с рассолом'):
        row = parse_line(item('Варёный продукт', 60, 'g', note))
        assert not row['combination_exclusions']
        assert 'uncertain_edible_weight' in row['proportion_exclusions']
    assert parse_line(item(note='без кости'))['mass_basis'] == 'net'
    assert parse_line(item(note='после слива'))['mass_basis'] == 'drained'


def test_samples_preserve_keys_order_context_and_exclusion_reasons():
    items = [item('Сырой картофель', note='(120 г)'), item('Рис', 50, 'g'),
             item('Укроп', None, 'toTaste'), item('Травы', 2, 'tsp'),
             item('Мята или укроп', 10, 'g'), item('Лук и чеснок', 60, 'g')]
    recipe = dict(slug='fixture', name={'ru': 'Пример'}, baseServings=2, ingredients=items)
    other = dict(recipe, slug='other', ingredients=[item('Сырой картофель')])
    recipes = [(1, {**recipe, 'yield': '0,5 кг'}), (2, other)]
    originals = [(n, j, json.dumps(i)) for n, r in recipes for j, i in enumerate(r['ingredients'], 1)]
    report, groups = analyze_lines(dict(source_id='source', version='1'), recipes, originals)
    assert [r['line_no'] for r in groups['combinations']] == [1, 2, 3, 4, 1]
    assert [r['line_no'] for r in groups['measured']] == [1, 2]
    single, = groups['proportions']
    assert single['grams'] == '120' and single['servings'] == 2 and single['yield_measure']['grams'] == '500'
    assert [r['line_no'] for r in groups['review']] == [2, 5, 6]
    assert report['partition'] == dict(proportions=1, combinations_only=4, review_only=2)
    assert report['mass'] == dict(exact=4, interval=0, unknown=3)
    assert groups['lines'][-1]['yield_measure'] is None and groups['lines'][-1]['grams'] is None
    for row, key in zip(groups['lines'], originals, strict=True):
        assert (row['recipe_no'], row['line_no'], row['raw']) == key
        assert bool(row['proportion_exclusions']) == (row not in groups['proportions'])
    with pytest.raises(ValueError, match='line_mismatch'):
        analyze_lines(dict(source_id='source', version='1'), recipes, originals[::-1])
