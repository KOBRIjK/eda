"""Independent A1 portion checks. No CP-SAT variables, scores or scaled coefficients."""
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
import re

from . import nutrition

AMOUNT = re.compile(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?')
DELTA = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]{1,6})?')
UNITS = ('g', 'ml', 'pcs', 'pack')


@dataclass
class PortionCheck:
    missing: list[dict] = field(default_factory=list)
    violations: list[dict] = field(default_factory=list)
    values: dict[str, str] | None = None
    deviation: dict[str, str] | None = None
    estimated: bool | None = None

    def reject(self, key, expected, actual, line_id=None):
        self.violations.append(issue(key, f'Для {key} требуется {expected}, получено {actual}.',
                                     'Повторите подбор с соблюдением обязательных условий.', line_id))

    def check_bounds(self, totals, bounds, max_calories_kcal=None):
        """Check exact values even in recipe previews that have no optimization targets."""
        for key, value in totals.items():
            minimum, maximum = bounds.get(key, (None, None))
            if key == 'calories_kcal' and max_calories_kcal is not None:
                if maximum is None or Decimal(max_calories_kcal) < Decimal(maximum):
                    maximum = max_calories_kcal
            if minimum is not None and value < Decimal(minimum):
                self.reject(key, f'не менее {minimum}', f'{value:f}')
            if maximum is not None and value > Decimal(maximum):
                self.reject(key, f'не более {maximum}', f'{value:f}')


def issue(field, message, suggestion, line_id=None):
    item = dict(field=field, message=message, suggestion=suggestion)
    if line_id is not None:
        item['line_id'] = line_id
    return item


def _amount(value):
    return isinstance(value, str) and AMOUNT.fullmatch(value) is not None


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def replacement_issues(previous, request, rows):
    """Compare with the trusted previous request, including pins omitted at zero in its response."""
    if (request['operation'] != 'replace' or request.get('previous_request_id') != previous['request_id']
            or request['request_id'] == previous['request_id']
            or request['input_version'] != previous['input_version']
            or request['schema_version'] != previous['schema_version']):
        return [issue('previous_request_id', 'Замена не связана с исходным подбором.',
                      'Повторите замену по последнему успешному запросу и его снимку.')]
    issues = []
    for old in previous['ingredients']:
        key = old['line_id']
        new = rows.get(key)
        if not old['pinned'] or new == old:
            continue
        if new is None:
            detail = 'строка отсутствует'
        elif new.get('grams') != old['grams']:
            detail = f"получено {new.get('grams')} г"
        else:
            detail = 'изменён вариант, закрепление или параметры строки'
        issues.append(issue('pinned', f"Нужна исходная закреплённая строка ({old['grams']} г), {detail}.",
                            'Сохраните строку целиком или сначала снимите закрепление.', key))
    return issues


def ingredient_issues(row, option):
    """Report all unknowns together before solving or accepting a supplied dish."""
    line_id = row['line_id']
    issues = []
    if option is None:
        return [issue('option_id', 'Вариант отсутствует в снимке.',
                      'Выберите проверенную карточку ингредиента.', line_id)]
    if row.get('unit') not in UNITS or option.get('unit') not in UNITS:
        issues.append(issue('unit', 'Неизвестна единица измерения.',
                            'Уточните единицу количества и карточки (g, ml, pcs или pack).', line_id))
    if not _text(option.get('state')) or option.get('weighing_basis') not in (
            'before_cooking', 'after_cooking', 'as_served'):
        issues.append(issue('option_id', 'Неизвестны форма продукта или основание взвешивания.',
                            'Уточните состояние съедобной части при взвешивании.', line_id))
    for key in ('quantity', 'min', 'max', 'step'):
        if row.get(key) is None:
            issues.append(issue(key, 'Недостаточно данных о количестве.',
                                'Уточните исходную порцию, границы и шаг изменения.', line_id))
    factor = option.get('grams_per_unit')
    if not _amount(factor) or not Decimal(factor):
        issues.append(issue('grams', 'Неизвестна масса съедобной части на единицу (grams_per_unit).',
                            'Уточните массу единицы в граммах для выбранной формы продукта.', line_id))
    label = option.get('nutrition') or {}
    if label.get('basis_quantity') != '100' or label.get('unit') != 'g' or 'exclude_reason' in label:
        issues.append(issue('nutrition', 'Нет этикетки на 100 г.',
                            'Выберите карточку с КБЖУ на 100 г в указанном состоянии.', line_id))
    if not _text(label.get('source')):
        issues.append(issue('nutrition.source', 'Неизвестен источник КБЖУ.',
                            'Укажите источник пищевой ценности.', line_id))
    if not isinstance(label.get('estimated'), bool):
        issues.append(issue('nutrition.estimated', 'Неизвестна точность КБЖУ.',
                            'Уточните, являются ли значения оценочными.', line_id))
    for key in nutrition.NUTRIENTS:
        if not _amount(label.get(key)):
            issues.append(issue('nutrition.' + key, 'Не хватает показателя КБЖУ.',
                                'Уточните значение на 100 г по этикетке.', line_id))
    return issues


