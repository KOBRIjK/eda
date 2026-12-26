"""Exercise the reviewed vocabulary with synthetic D2 lines, without shipping the corpus."""
import pytest

import eda_recipe_mapping as mapping
from eda_recipe_lines import parse_line


def line(key, name, note=None, *, quantity=50, unit='g'):
    parsed = parse_line(dict(id=key, name={'ru': name}, quantity=quantity, unit=unit,
                             note={'ru': note} if note else None))
    return dict(parsed, ingredient_id=key, recipe_id='fixture', recipe_no=1, recipe_name='Пример')


def resolve(*args, **kwargs):
    concepts, forms = mapping.vocabulary()
    return mapping._match(line(*args, **kwargs), mapping.decisions(concepts, forms),
                          concepts, forms, 'fixture')


def test_review_targets_only_real_concepts_and_forms():
    concepts, forms = mapping.vocabulary()
    rules = mapping.decisions(concepts, forms)
    assert len({key[0] for key in rules}) == 100
    assert {rule['status'] for rule in rules.values()} == set(mapping.STATUSES)
    assert all(rule['reason'] for rule in rules.values())


def test_glossary_separates_labels_and_does_not_expose_recipes():
    pepper = mapping.reviewed_labels('  PEPPER ')
    assert pepper['ingredient_id'] == 'pepper'
    assert len(pepper['entries']) == 5
    assert {e['concept'] for e in pepper['entries']} == {'Перец сладкий', 'Перец чёрный', None}
    assert not any('raw' in e or 'recipe_id' in e for e in pepper['entries'])
    assert not mapping.reviewed_labels('pepp') and not mapping.reviewed_labels('../pepper')


@pytest.mark.parametrize('key,name,status,concept', [
    ('pepper', 'Перец сладкий', 'confirmed', 'bell-pepper'),
    ('pepper', 'Чёрный перец горошком', 'confirmed', 'black-pepper'),
    ('pepper', 'Перец', 'review', None),
    ('pepper', 'pepper', 'review', None),
    ('pepper', 'Зелёный перец', 'review', None),
    ('pepper', 'Белый перец горошком', 'rejected', None),
    ('salt', 'Соль и перец', 'rejected', None),
    ('cream', 'Сметана', 'confirmed', 'sour-cream'),
    ('cream', 'Сливки', 'confirmed', 'cream'),
    ('cornflour', 'Кукурузная мука', 'rejected', None),
    ('cornflour', 'Кукурузный крахмал', 'confirmed', 'cornstarch'),
    ('onion', 'Зелёный лук', 'confirmed', 'scallion'),
    ('onion', 'Лук', 'confirmed', 'onion'),
    ('oil', 'Растительное масло', 'review', None),
    ('oil', 'Оливковое масло', 'confirmed', 'olive-oil'),
    ('oliveoil', 'Растительное масло', 'review', None),
    ('unknown', 'Соль', 'review', None),
])
def test_external_id_is_not_a_concept(key, name, status, concept):
    row = resolve(key, name)
    assert (row['status'], row['concept_id']) == (status, concept)
    assert row['reason'] and 'food_id' not in row
    if not concept:
        assert row['form_id'] is None and 'unconfirmed_concept' in row['mapping_exclusions']


def test_context_and_mass_guards():
    raw = resolve('peanuts', 'Арахис', 'сырой, очищенный')
    assert raw['form_id'] == 'fdc-172430' and raw['mass_basis'] == 'net'
    assert not raw['mapping_exclusions']
    assert not resolve('chickpeas', 'Сухой нут', 'замочить на ночь')['mapping_exclusions']
    for key, label, note in [('peanuts', 'Жареный арахис', None), ('chickpeas', 'Нут', 'варёный'),
                             ('potato', 'Картофель', 'отварной'), ('rice', 'Варёный рис', None)]:
        row = resolve(key, label, note)
        assert row['concept_id'] and not row['form_id']
        assert 'unconfirmed_form' in row['mapping_review']
    assert resolve('egg', 'Яйца', 'варёные вкрутую')['form_state'] == 'boiled'
    assert resolve('egg', 'Яйца', 'отварить')['form_id'] is None
    for note in ['варёный', 'после варки', 'сырой']:
        conflict = resolve('chickpeas', 'Сухой нут', note)
        assert conflict['form_id'] is None and conflict['reason'] == 'form_conflict'
    for note in ['или чечевица', 'по желанию', 'поровну']:
        assert resolve('chickpeas', 'Сухой нут', note)['status'] == 'rejected'
    assert resolve('chickpeas', 'Сухой нут', 'брутто')['mapping_exclusions']
    assert resolve('chickpeas', 'Сухой нут', unit='tbsp')['mapping_exclusions']
    assert resolve('salt', 'Соль')['mapping_exclusions'] == ['unknown_state']


