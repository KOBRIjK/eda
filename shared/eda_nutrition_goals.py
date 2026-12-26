"""Versioned nutrition and planning settings for the active Eda profile."""
from decimal import Decimal
from typing import Annotated, Generic, TypeVar

from psycopg import sql
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from eda_menu_preferences import Goals
from eda_users import has_users, isolate_table, local_owner, local_role
from meals.verification import AMOUNT

Amount = Annotated[str, Field(pattern=f'^{AMOUNT.pattern}$')]
Rubles = Annotated[str, Field(pattern=r'^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?$')]
Count = Annotated[int, Field(ge=1, le=24)]
Minutes = Annotated[int, Field(ge=0, le=1440)]
T = TypeVar('T')


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Goal(Model, Generic[T]):
    target: T | None = None
    minimum: T | None = None
    maximum: T | None = None

    @model_validator(mode='after')
    def check_range(self):
        if self.minimum is not None and self.maximum is not None and Decimal(self.minimum) > Decimal(self.maximum):
            raise ValueError('Минимум выше максимума')
        return self


class Nutrient(Goal[Amount]):
    tolerance: Amount | None = Field(default=None, description='Допустимое отклонение от цели в тех же единицах')


class Nutrition(Model):
    calories_kcal: Nutrient | None = None
    protein_g: Nutrient | None = None
    fat_g: Nutrient | None = None
    carbs_g: Nutrient | None = None

    @model_validator(mode='after')
    def check_calories(self):
        if self.calories_kcal:
            for value in (self.calories_kcal.target, self.calories_kcal.maximum):
                if value is not None and not Decimal(value):
                    raise ValueError('Цель и максимум калорий должны быть положительными')
        return self


class Budget(Goal[Rubles]):
    period_days: int = Field(ge=1, le=366, description='Длительность периода бюджета в днях')


class MealsPerDay(Goal[Count]):
    pass


class CookingMinutes(Goal[Minutes]):
    pass


class Settings(Model):
    daily: Nutrition | None = None
    portion: Nutrition | None = None
    meals_per_day: MealsPerDay | None = None
    cooking_minutes_per_day: CookingMinutes | None = None
    budget_rub: Budget | None = None

    def payload(self):
        return self.model_dump(exclude_none=True)


def _limits(settings):
    for key, value in settings.items():
        if key in ('daily', 'portion'):
            for nutrient, rule in value.items():
                yield (key, nutrient), rule
        else:
            yield (key,), value


def validate(settings, *, preview=False):
    """A stored target must be consistent. A temporary cap can make it unreachable."""
    for path, rule in _limits(settings):
        if 'tolerance' in rule and 'target' not in rule:
            raise ValueError('.'.join(path) + ' — для допуска нужна цель')
        if not {'target', 'minimum', 'maximum'} & rule.keys():
            raise ValueError('.'.join(path) + ' — укажите цель или обязательную границу')
        if not preview and 'target' in rule:
            target = Decimal(rule['target'])
            if (('minimum' in rule and target < Decimal(rule['minimum']))
                    or ('maximum' in rule and target > Decimal(rule['maximum']))):
                raise ValueError('.'.join(path) + ' — цель вне обязательных границ')
    return settings


def resolve(saved: Settings, overrides: Settings):
    """Overlay only supplied values. A preview cannot relax a saved bound."""
    effective = saved.payload()
    for path, change in _limits(overrides.payload()):
        group = effective
        for key in path:
            group = group.setdefault(key, {})
        if 'period_days' in group and group['period_days'] != change['period_days']:
            if 'minimum' in group or 'maximum' in group:
                raise ValueError('Нельзя перенести обязательные границы бюджета на другой период')
            group.clear()
        for key, choose in (('minimum', max), ('maximum', min)):
            if key in change and key in group:
                change[key] = choose(group[key], change[key], key=Decimal)
        group.update(change)
    return validate(Settings.model_validate(effective).payload(), preview=True)


def prepare_schema(c):
    """The singleton key becomes (user_id, singleton) on owner migration."""
    with c.cursor(row_factory=tuple_row) as cur:
        existing = cur.execute("""SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
            WHERE oid=to_regclass(format('%I.nutrition_goals', current_schema()))""").fetchone()
        if existing:
            if has_users(c) and not existing[0]:
                raise PermissionError('Для целей нужна изоляция профилей')
            cur.execute('REVOKE ALL ON nutrition_goals FROM PUBLIC')
            return
        cur.execute("""CREATE TABLE nutrition_goals (
            singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
            settings JSONB NOT NULL CHECK (jsonb_typeof(settings)='object'),
            revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
            REVOKE ALL ON nutrition_goals FROM PUBLIC""")
        if has_users(c):
            isolate_table(cur, 'nutrition_goals', 'singleton')
            role = local_role(local_owner(c, allow_invited=True))
            cur.execute(sql.SQL("""GRANT SELECT, INSERT (settings), UPDATE (settings, revision, updated_at)
                                  ON nutrition_goals TO {}""").format(sql.Identifier(role)))


def require_storage(c):
    active = c.execute("""SELECT row_security_active(to_regclass(
        format('%I.nutrition_goals', current_schema()))) AS active""").fetchone()['active']
    if active is None:
        raise ValueError('Нужно обновить схему целей питания')
    if not active and has_users(c):
        raise PermissionError('Для целей нужна изоляция профилей')


def read(c, overrides=None):
    require_storage(c)
    row = c.execute('SELECT settings, revision FROM nutrition_goals').fetchone()
    if row is None:
        row = dict(settings={}, revision=0)
    try:
        saved = Settings.model_validate(row['settings'])
        row['settings'] = validate(saved.payload())
    except ValueError:
        raise ValueError('Не удалось проверить сохранённые цели питания') from None
    if overrides is not None:
        row['effective'] = resolve(saved, overrides)
    return row


def read_portion(c):
    """Only explicit per-portion values belong in the A1 solver."""
    row = read(c)
    portion = row['settings'].get('portion', {})

    def values(field):
        return {key: rule[field] for key, rule in portion.items() if field in rule}

    return Goals(targets=values('target'), minimum=values('minimum'), maximum=values('maximum'),
                 tolerances=values('tolerance'), revision=row['revision'])


def replace(c, settings, expected_revision):
    require_storage(c)
    if expected_revision == 0:
        result = c.execute("""INSERT INTO nutrition_goals(settings) VALUES (%s)
                             ON CONFLICT DO NOTHING RETURNING settings, revision""", (Jsonb(settings),))
    else:
        result = c.execute("""UPDATE nutrition_goals SET settings=%s, revision=revision+1, updated_at=now()
                             WHERE revision=%s RETURNING settings, revision""", (Jsonb(settings), expected_revision))
    row = result.fetchone()
    if not row:
        raise ValueError('Версия целей устарела. Перечитайте get_nutrition_goals')
    return row