def _line(check, row, option, item):
    """An omitted line has quantity zero and must still satisfy *all* constraints."""
    key = row['line_id']
    if row['unit'] != option['unit']:
        check.reject('unit', option['unit'], row['unit'], key)
    if option['unit'] == 'g' and Decimal(option['grams_per_unit']) != 1:
        check.reject('grams_per_unit', 1, option['grams_per_unit'], key)
    if item is not None:
        if item.get('option') != option:
            check.missing.append(issue('option_id', 'Вариант не совпадает с карточкой в снимке.',
                                       'Проверьте форму, коэффициент и источник КБЖУ.', key))
            return
        if item.get('unit') not in UNITS:
            check.missing.append(issue('unit', 'Неизвестна единица порции.', 'Уточните единицу.', key))
            return
        if item['unit'] != option['unit']:
            check.reject('unit', option['unit'], item['unit'], key)
        if item.get('pinned') is not row['pinned']:
            check.reject('pinned', row['pinned'], item.get('pinned'), key)
        missing = [name for name in ('quantity', 'grams') if not _amount(item.get(name))]
        if missing:
            check.missing.extend(issue(name, 'Неизвестно количество или масса в порции.',
                                       'Укажите точное значение до шести знаков.', key) for name in missing)
            return
    quantity = Decimal(item['quantity']) if item is not None else Decimal(0)
    grams = quantity * Decimal(option['grams_per_unit'])
    if item is not None:
        if not quantity:
            check.reject('quantity', 'больше 0', quantity, key)
        if grams != Decimal(item['grams']):
            check.reject('grams', f'{grams:f} г', item['grams'], key)
    low, high, step = (Decimal(row[name]) for name in ('min', 'max', 'step'))
    if not low <= quantity <= high:
        check.reject('quantity', f'от {low} до {high}', quantity, key)
    if not step:
        check.reject('step', 'больше 0', step, key)
    elif (quantity - low) % step:
        check.reject('step', f'шаг {step} от {low}', quantity, key)
    if row['unit'] == 'pcs' and quantity % 1:
        check.reject('quantity', 'целое число штук', quantity, key)
    if row['pinned'] and quantity != Decimal(row['quantity']):
        check.reject('pinned', f"ровно {row['quantity']} {row['unit']}", quantity, key)
    elif row['pinned'] and row['grams'] is not None and grams != Decimal(row['grams']):
        check.reject('grams', f"ровно {row['grams']} г", f'{grams:f}', key)
    return grams