def test_duplicate_and_reviewed_variant_are_transitive_and_independent_of_order():
    a, b = line('salt', 'Соль'), line('oil', 'Масло')
    recipes = dict(z=[a, b], x=[dict(b, quantity='20'), a], y=[a], w=[dict(a, name='Соль и перец')])
    groups = [dict(recipe_ids='y|z', reason='Проверенная пара')]
    families = mapping.families(recipes, groups)
    assert families == mapping.families(dict(reversed(recipes.items())), groups)
    assert families['x'] == families['y'] == families['z'] != families['w']
    with pytest.raises(ValueError, match='invalid_family'):
        mapping.families(recipes, [dict(recipe_ids='z|lost', reason='x')])


def test_confirmed_only_unique_per_recipe_and_no_mixture_pairs(monkeypatch):
    source = dict(source_id='unitools', version='2.0.0', sha256=mapping.REVIEWED[2], parser_version=1,
                  revision='test', source_url='test', attribution='test', license='test', license_url='test')
    lines = [line('egg', 'Яйцо'), line('eggs', 'Яйца'), line('salt', 'Соль и перец'),
             line('pepper', 'Зелёный перец'), line('peanuts', 'Арахис', 'сырой, очищенный'),
             dict(line('pepper', 'Чёрный перец', unit='toTaste', quantity=None), recipe_id='other'),
             dict(line('salt', 'Соль'), recipe_id='last')]
    keys = {r['ingredient_id'] for r in lines}
    read = mapping._read
    monkeypatch.setattr(mapping, '_read', lambda f: [] if f == 'families.csv' else
                        [row for row in read(f) if row['ingredient_id'] in keys])
    report, audit, verified = mapping.match(source, lines)
    assert report['decisions'] == {'confirmed': 5, 'review': 1, 'rejected': 1}
    assert [r['ingredient_id'] for r in audit['top']] == ['pepper', 'salt', 'egg', 'eggs', 'peanuts']
    assert report['recipes_with_concept_pairs'] == 1
    assert audit['recipes'][0]['concepts'] == ['egg', 'peanut']
    assert len(verified['combinations']) == 5 and len(verified['measured']) == 4
    assert [r['ingredient_id'] for r in verified['proportions']] == ['peanuts']
    assert report['coverage']['all']['recipes_complete'] == 2
    assert report['coverage']['measured']['recipes_complete'] == 1
    assert report['coverage']['measured']['recipes'] == 2
    assert report['coverage']['exact_mass']['lines'] == 6
    assert [r['name'] for r in audit['review']] == ['Яйцо', 'Яйца', 'Зелёный перец', 'Соль']
    assert all(r['mapping_version'] == report['mapping_version'] and
               r['catalog_version'] == report['catalog_version'] for rows in audit.values() for r in rows)
    assert all(r['status'] == 'confirmed' for r in verified['combinations'])
    assert mapping.match(source, lines)[0] == report
    with pytest.raises(ValueError, match='review_version_conflict'):
        mapping.match(dict(source, parser_version=2), lines)
    with pytest.raises(ValueError, match='review_scope_conflict'):
        mapping.match(source, lines + [line('extra', 'Соль')])
    monkeypatch.setattr(mapping, 'CATALOG_VERSION', 'changed')
    with pytest.raises(ValueError, match='catalog_version_conflict'):
        mapping.match(source, lines)


def test_conflicting_decisions_cannot_be_loaded(monkeypatch):
    concepts, forms = mapping.vocabulary()
    salt = mapping._read('decisions.csv')[0]
    for rows in [[salt, salt], [dict(salt, concept_id='rice')], [dict(salt, status='review')],
                 [dict(salt, concept_id='missing')], [dict(salt, reason='')]]:
        monkeypatch.setattr(mapping, '_read', lambda f: rows)
        with pytest.raises(ValueError):
            mapping.decisions(concepts, forms)
