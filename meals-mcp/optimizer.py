"""Pure preview over an A1 request and its matching catalog snapshot."""
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal

from . import nutrition
from .cp_sat import Ingredient, SCALE, solve_portion
from .verification import AMOUNT, ingredient_issues, issue as _issue, replacement_issues, verify_portion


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
    if not isinstance(value, str) or not AMOUNT.fullmatch(value):
        raise ValueError('Ожидается неотрицательное число в формате A1 с точностью до шести знаков.')
    return int(Decimal(value) * SCALE)


def _text(value):
    return format(Decimal(value) / SCALE, 'f')


def _index(rows, key):
    result = {row[key]: row for row in rows}
    if not result or len(result) != len(rows):
        raise ValueError(f'Нужен непустой список с уникальными {key}.')
    return result


def _ingredient(row, option, issues):
    line_id = row['line_id']
    missing = ingredient_issues(row, option)
    if missing:
        issues.extend(missing)
        return
    if row['unit'] != option['unit']:
        raise ValueError('Единица строки должна совпадать с единицей варианта.')
    label = option['nutrition']
    factor = _micro(option['grams_per_unit'])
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
                value = Decimal(line.initial_grams * line.label['calories_kcal']) / (100 * SCALE**2)
                return _issue('max_calories_kcal', f'Лимит {_text(cap)} ккал, закреплено {value:f} ккал.',
                              'Измените лимит или снимите закрепление.', line.line_id)
    return _issue('ingredients', 'Нет положительной порции, удовлетворяющей всем обязательным условиям.',
                  'Проверьте границы КБЖУ, шаги, закрепления и пропорции.')


def _ingredients(rows, options, quantities):
    ingredients = []
    for line_id, row in rows.items():
        quantity = quantities[line_id]
        if not quantity:
            continue
        option = options[row['option_id']]
        grams = quantity * _micro(option['grams_per_unit']) // SCALE
        # Preserve the input spelling of pins only when the solution actually matches.
        pinned = row['pinned']
        same = pinned and quantity == _micro(row['quantity'])
        ingredients.append(dict(line_id=line_id, unit=row['unit'], pinned=pinned, option=deepcopy(option),
                                quantity=row['quantity'] if same else _text(quantity),
                                grams=row['grams'] if same and row['grams'] is not None else _text(grams)))
    return ingredients


def optimize_meal(request, catalog, *, name=None, ratios=(), scale_recipe=False, bounds=None,
                  tolerances=None, previous_request=None):
    """Solve the supplied composition. Pass the previous trusted request to compare pins across drafts.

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
    if previous_request is not None:
        issues = replacement_issues(previous_request, request, rows)
        if issues:
            return _failure(header, 'missing_data', issues)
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
        if (request.get('targets') or {}).get(key) is None:
            issues.append(_issue('targets.' + key, 'Не задана цель.', 'Уточните цель на одну порцию.'))
    if issues:
        return _failure(header, 'missing_data', issues)

    targets = {key: _micro(request['targets'][key]) for key in nutrition.NUTRIENTS}
    limits, bands = _limits(request, bounds or {}, tolerances or {})
    ratios = tuple(ratios)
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
    if solution.quantities.keys() != rows.keys():
        return _failure(header, 'missing_data', [
            _issue('ingredients', 'Состав решения отличается от запроса.', 'Повторите расчёт.')])
    ingredients = _ingredients(rows, options, solution.quantities)
    checked = verify_portion(request, catalog, ingredients, ratios=ratios, scale_recipe=scale_recipe, bounds=bounds)
    if checked.missing:
        return _failure(header, 'missing_data', checked.missing)
    if checked.violations:
        # A bad candidate proves nothing about the rest of the search space.
        return OptimizationResult(dict(header, status='infeasible', issues=checked.violations), 'rejected')
    dish = dict(name=name or request['meal'], ingredients=ingredients,
                nutrition=checked.values, deviation=checked.deviation)
    return OptimizationResult(dict(header, status='ok', dish=dish), solution.status,
                              tuple(_text(v) for v in solution.objective), checked.estimated)