def _proportions(check, masses, initial, ratios, scale_recipe):
    for ratio in ratios:
        if ratio.line_id not in masses or ratio.reference_id not in masses or ratio.line_id == ratio.reference_id:
            check.missing.append(issue('ratio', 'Для пропорции нужны две разные строки состава.',
                                       'Уточните строки, связанные пропорцией.'))
            continue
        mass = masses[ratio.line_id]
        other = masses[ratio.reference_id]
        low, high = Decimal(ratio.minimum) * other, Decimal(ratio.maximum) * other
        if not low <= mass <= high:
            check.reject('ratio', f'от {low:f} до {high:f} г относительно {ratio.reference_id}',
                         f'{mass:f} г', ratio.line_id)
    if scale_recipe:
        anchor = next((key for key, grams in initial.items() if grams), None)
        for key, mass in masses.items():
            if not initial[key]:
                if mass:
                    check.reject('scale_recipe', '0 г', f'{mass:f} г', key)
            elif mass * initial[anchor] != masses[anchor] * initial[key]:
                # Cross products preserve exact ratios, even for recurring decimals.
                check.reject('scale_recipe', f'{masses[anchor]:f} × {initial[key]:f} / {initial[anchor]:f} г',
                             f'{mass:f} г', key)


def _totals(check, labels, request, bounds, reported):
    result = nutrition.portion_totals(labels)
    if result is None:
        check.missing.append(issue('nutrition', 'Не удалось рассчитать КБЖУ всех ингредиентов.',
                                   'Проверьте массы и этикетки.'))
        return
    totals, estimated = result
    check.check_bounds(totals, bounds, request.get('max_calories_kcal'))
    values = nutrition.rounded(totals)
    deviation = {}
    for key in totals:
        deviation[key] = format(Decimal(values[key]) - Decimal(request['targets'][key]), 'f')
        if reported is not None:
            for field_name, expected in (('nutrition', values[key]), ('deviation', deviation[key])):
                actual = reported[field_name][key]
                if Decimal(actual) != Decimal(expected):
                    check.reject(field_name + '.' + key, expected, actual)
    if not check.violations:
        check.values, check.deviation, check.estimated = values, deviation, estimated


def verify_portion(request, catalog, ingredients, *, ratios=(), scale_recipe=False, bounds=None, reported=None):
    """Check actual A1 rows against the original snapshot, optionally checking a reported dish too."""
    check = PortionCheck()
    rows = {r['line_id']: r for r in request['ingredients']}
    options = {o['option_id']: o for o in catalog['options']}
    actual = {item['line_id']: item for item in ingredients}
    if (catalog['input_version'] != request['input_version'] or len(options) != len(catalog['options'])
            or len(rows) != len(request['ingredients']) or len(actual) != len(ingredients)):
        check.missing.append(issue('input_version', 'Версии не совпадают или идентификаторы повторяются.',
                                   'Повторите подбор на актуальном снимке.'))
        return check
    for key in actual.keys() - rows.keys():
        check.missing.append(issue('line_id', 'Строки нет в запросе.', 'Проверьте состав.', key))
    for key in nutrition.NUTRIENTS:
        if not _amount((request.get('targets') or {}).get(key)):
            check.missing.append(issue('targets.' + key, 'Не задана цель.', 'Уточните цель на одну порцию.'))
        if reported is not None:
            if not _amount((reported.get('nutrition') or {}).get(key)):
                check.missing.append(issue(key, 'Нет значения для проверки КБЖУ.',
                                           'Уточните пищевую ценность порции.'))
            delta = (reported.get('deviation') or {}).get(key)
            if not isinstance(delta, str) or not DELTA.fullmatch(delta):
                check.missing.append(issue('deviation.' + key, 'Неизвестно отклонение от цели.',
                                           'Повторите расчёт порции.'))
    masses, initial, labels = {}, {}, []
    with localcontext() as ctx:
        ctx.prec = 48
        for key, row in rows.items():
            option = options.get(row['option_id'])
            issues = ingredient_issues(row, option)
            if issues:
                check.missing.extend(issues)
                continue
            mass = _line(check, row, option, actual.get(key))
            if mass is None:
                continue
            masses[key] = mass
            initial[key] = Decimal(row['quantity']) * Decimal(option['grams_per_unit'])
            if mass:
                labels.append(dict(grams=mass, nutrition=option['nutrition']))
        if check.missing:
            return check
        if not labels:
            check.reject('ingredients', 'масса порции больше 0 г', '0 г')
        _proportions(check, masses, initial, ratios, scale_recipe)
        if not check.violations and not check.missing:
            _totals(check, labels, request, bounds or {}, reported)
    return check
