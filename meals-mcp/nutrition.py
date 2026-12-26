"""Per-ingredient labels and deterministic totals for one saved portion."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

NUTRIENTS = ('calories_kcal', 'protein_g', 'fat_g', 'carbs_g')


def amount(value):
    if value is None:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError('Некорректное значение КБЖУ') from None
    if not number.is_finite() or not 0 <= number <= 10**9 or number.as_tuple().exponent < -6:
        raise ValueError('КБЖУ от 0 до 1 млрд, не более 6 знаков после запятой')
    return format(number, 'f') if number else '0'


class MealNutrition(BaseModel):
    calories_kcal: str | None = None
    protein_g: str | None = None
    fat_g: str | None = None
    carbs_g: str | None = None
    source: str = Field(default='', max_length=2000, description='Источник КБЖУ на порцию')

    @field_validator(*NUTRIENTS)
    @classmethod
    def validate_amount(cls, value):
        return amount(value)

    @model_validator(mode='after')
    def check_values(self):
        # Older requests with a partial total must reach the operation replay check.
        # New writes require all four fields after ingredient resolution.
        if all(getattr(self, key) is None for key in NUTRIENTS):
            raise ValueError('Укажите все четыре показателя КБЖУ')
        return self


class Label(MealNutrition):
    """The basis and the amount used must be in the same unit."""
    model_config = ConfigDict(extra='forbid')
    basis_quantity: str = Field(default='100', description='На сколько единиц даны КБЖУ')
    unit: Literal['g', 'ml', 'pcs'] = 'g'
    quantity: str | None = Field(default=None, description='Только для мл и штук. Для граммов используй grams')
    source: str = Field(min_length=1, max_length=2000, description='Этикетка или справочник')
    estimated: bool = False

    @field_validator('basis_quantity', 'quantity')
    @classmethod
    def positive(cls, value):
        value = amount(value)
        if value == '0':
            raise ValueError('Количество должно быть положительным')
        return value

    @model_validator(mode='after')
    def validate_basis(self):
        if not self.source.strip() or any(getattr(self, key) is None for key in NUTRIENTS):
            raise ValueError('Для ингредиента нужны источник и все четыре показателя')
        if (self.unit == 'g') != (self.quantity is None):
            raise ValueError('Для мл и штук укажите количество, для граммов только grams')
        return self


class Unmeasured(BaseModel):
    model_config = ConfigDict(extra='forbid')
    exclude_reason: str = Field(min_length=1, max_length=200, pattern=r'\S',
                                description='Явное исключение добавки без веса, например специи по вкусу')


def portion_totals(ingredients):
    """Unrounded Decimal values and estimate flag, or None for an incomplete sum."""
    totals = dict.fromkeys(NUTRIENTS, Decimal(0))
    estimated = False
    counted = False
    with localcontext() as ctx:
        ctx.prec = 48
        for item in ingredients:
            label = item.get('nutrition')
            if not label:
                return None
            if 'exclude_reason' in label:
                estimated = True
                continue
            quantity = item['grams'] if label['unit'] == 'g' else label['quantity']
            if quantity is None:
                if any(Decimal(label[k]) != 0 for k in NUTRIENTS):
                    return None
                continue
            counted = True
            estimated |= label['estimated']
            for key in NUTRIENTS:
                totals[key] += Decimal(label[key]) * Decimal(quantity) / Decimal(label['basis_quantity'])
        if not counted:
            return None
    return totals, estimated


def rounded(totals):
    with localcontext() as ctx:
        ctx.prec = 48
        return {k: format(v.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP), 'f')
                for k, v in totals.items()}


def portion(ingredients):
    """Never turn an incomplete sum into nutrition for the entire meal."""
    result = portion_totals(ingredients)
    if result is None:
        return None
    return describe_portion(*result)


def describe_portion(totals, estimated):
    return dict(rounded(totals), method='ingredients', estimated=estimated, source='По ингредиентам')


def _single(labels):
    """Repeated lots with identical per-gram values are not ambiguous."""
    if not labels:
        return None
    rates = {tuple(Decimal(v[k]) / Decimal(v['basis_quantity']) for k in NUTRIENTS) for v in labels}
    return labels[0] if len(rates) == 1 else None


def resolve(c, ingredients, meal_id):
    """Resolve missing labels within this profile only, before replacing the old ingredients."""
    names = {i['name'] for i in ingredients if not i.get('nutrition')}
    if not names:
        return
    original, previous, stock = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in c.execute("""SELECT meal_id, name, note, nutrition FROM meal_ingredients
                            WHERE name=ANY(%s) AND nutrition IS NOT NULL ORDER BY meal_id, position""",
                         (list(names),)):
        key = (row['name'], row['note'])
        label = row['nutrition']
        if row['meal_id'] == meal_id:
            original[key].append(label)
        if label.get('unit') == 'g':
            previous[key].append(label)
    if c.execute("SELECT to_regclass(format('%I.stock', current_schema())) AS name").fetchone()['name']:
        rows = c.execute("""SELECT name, nutrition FROM stock WHERE name=ANY(%s)
                            AND nutrition IS NOT NULL AND COALESCE(nutrition->>'unit', unit)='g'
                            ORDER BY id""", (list(names),))
        for row in rows:
            if row['nutrition']:
                try:
                    stock[row['name']].append(Label.model_validate(row['nutrition']).model_dump())
                except ValueError:
                    # A partial or invalid label cannot stand in for all four values.
                    continue
    for item in ingredients:
        if item.get('nutrition'):
            continue
        key = (item['name'], item['note'])
        same = original[key]
        label = None
        if same and all(v == same[0] for v in same):
            if same[0].get('unit') == 'g' or item['grams'] is None:
                label = same[0]
        if label is None and item['grams'] is not None:
            label = _single(stock[item['name']] or previous[key])
        if label:
            item['nutrition'] = label
