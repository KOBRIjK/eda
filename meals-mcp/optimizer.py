"""Pure preview over an A1 request and its matching catalog snapshot."""
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
import re

from . import nutrition
from .cp_sat import Ingredient, SCALE, solve_portion


@dataclass(frozen=True)
class Ratio:
    """Inclusive bounds on the mass of one line relative to another."""
    line_id: str
    reference_id: str
    minimum: str
    maximum: str


@dataclass(frozen=True)
class OptimizationResult:
    response: dict  # v1 wire format, without solver-specific fields
    search_status: str
    objective: tuple[str, str] | None = None
    estimated: bool | None = None


def _micro(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?', value):
        raise ValueError('Ожидается неотрицательное число в формате A1 с точностью до шести знаков.')
    return int(Decimal(value) * SCALE)


def _text(value):
    return format(Decimal(value) / SCALE, 'f')


def _issue(field, message, suggestion, line_id=None):
    issue = dict(field=field, message=message, suggestion=suggestion)
    if line_id is not None:
        issue['line_id'] = line_id
    return issue


def _index(rows, key):
    result = {row[key]: row for row in rows}
    if not result or len(result) != len(rows):
        raise ValueError(f'Нужен непустой список с уникальными {key}.')
    return result


def _ingredient(row, option, issues):
    line_id = row['line_id']
    start = len(issues)
    if option is None:
        issues.append(_issue('option_id', 'Вариант отсутствует в снимке.',
                             'Выберите проверенную карточку ингредиента.', line_id))
        return
    if row['unit'] != option['unit'] or row['unit'] not in ('g', 'ml', 'pcs', 'pack'):
        raise ValueError('Единица строки должна совпадать с единицей варианта.')
    if not option.get('state') or not option.get('weighing_basis'):
        issues.append(_issue('option_id', 'Неизвестны форма продукта или основание взвешивания.',
                             'Уточните состояние съедобной части при взвешивании.', line_id))
    for field in ('quantity', 'min', 'max', 'step'):
        if row.get(field) is None:
            issues.append(_issue(field, 'Недостаточно данных о количестве.',
                                 'Уточните исходную порцию, границы и шаг изменения.', line_id))
    factor = option.get('grams_per_unit')
    if factor is None:
        issues.append(_issue('grams', 'Неизвестна масса съедобной части на единицу.',
                             'Уточните массу единицы в граммах для выбранной формы продукта.', line_id))
    label = option.get('nutrition') or {}
    if label.get('basis_quantity') != '100' or label.get('unit') != 'g':
        issues.append(_issue('nutrition', 'Нет этикетки на 100 г.',
                             'Выберите карточку с КБЖУ на 100 г в указанном состоянии.', line_id))
    if not (label.get('source') or '').strip():
        issues.append(_issue('nutrition.source', 'Неизвестен источник КБЖУ.',
                             'Укажите источник пищевой ценности.', line_id))
    if not isinstance(label.get('estimated'), bool):
        issues.append(_issue('nutrition.estimated', 'Неизвестна точность КБЖУ.',
                             'Уточните, являются ли значения оценочными.', line_id))
    for key in nutrition.NUTRIENTS:
        if label.get(key) is None:
            issues.append(_issue('nutrition.' + key, 'Не хватает показателя КБЖУ.',
                                 'Уточните значение на 100 г по этикетке.', line_id))
    if len(issues) != start:
        return
    factor = _micro(factor)
    step = _micro(row['step'])
    if step == 0 or factor == 0 or (row['unit'] == 'g' and factor != SCALE):
        raise ValueError('Шаг и масса единицы должны быть положительными. Для граммов коэффициент равен 1.')
    line = Ingredient(line_id=line_id, minimum=_micro(row['min']), maximum=_micro(row['max']),
                      step=step, initial=_micro(row['quantity']), pinned=row['pinned'],
                      whole=row['unit'] == 'pcs', grams_per_unit=factor,
                      label={key: _micro(label[key]) for key in nutrition.NUTRIENTS})
    if line.initial * factor % SCALE or (row['grams'] is not None and _micro(row['grams']) != line.initial_grams):
        raise ValueError('Масса не соответствует количеству и коэффициенту выбранного варианта.')
    if max(line.maximum_grams, line.initial_grams) >= 10**9 * SCALE:
        raise ValueError('Масса ингредиента выходит за диапазон формата A1.')
    return line


def _failure(header, status, issues):
    return OptimizationResult(dict(header, status=status, issues=issues), status)


def _limits(request, bounds, tolerances):
    limits = {}
    for key, pair in bounds.items():
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError('Для границ показателя задайте пару (минимум, максимум).')
        limits[key] = tuple(None if v is None else _micro(v) for v in pair)
    bands = {key: _micro(v) for key, v in tolerances.items()}
    if (limits.keys() | bands.keys()) - set(nutrition.NUTRIENTS):
        raise ValueError('Неизвестный показатель в границах или допусках КБЖУ.')
    if request['max_calories_kcal'] is not None:
        low, cap = limits.get('calories_kcal', (None, None))
        maximum = _micro(request['max_calories_kcal'])
        limits['calories_kcal'] = (low, maximum if cap is None else min(maximum, cap))
    return limits, bands


def _conflict(lines, cap):
    if cap is not None:
        for line in lines:
            if line.pinned and line.initial_grams * line.label['calories_kcal'] > cap * 100 * SCALE:
                return _issue('max_calories_kcal', 'Закреплённая позиция уже превышает лимит калорий.',
                              'Измените лимит или снимите закрепление.', line.line_id)
    return _issue('ingredients', 'Нет положительной порции, удовлетворяющей всем обязательным условиям.',
                  'Проверьте границы КБЖУ, шаги, закрепления и пропорции.')


def _dish(name, rows, options, solution, targets):
    ingredients = []
    labels = []
    for line_id, row in rows.items():
        quantity = solution.quantities[line_id]
        if not quantity:
            continue
        option = options[row['option_id']]
        grams = quantity * _micro(option['grams_per_unit']) // SCALE
        pinned = row['pinned']
        item = dict(line_id=line_id, unit=row['unit'], pinned=pinned, option=deepcopy(option),
                    quantity=row['quantity'] if pinned else _text(quantity),
                    grams=row['grams'] if pinned and row['grams'] is not None else _text(grams))
        ingredients.append(item)
        labels.append(dict(grams=item['grams'], nutrition=option['nutrition']))
    totals = nutrition.portion(labels)
    values = {key: totals[key] for key in nutrition.NUTRIENTS}
    deviation = {key: format(Decimal(value) - Decimal(targets[key]), 'f') for key, value in values.items()}
    return dict(name=name, ingredients=ingredients, nutrition=values, deviation=deviation), totals['estimated']


def optimize_meal(request, catalog, *, name=None, ratios=(), scale_recipe=False, bounds=None, tolerances=None):
    """Solve the supplied composition only. The caller owns profile and replacement history.

    bounds maps nutrient keys to hard (minimum, maximum) pairs. tolerances are
    symmetric soft bands. Both use decimal strings in the nutrient's own unit.
    """
    header = {key: request[key] for key in ('schema_version', 'input_version', 'request_id')}
    if header['schema_version'] != 1 or catalog['schema_version'] != 1:
        raise ValueError('Поддерживается только версия 1 формата подбора.')
    if header['input_version'] != catalog['input_version']:
        return _failure(header, 'missing_data', [
            _issue('input_version', 'Версия запроса отличается от версии каталога.',
                   'Обновите снимок и повторите подбор.')])
    rows = _index(request['ingredients'], 'line_id')
    options = _index(catalog['options'], 'option_id')
    if request['operation'] == 'replace':
        replaced = rows.get(request['replace_line_id'])
        if replaced is None or replaced['pinned']:
            raise ValueError('Для замены выберите незакреплённую строку состава.')
    issues = []
    lines = []
    for row in rows.values():
        line = _ingredient(row, options.get(row['option_id']), issues)
        if line is not None:
            lines.append(line)
    for key in nutrition.NUTRIENTS:
        if request['targets'].get(key) is None:
            issues.append(_issue('targets.' + key, 'Не задана цель.', 'Уточните цель на одну порцию.'))
    if issues:
        return _failure(header, 'missing_data', issues)

    targets = {key: _micro(request['targets'][key]) for key in nutrition.NUTRIENTS}
    limits, bands = _limits(request, bounds or {}, tolerances or {})
    relations = []
    for ratio in ratios:
        if ratio.line_id not in rows or ratio.reference_id not in rows or ratio.line_id == ratio.reference_id:
            raise ValueError('В пропорции нужны две разные строки состава.')
        relations.append((ratio.line_id, ratio.reference_id, _micro(ratio.minimum), _micro(ratio.maximum)))
    budget = request['time_limit_ms']
    if type(budget) is not int or budget <= 0:
        raise ValueError('Лимит поиска должен быть положительным целым числом миллисекунд.')
    solution = solve_portion(lines, targets, limits, bands, relations, scale_recipe, budget)
    if solution.status == 'timeout':
        return _failure(header, 'timeout', [
            _issue('time_limit_ms', 'За отведённое время порция не найдена. Совместимость условий неизвестна.',
                   'Увеличьте лимит времени или сузьте диапазоны количеств.')])
    if solution.status == 'infeasible':
        _, cap = limits.get('calories_kcal', (None, None))
        return _failure(header, 'infeasible', [_conflict(lines, cap)])
    dish, estimated = _dish(name or request['meal'], rows, options, solution, request['targets'])
    return OptimizationResult(dict(header, status='ok', dish=dish), solution.status,
                              tuple(_text(v) for v in solution.objective), estimated)
