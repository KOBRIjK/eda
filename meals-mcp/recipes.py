"""Profile recipe templates. Quantities are in role units, labels are per 100 g."""
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID, uuid4

from psycopg import sql
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from eda_users import has_users, isolate_table, local_owner, local_role
from meals.nutrition import portion

Text = Annotated[str, Field(min_length=1, max_length=200, pattern=r'\S')]
Amount = Annotated[str, Field(pattern=r'^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?$')]
Unit = Literal['g', 'ml', 'pcs', 'pack']


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Nutrition(Model):
    basis_quantity: Literal['100'] = '100'
    unit: Literal['g'] = 'g'
    calories_kcal: Amount
    protein_g: Amount
    fat_g: Amount
    carbs_g: Amount
    source: str = Field(min_length=1, max_length=2000)
    estimated: bool = Field(strict=True)


class Option(Model):
    """One allowed combination of ingredient, group, state and weighing basis."""
    option_id: Text
    ingredient_id: Text
    group: Text
    name: Text
    state: Text
    weighing_basis: Literal['before_cooking', 'after_cooking', 'as_served']
    food_id: UUID
    food_revision: int = Field(ge=1, strict=True)
    grams_per_unit: Amount
    nutrition: Nutrition


class Ratio(Model):
    """Units of this role per one native unit of the reference role."""
    to: Text
    min: Amount
    max: Amount


class Selection(Model):
    line_id: Text
    option_id: Text
    quantity: Amount
    unit: Unit


class Role(Model):
    line_id: Text
    required: bool = Field(strict=True)
    quantity: Amount
    unit: Unit
    min: Amount
    max: Amount
    step: Amount
    pinned: bool = Field(strict=True)
    ratio: Ratio | None = None
    options: list[Option] = Field(min_length=1, max_length=20, description='Первый вариант — базовый')

    @model_validator(mode='after')
    def check_range(self):
        low, high, step = map(Decimal, (self.min, self.max, self.step))
        if not step or high < low or (high - low) % step:
            raise ValueError(f'{self.line_id}: проверьте границы и шаг')
        if self.unit == 'pcs' and any(v % 1 for v in (low, high, step)):
            raise ValueError(f'{self.line_id}: нужны целые штуки')
        if self.pinned and not self.required:
            raise ValueError(f'{self.line_id}: закреплённая роль обязательна')
        for option in self.options:
            if not Decimal(option.grams_per_unit) or (self.unit == 'g' and option.grams_per_unit != '1'):
                raise ValueError(f'{self.line_id}: нужен коэффициент массы, для граммов ровно 1')
        return self

    def base(self):
        return Selection(line_id=self.line_id, option_id=self.options[0].option_id,
                         quantity=self.quantity, unit=self.unit)

    def select(self, item):
        option = next((o for o in self.options if o.option_id == item.option_id), None)
        if option is None or self.unit != item.unit:
            raise ValueError(f'{self.line_id}: недопустимый вариант, форма или единица')
        amount, low = Decimal(item.quantity), Decimal(self.min)
        if not low <= amount <= Decimal(self.max) or (amount - low) % Decimal(self.step):
            raise ValueError(f'{self.line_id}: нарушены границы или шаг в {self.unit}')
        if self.pinned and (item.option_id != self.options[0].option_id or amount != Decimal(self.quantity)):
            raise ValueError(f'{self.line_id}: закреплены вариант и количество')
        if not amount:
            if self.required:
                raise ValueError(f'{self.line_id}: обязательная роль')
            return None
        grams = amount * Decimal(option.grams_per_unit)
        if grams >= 10**9 or grams != grams.quantize(Decimal('0.000001')):
            raise ValueError(f'{self.line_id}: масса вне диапазона или точности в 6 знаков')
        # A template does not claim a match with a personal product or reserve any lots.
        data = option.model_dump(mode='json', exclude={'group'})
        data.update(unit=self.unit, product_id=None, product_revision=None, lots=[])
        return dict(line_id=self.line_id, quantity=item.quantity, unit=self.unit,
                    grams=format(grams.normalize(), 'f'), pinned=self.pinned, option=data)


class Recipe(Model):
    schema_version: Literal[1] = 1
    name: Text
    protein_source: Text
    side: Text
    cuisine: Text
    dish_type: Text
    method: Text
    taste: Text
    minutes: int = Field(ge=1, le=10080, strict=True)
    instructions: str = Field(min_length=1, max_length=8000)
    roles: list[Role] = Field(min_length=1, max_length=50)

    @model_validator(mode='after')
    def check_base(self):
        names = {r.line_id for r in self.roles}
        options = [o.option_id for r in self.roles for o in r.options]
        if len(names) != len(self.roles) or len(set(options)) != len(options):
            raise ValueError('Повтор line_id или option_id')
        for role in self.roles:
            ratio = role.ratio
            if ratio and (ratio.to not in names or ratio.to == role.line_id
                          or Decimal(ratio.min) > Decimal(ratio.max)):
                raise ValueError(f'{role.line_id}: проверьте ссылку и границы пропорции')
        self.compose(None)
        return self

    def compose(self, items):
        """Check a full selection, including omitted roles. Never fill gaps silently."""
        if items is None:
            items = [r.base() for r in self.roles]
        selected = {i.line_id: i for i in items}
        if len(selected) != len(items) or selected.keys() - {r.line_id for r in self.roles}:
            raise ValueError('Повтор или неизвестная роль')
        lines = []
        for role in self.roles:
            item = selected.get(role.line_id)
            if item is None:
                if role.required:
                    raise ValueError(f'{role.line_id}: пропущена обязательная роль')
                continue
            line = role.select(item)
            if line is None:
                continue
            if role.ratio:
                ratio = role.ratio
                ref = selected.get(ratio.to)
                base = Decimal(ref.quantity) if ref else Decimal(0)
                if not Decimal(ratio.min) * base <= Decimal(item.quantity) <= Decimal(ratio.max) * base:
                    raise ValueError(f'{role.line_id}: нарушена пропорция к {ratio.to}')
            lines.append(line)
        if not lines:
            raise ValueError('Нужен непустой состав')
        return lines


