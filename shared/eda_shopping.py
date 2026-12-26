"""Read-only shopping preview for a menu, dated stock allocation and Lavka snapshot."""
from decimal import Decimal
from fractions import Fraction
from math import ceil

from yandex_lavka_mcp.offers import catalog_offers


def cooking_days(menu):
    """Turn dishes into S1 portions. Repeated preparations describe the whole batch."""
    seen = {}
    days = {}
    for day in sorted(menu):
        days[day] = []
        for dish in menu[day]:
            portion = []
            for line in dish['ingredients']:
                option = line.get('option', line)
                portion.append(dict(name=option['name'], product_id=option.get('product_id'),
                                    food_id=option.get('food_id'), product_revision=option.get('product_revision'),
                                    unit=line['unit'], quantity=line.get('quantity')))
            batch = dish.get('preparation_id')
            if batch is not None:
                if not isinstance(batch, str) or not batch.strip():
                    raise ValueError('Укажите идентификатор заготовки.')
                if batch in seen:
                    if seen[batch] != portion:
                        raise ValueError('У одной заготовки разный состав.')
                    continue
                seen[batch] = portion
            days[day].append(portion)
    return days


def _scale(product, unit):
    """Amounts without a known weight can still be compared in the same unit."""
    weight = product.get('grams_per_' + unit)
    return ('g', Fraction(weight)) if weight else (unit, Fraction(1))


def _line(need, unit, required):
    return dict(name=need['name'], product_id=need['product_id'], food_id=need['food_id'],
                unit=unit, required=required, covered=None, deficit=None, packs=None,
                purchased=None, leftover=None, offer=None, cost=None, issues=[])


def _check(need, product):
    issues = []
    if (not need['product_id'] or not product
            or need['food_id'] not in (None, product['food_id'])
            or need['product_revision'] not in (None, product['revision'])):
        issues.append('unconfirmed_product')
    if need['unit'] not in ('g', 'ml', 'pcs', 'pack'):
        issues.append('unit_mismatch')
    return issues


def _prepare(days, products):
    groups, review, known = {}, [], {}
    for day, portions in days.items():
        known[day] = []
        for portion in portions:
            eligible = []
            for need in portion:
                key, unit = need['product_id'], need['unit']
                product = products.get(key)
                quantity = None if need['quantity'] is None else Fraction(need['quantity'])
                if quantity == 0:
                    continue
                if quantity is not None and quantity < 0:
                    raise ValueError('Проверьте количество ингредиента.')
                issues = _check(need, product)
                if issues:
                    line = _line(need, unit, quantity)
                    line['issues'] = issues
                    if quantity is None:
                        issues.append('unknown_quantity')
                    review.append(line)
                    continue
                base, ratio = _scale(product, unit)
                if (key, base) not in groups:
                    line = _line(need, base, Fraction(0))
                    line.update(food_id=product['food_id'], covered=Fraction(0))
                    groups[key, base] = line
                line = groups[key, base]
                if quantity is None:
                    line.update(required=None, covered=None, issues=['unknown_quantity'])
                elif line['required'] is not None:
                    line['required'] += quantity * ratio
                    eligible.append(dict(need, quantity=quantity * ratio, unit=base))
            if eligible:
                known[day].append(eligible)
    return groups, review, known


def _coverage(groups, plan):
    for day in plan['days'].values():
        for portion in day['portions']:
            for item in portion['items']:
                need = item['need']
                line = groups[need['product_id'], need['unit']]
                if line['required'] is None:
                    continue
                line['covered'] += need['quantity'] - item['uncovered']
                if item['deficit'] is None:
                    if not (item['unknown_batches'] or item['missing_weights'] or plan['initial_inventory_needed']):
                        line['issues'].append('unknown_stock')
                    for reason in ('unknown_batches', 'missing_weights'):
                        if item[reason]:
                            line.setdefault(reason, set()).update(item[reason])
    for line in groups.values():
        if plan['initial_inventory_needed']:
            line['covered'] = None
            line['issues'].append('initial_inventory_needed')
        for reason in ('unknown_batches', 'missing_weights'):
            if reason in line:
                line[reason] = sorted(line[reason])
                line['issues'].append(reason)
        if not line['issues']:
            line['deficit'] = line['required'] - line['covered']


def _matches(link, line):
    return (link['food_id'] == line['food_id']
            and link['product_id'] in (None, line['product_id']))


def _quote(line, product, offers, currency):
    if not line['food_id']:
        line['issues'].append('unconfirmed_food')
    if line['unit'] in ('pack', 'pcs'):
        line['missing_weights'] = [line['unit']]
        line['issues'].append('missing_weights')
    if line['issues']:
        return
    rejected = set()
    options = []
    for offer in offers:
        if offer['status'] == 'review':
            if any(_matches(link, line) for link in offer['candidates']):
                rejected.update(offer['issues'])
            continue
        if not _matches(offer, line):
            continue
        if offer['available'] is not True:
            rejected.update(offer['issues'])
            continue
        unit, ratio = _scale(product, offer['unit'])
        if unit != line['unit']:
            rejected.add('unit_mismatch')
            continue
        size = Fraction(offer['quantity']) * ratio
        packs = ceil(line['deficit'] / size)
        leftover = size * packs - line['deficit']
        issues = list(offer['issues'])
        if offer['currency'] and offer['currency'] != currency:
            issues.append('currency_mismatch')
        cost = None
        if offer['status'] == 'ready' and not issues:
            cost = Decimal(offer['confirmed_pack_price']) * packs
        # Compare complete packs of a single size. An unpriced option never wins on price.
        rank = (cost is None, cost, leftover, packs, offer['lavka_id'], offer['package_id'])
        options.append((rank, dict(packs=packs, purchased=size * packs, leftover=leftover,
                                   offer=offer, cost=cost, issues=issues)))
    if options:
        line.update(min(options, key=lambda pair: pair[0])[1])
    else:
        line['issues'] = sorted(rejected) or ['missing_offer']


def shopping_list(days, products, *, allocate, response, links, observed_at, as_of, currency):
    """Use one profile snapshot and a single S1 allocation in purchase mode.

    Pass cooking_days(menu), verified personal products and allocate(known_days).
    Re-evaluate the original L1 observation on every call, including replacements.
    """
    groups, review, known = _prepare(days, products)
    plan = allocate(known)
    _coverage(groups, plan)
    offers = catalog_offers(response, links, observed_at=observed_at, as_of=as_of)
    purchases, covered = [], []
    for line in groups.values():
        if line['deficit'] == 0:
            covered.append(line)
            continue
        if line['deficit'] is not None:
            _quote(line, products[line['product_id']], offers, currency)
        (review if line['issues'] else purchases).append(line)
    subtotal = sum((line['cost'] for line in purchases), Decimal(0))
    return dict(purchases=purchases, covered=covered, review=review,
                initial_inventory_needed=plan['initial_inventory_needed'],
                currency=currency, known_subtotal=subtotal, total=None if review else subtotal)
