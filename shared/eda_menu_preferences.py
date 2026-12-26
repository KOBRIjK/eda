"""Profile checks for one A1 preview. Only the server supplies the facts and rules."""
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from decimal import Decimal

NUTRIENTS = ('calories_kcal', 'protein_g', 'fat_g', 'carbs_g')
GROUPS = ('allergies', 'unwanted', 'preferences')
FoodKey = tuple[str, int]  # food_id, food_revision
AMOUNT = re.compile(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?')


def _amount(value):
    if not isinstance(value, str) or not AMOUNT.fullmatch(value):
        raise ValueError('Проверьте значение КБЖУ.')
    return Decimal(value)


@dataclass(frozen=True)
class Composition:
    """An explicit empty composition is a verified single food. Absence means unknown."""
    parts: tuple[FoodKey, ...] = ()
    aliases: tuple[str, ...] = ()
    complete: bool = True


@dataclass(frozen=True)
class Food:
    name: str
    revision: int
    category_ids: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    products: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Goals:
    """Per-portion goals only. Missing nutrients stay unknown."""
    targets: dict[str, str] = field(default_factory=dict)
    minimum: dict[str, str] = field(default_factory=dict)
    maximum: dict[str, str] = field(default_factory=dict)
    tolerances: dict[str, str] = field(default_factory=dict)
    revision: int = 0

    def __post_init__(self):
        for values in (self.targets, self.minimum, self.maximum, self.tolerances):
            for key, value in values.items():
                if key not in NUTRIENTS:
                    raise ValueError('Неизвестный показатель КБЖУ.')
                _amount(value)

    def for_request(self, request):
        targets = {**self.targets, **request.get('targets', {})}
        maximum = self.maximum.copy()
        limit = request.get('max_calories_kcal')
        if limit is not None:
            maximum['calories_kcal'] = min(limit, maximum.get('calories_kcal', limit), key=_amount)
        return Goals(targets, self.minimum.copy(), maximum, self.tolerances.copy(), self.revision)


@dataclass(frozen=True)
class Profile:
    lists: dict[str, list[str]]
    choices: list[dict]
    foods: dict[str, Food]
    goals: Goals = field(default_factory=Goals)


def normalized(value):
    return ' '.join(unicodedata.normalize('NFC', value).split()).casefold().replace('ё', 'е')


def mentions(values, names):
    text = '\n'.join(normalized(name) for name in names if name)
    return [value for value in values if re.search(r'(?<!\w)' + re.escape(normalized(value)) + r'(?!\w)', text)]


def _matches(profile, food_id, food, names):
    for group in GROUPS:
        for item in profile.choices:
            if item['list_name'] != group:
                continue
            if ((item['kind'] == 'food' and item['id'] == food_id)
                    or (item['kind'] == 'category' and item['id'] in food.category_ids)):
                yield group, item['name']
        for value in mentions(profile.lists[group], names):
            yield group, value


def _issue(field, message, suggestion, line_id=None):
    item = dict(field=field, message=message, suggestion=suggestion)
    if line_id is not None:
        item['line_id'] = line_id
    return item


def _check_food(profile, option, compositions, line, blocked, missing, favorites):
    """Walk known components even in a partial recipe. Never infer contents from a name."""
    def unknown(label):
        missing.append(_issue('composition', f'Не проверен состав «{label}».',
                              'Уточните состав и версию продукта или выберите другой.', line))

    root = option['food_id'], option['food_revision']
    product = option['product_id']
    checked, active = set(), set()

    def visit(key, parent):
        if key in checked:
            return
        food_id, revision = key
        food = profile.foods.get(food_id)
        if not food or food.revision != revision or key in active or len(active) >= 64:
            unknown(parent)
            return
        if key == root and product is not None and food.products.get(product) != option['product_revision']:
            missing.append(_issue('product_id', 'Личная привязка продукта не подтверждена.',
                                  'Обновите карточку и проверьте связь со справочником.', line))
        composition = compositions.get(key)
        names = [food.name, *food.aliases]
        if key == root:
            names.append(option['name'])
        if composition:
            names.extend(composition.aliases)
        for group, value in _matches(profile, food_id, food, names):
            if group == 'preferences':
                favorites.add(value)
            else:
                reason = 'Аллергия' if group == 'allergies' else 'Исключение'
                blocked.append(_issue(group, f'{reason} «{value}», продукт «{food.name}».',
                                      'Выберите вариант без этого продукта.', line))
        if not composition or not composition.complete:
            unknown(food.name)
        if composition:
            active.add(key)
            for part in composition.parts:
                visit(part, food.name)
            active.remove(key)
        checked.add(key)

    visit(root, option['name'])


def _check_limits(goals, dish, blocked, missing):
    for key in NUTRIENTS:
        lower, upper = goals.minimum.get(key), goals.maximum.get(key)
        if lower is not None and upper is not None and Decimal(lower) > Decimal(upper):
            blocked.append(_issue(key, f'Минимум {lower} выше максимума {upper}.',
                                  'Согласуйте обязательные границы КБЖУ.'))
        if dish is None or (lower is None and upper is None):
            continue
        value = dish.get('nutrition', {}).get(key)
        if value is None:
            missing.append(_issue(key, 'Нет значения для проверки границы КБЖУ.',
                                  'Уточните пищевую ценность порции.'))
            continue
        if lower is not None and _amount(value) < Decimal(lower):
            bound = f'не менее {lower}'
        elif upper is not None and _amount(value) > Decimal(upper):
            bound = f'не более {upper}'
        else:
            continue
        blocked.append(_issue(key, f'Для {key} требуется {bound}, получено {value}.',
                              'Измените порцию в допустимых пределах.'))


def _absent(line):
    return (line['quantity'] is not None and Decimal(line['quantity']) == 0
            and (line['pinned'] or Decimal(line['max']) == 0))


def check_menu(profile: Profile | None, catalog, request, compositions: dict[FoodKey, Composition],
               *, dish=None, tags=()):
    """Check a validated A1 request or the actual final dish. No result authorizes a later replacement."""
    lines = request['ingredients'] if dish is None else dish['ingredients']
    blocked, missing, favorites = [], [], set()
    if not lines:
        missing.append(_issue('ingredients', 'Нет состава блюда.', 'Уточните ингредиенты.'))
        return _decision([], missing, set(), None)
    if profile is None:
        for line in lines:
            missing.append(_issue('preferences', 'Правила питания профиля недоступны.',
                                  'Уточните ограничения в разделе «Моё питание».', line['line_id']))
        return _decision([], missing, set(), None)
    goals = profile.goals.for_request(request)
    options = {o['option_id']: o for o in catalog['options']}
    requested = {row['line_id']: row for row in request['ingredients']}
    actual = {row['line_id'] for row in lines}
    if (catalog['input_version'] != request['input_version'] or len(options) != len(catalog['options'])
            or len(requested) != len(request['ingredients']) or len(actual) != len(lines)):
        for line in lines:
            missing.append(_issue('input_version', 'Снимок устарел или содержит повторяющиеся идентификаторы.',
                                  'Повторите подбор на актуальных данных.', line['line_id']))
        return _decision([], missing, set(), goals)
    for key, row in requested.items():
        if key not in actual and (Decimal(row['min']) > 0 or row['pinned'] and not _absent(row)):
            missing.append(_issue('ingredients', 'Обязательная строка отсутствует.', 'Повторите расчёт.', key))
    for line in lines:
        key = line['line_id']
        if dish is None and _absent(line):
            continue
        expected = requested.get(key)
        option = options.get(expected['option_id']) if expected else None
        if not option or (dish is not None and line['option'] != option):
            missing.append(_issue('option_id', 'Не подтверждён вариант ингредиента.',
                                  'Сверьте состав с актуальным справочником.', key))
            continue
        _check_food(profile, option, compositions, key, blocked, missing, favorites)
        if line['grams'] is None:
            missing.append(_issue('grams', 'Неизвестна масса ингредиента.',
                                  'Укажите массу или подтверждённый коэффициент пересчёта.', key))
    favorites.update(mentions(profile.lists['preferences'], tags))
    _check_limits(goals, dish, blocked, missing)
    return _decision(blocked, missing, favorites, goals)


def _decision(blocked, missing, favorites, goals):
    blocked.sort(key=lambda i: i['field'] != 'allergies')
    issues = blocked + missing
    status = 'infeasible' if blocked else 'missing_data' if missing else 'ok'
    return dict(status=status, issues=issues, goals=asdict(goals) if goals is not None else None,
                reason=issues[0]['message'] if issues else 'По проверенным данным исключений не найдено.',
                unchecked=list(dict.fromkeys(i['line_id'] for i in missing if 'line_id' in i)),
                favorites=sorted(favorites) if not issues else [])


def rank_candidates(decisions):
    """Prefer more distinct matches among eligible candidates, retaining input order on ties."""
    eligible = [key for key, decision in decisions.items() if decision['status'] == 'ok']
    eligible.sort(key=lambda key: -len(decisions[key]['favorites']))
    if eligible:
        return dict(status='ok', candidates=eligible, issues=[])
    issues = [issue for d in decisions.values() for issue in d['issues']]
    if not decisions:
        issues.append(_issue('ingredients', 'Нет вариантов для проверки.', 'Добавьте подходящие варианты.'))
    clarify = not decisions or any(d['status'] == 'missing_data' for d in decisions.values())
    return dict(status='missing_data' if clarify else 'infeasible', candidates=[], issues=issues)