def prepare_schema(c):
    """Admin only. Old profile installations upgrade independently of service startup."""
    with c.cursor(row_factory=tuple_row) as cur:
        cur.execute('ALTER TABLE meals ADD COLUMN IF NOT EXISTS recipe_origin JSONB')
        existing = cur.execute("""SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
            WHERE oid=to_regclass(format('%I.recipe_templates', current_schema()))""").fetchone()
        if existing:
            if has_users(c) and not existing[0]:
                raise PermissionError('Для шаблонов нужна изоляция профилей')
            return
        cur.execute("""CREATE TABLE recipe_templates (
            id TEXT PRIMARY KEY, template JSONB NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        if has_users(c):
            isolate_table(cur, 'recipe_templates', 'id')
            role = local_role(local_owner(c, allow_invited=True))
            cur.execute(sql.SQL('GRANT SELECT, INSERT, UPDATE ON recipe_templates TO {}')
                        .format(sql.Identifier(role)))


def require_storage(c):
    # Older databases may still serve regular meals before the explicit upgrade.
    row = c.execute("""SELECT row_security_active(to_regclass(
        format('%I.recipe_templates', current_schema()))) AS protected""").fetchone()
    if row['protected'] is None:
        raise ValueError('Нужно обновить схему шаблонов рецептов')
    if not row['protected'] and has_users(c):
        raise PermissionError('Для шаблонов нужна изоляция профилей')


def save(c, template, recipe_id, expected_revision):
    require_storage(c)
    if (recipe_id is None) != (expected_revision is None):
        raise ValueError('Для замены нужны recipe_id и expected_revision вместе')
    if recipe_id is None:
        recipe_id = str(uuid4())
        c.execute('INSERT INTO recipe_templates(id, template) VALUES (%s, %s)',
                  (recipe_id, Jsonb(template)))
    else:
        updated = c.execute("""UPDATE recipe_templates SET template=%s, revision=revision+1, updated_at=now()
                               WHERE id=%s AND revision=%s""", (Jsonb(template), recipe_id, expected_revision))
        if not updated.rowcount:
            raise ValueError('Шаблон не найден или версия устарела. Перечитайте get_recipe')
    return read(c, recipe_id)


def read(c, recipe_id):
    require_storage(c)
    row = c.execute('SELECT id, revision, template FROM recipe_templates WHERE id=%s',
                    (recipe_id,)).fetchone()
    if not row:
        raise ValueError('Шаблон не найден')
    return row


def search(c, query, limit, offset):
    require_storage(c)
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError('limit от 1 до 100, offset >= 0')
    term = query.strip().lower()
    # Treat wildcard characters literally. Only page through matching summaries.
    where = """FROM recipe_templates WHERE strpos(lower(concat_ws(chr(10),
        template->>'name', template->>'protein_source', template->>'side', template->>'cuisine',
        template->>'dish_type', template->>'method', template->>'taste')), %s) > 0"""
    total = c.execute('SELECT count(*) AS n ' + where, (term,)).fetchone()['n']
    rows = c.execute("""SELECT id, revision, template - 'roles' - 'instructions' AS summary """
                     + where + ' ORDER BY updated_at DESC, id LIMIT %s OFFSET %s',
                     (term, limit, offset)).fetchall()
    return {'items': rows, 'total': total}


def calculate(c, recipe_id, expected_revision, items):
    row = read(c, recipe_id)
    if row['revision'] != expected_revision:
        raise ValueError('Версия шаблона устарела. Перечитайте get_recipe')
    template = Recipe.model_validate(row['template'])
    lines = template.compose(items)
    ingredients = []
    for line in lines:
        option = line['option']
        note = f"{line['quantity']} {line['unit']} · {option['state']} · {option['weighing_basis']}"
        ingredients.append(dict(name=option['name'], grams=line['grams'], note=note,
                                nutrition=option['nutrition']))
    return dict(name=template.name, recipe=template.instructions, ingredients=ingredients,
                nutrition=portion(ingredients),
                recipe_origin=dict(schema_version=template.schema_version, recipe_id=recipe_id,
                                   revision=expected_revision, input_version=f'{recipe_id}:{expected_revision}',
                                   method=template.method, minutes=template.minutes, ingredients=lines))
