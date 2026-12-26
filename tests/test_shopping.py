"""Shopping calculations on synthetic S1 allocations and actual L1 parsing."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from eda_shopping import cooking_days, shopping_list
from yandex_lavka_mcp.offers import PackageLink

FIRST, SECOND = '2027-01-01', '2027-01-02'
NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)
FOOD = '00000000-0000-4000-8000-000000000001'
PRODUCTS = {'my-rice': dict(food_id=FOOD, revision=3)}
LINK = PackageLink(lavka_id='rice', product_id='my-rice', food_id=FOOD,
                   package_id='bag', quantity=500, unit='g', confirmed=True)
ITEM = dict(id='rice', title='Рис', amount='500 г', available=True, currentPrice='99,95', currency='RUB')


def rice(quantity=600, unit='g', product_id='my-rice', **kwargs):
    return dict(name='Рис', product_id=product_id, quantity=quantity, unit=unit, **kwargs)


def dish(*ingredients, **kwargs):
    return dict(ingredients=list(ingredients), **kwargs)


def allocation(*uncovered, empty=False, unknown=(), missing=()):
    """Supply the S1 result per eligible ingredient in cooking order."""
    def allocate(days):
        balances = iter(uncovered)

        def result(need):
            remaining = next(balances, need['quantity'])
            deficit = None if empty or unknown or missing else remaining
            return dict(need=need, uncovered=remaining, deficit=deficit,
                        unknown_batches=unknown, missing_weights=missing)

        return dict(initial_inventory_needed=empty, days={
            day: dict(portions=[dict(items=[result(n) for n in p]) for p in portions])
            for day, portions in days.items()
        })
    return allocate


def preview(*ingredients, menu=None, products=PRODUCTS, allocate=None, items=(ITEM,), links=(LINK,), now=NOW):
    menu = menu if menu is not None else {FIRST: [dish(*ingredients)]}
    return shopping_list(cooking_days(menu), products, allocate=allocate or allocation(),
                         response={'products': list(items)}, links=links,
                         observed_at=NOW, as_of=now, currency='RUB')


def test_two_dishes_one_allocation_and_replacement():
    menu = {SECOND: [dish(rice(200))], FIRST: [dish(rice(200))]}
    before = deepcopy((menu, PRODUCTS, ITEM))
    result = preview(menu=menu, allocate=allocation(0, 100))
    row, = result['purchases']
    assert (row['required'], row['covered'], row['deficit']) == (400, 300, 100)
    assert (row['packs'], row['purchased'], row['leftover']) == (1, 500, 400)
    assert result['total'] == result['known_subtotal'] == Decimal('99.95')
    replaced = preview(menu={**menu, SECOND: [dish(rice(80))]}, allocate=allocation(0, 0), items=())
    assert replaced['purchases'] == replaced['review'] == []
    assert replaced['covered'][0]['required'] == 280 and replaced['total'] == 0
    assert (menu, PRODUCTS, ITEM) == before


def test_sum_before_rounding_and_compare_whole_packs():
    large = LINK.model_copy(update=dict(lavka_id='big', package_id='big', quantity=Decimal(1000)))
    big = dict(ITEM, id='big', amount='1 кг', currentPrice='201')
    result = preview(rice('550'), rice(50), links=[large, LINK], items=[big, ITEM])
    row, = result['purchases']
    assert (row['deficit'], row['packs'], row['purchased'], row['leftover']) == (600, 2, 1000, 400)
    assert row['offer']['package_id'] == 'bag' and row['offer']['source'] == 'lavka.category'
    assert row['offer']['observed_at'] == NOW.isoformat()
    assert row['cost'] == result['total'] == Decimal('199.90')


def test_whole_preparation_only_once_at_first_cooking():
    batch = dish(rice(200), rice(100), preparation_id='batch')
    menu = {SECOND: [batch], FIRST: [batch, dish(rice(200))]}
    assert cooking_days(menu)[SECOND] == []
    row, = preview(menu=menu)['purchases']
    assert row['required'] == 500 and row['packs'] == 1
    with pytest.raises(ValueError, match='заготовки'):
        cooking_days({FIRST: [batch, dish(rice(300), preparation_id='batch')]})


@pytest.mark.parametrize(('allocate', 'issue'), [
    (allocation(empty=True), 'initial_inventory_needed'),
    (allocation(400, unknown=['u']), 'unknown_batches'),
    (allocation(400, missing=['pack']), 'missing_weights'),
])
def test_unconfirmed_stock_blocks_purchase(allocate, issue):
    result = preview(rice(), allocate=allocate)
    row, = result['review']
    assert issue in row['issues'] and row['deficit'] is row['packs'] is None
    assert not result['purchases'] and result['known_subtotal'] == 0 and result['total'] is None
    if issue != 'initial_inventory_needed':
        assert row['covered'] == 200 and row[issue]


def test_unknown_demand_does_not_turn_into_zero_or_a_partial_order():
    result = preview(rice(0), rice(300), rice(None))
    row, = result['review']
    assert row['issues'] == ['unknown_quantity']
    assert row['required'] is row['deficit'] is row['packs'] is result['total'] is None
    assert not result['purchases']


def test_unknown_pack_mass_is_not_the_vendor_pack_or_a_guessed_purchase():
    result = preview(rice(2, 'pack'), rice(200))
    line, = result['review']
    assert line['missing_weights'] == ['pack'] and line['packs'] is None
    assert line['deficit'] == 2 and line['unit'] == 'pack'
    assert result['purchases'][0]['deficit'] == 200 and result['total'] is None


def test_same_names_or_an_unconfirmed_link_cannot_set_a_price():
    result = preview(rice(50, product_id=None), rice(50, product_id=None), rice(300),
                     links=[LINK.model_copy(update=dict(confirmed=False))])
    assert not result['purchases'] and len(result['review']) == 3
    assert result['review'][-1]['issues'] == ['needs_review']
    unlinked = preview(rice(200), products={'my-rice': dict(food_id=None, revision=3)})
    assert unlinked['review'][0]['issues'] == ['unconfirmed_food']
    assert preview(rice(200), items=())['review'][0]['issues'] == ['missing_offer']


def test_identity_and_units_keep_uncertain_rows_separate_from_known_subtotal():
    products = dict(PRODUCTS, other=dict(food_id=FOOD, revision=1))
    result = preview(rice(100), rice(1, 'ml'), rice(10, product_id='other'),
                     rice(20, product_id=None), rice(30, product_revision=2),
                     rice(40, food_id='changed'), rice(50, unit='kg'), products=products)
    row, = result['purchases']
    assert row['required'] == 100
    assert result['known_subtotal'] == Decimal('99.95') and result['total'] is None
    assert sorted(r['required'] for r in result['review']) == [1, 10, 20, 30, 40, 50]
    assert sorted(r['issues'][0] for r in result['review']) == [
        'missing_offer', 'unconfirmed_product', 'unconfirmed_product', 'unconfirmed_product',
        'unit_mismatch', 'unit_mismatch']


def test_exact_conversions_use_personal_factors_and_not_a_vendor_pack_weight():
    products = {'my-rice': dict(PRODUCTS['my-rice'], grams_per_pack=300, grams_per_ml=Decimal('0.8'))}
    result = preview(rice(1, 'pack'), rice(250, 'ml'), rice('0.000001'), products=products)
    row, = result['purchases']
    assert row['unit'] == 'g' and row['required'] == Fraction('500.000001')
    assert row['packs'] == 2 and row['leftover'] == Fraction('499.999999')
    volume = LINK.model_copy(update=dict(unit='ml', product_id=None))
    for product, size in [(PRODUCTS, 500), (products, 400)]:
        result = preview(rice(501, 'ml'), links=[volume], items=[dict(ITEM, amount='0,5 л')], products=product)
        row, = result['purchases']
        assert row['packs'] == 2 and row['purchased'] == 2 * size


@pytest.mark.parametrize(('changed', 'issue', 'packs'), [
    (dict(amount=None), 'unknown_package', None),
    (dict(amount='1 кг'), 'needs_review', None),
    (dict(available=False), 'unavailable', None),
    (dict(currentPrice=None), 'unknown_price', 2),
    (dict(currency='USD'), 'currency_mismatch', 2),
    (dict(currentPrice=None, pricePerUnit=dict(amount='100 г', price='25')), 'weight_only', 2),
])
def test_quantity_and_price_are_independent(changed, issue, packs):
    result = preview(rice(), items=[dict(ITEM, **changed)])
    row, = result['review']
    assert row['deficit'] == 600 and issue in row['issues']
    assert row['packs'] == packs and row['cost'] is result['total'] is None
    assert result['known_subtotal'] == 0


def test_recheck_at_replacement_and_do_not_mix_known_and_unknown_prices():
    stale = preview(rice(), now=NOW + timedelta(hours=24))
    row, = stale['review']
    assert row['issues'] == ['stale_price'] and row['leftover'] == 400
    assert stale['total'] is None
    other = LINK.model_copy(update=dict(lavka_id='second', product_id='other', package_id='second'))
    result = preview(rice(), rice(100, product_id='other'), links=[LINK, other],
                     products=dict(PRODUCTS, other=PRODUCTS['my-rice']),
                     items=[ITEM, dict(ITEM, id='second', currentPrice=None)])
    assert result['review'][0]['issues'] == ['unknown_price']
    assert result['known_subtotal'] == Decimal('199.90') and result['total'] is None
