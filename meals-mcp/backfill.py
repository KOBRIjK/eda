"""Explicit, all-or-nothing label import for the local owner's selected meals."""
import argparse
import json
import sys
from decimal import Decimal

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from meals import server
from meals.nutrition import Label, NUTRIENTS, Unmeasured, portion


class Selection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=1)
    totals: tuple[str, str, str, str]


class Plan(BaseModel):
    model_config = ConfigDict(extra='forbid')
    operation_key: str = Field(min_length=1, max_length=300)
    # Exact spellings approved for this import only. Never infer amounts from notes.
    labels: dict[str, Label | Unmeasured]
    meals: dict[str, Selection] = Field(min_length=1, max_length=100)


def run(plan, mode):
    if mode not in ('check', 'apply', 'verify'):
        raise ValueError('Unknown mode')

    def process(c):
        count = estimated = 0
        for mid, expected in plan.meals.items():
            row = server.read_meal(c, mid)
            if mode != 'verify' and (row['revision'] != expected.revision or row.get('nutrition') is not None):
                raise ValueError('Meal version or existing nutrition changed')
            for pos, item in enumerate(row['ingredients']):
                label = plan.labels[item['name']].model_dump()
                if mode == 'verify':
                    if item.get('nutrition') != label:
                        raise ValueError('Label mismatch')
                elif 'nutrition' in item:
                    raise ValueError('Existing label')
                item['nutrition'] = label
                server.Ingredient.model_validate(item)
                if mode == 'apply':
                    updated = c.execute("""UPDATE meal_ingredients SET nutrition=%s
                        WHERE meal_id=%s AND position=%s AND nutrition IS NULL""", (Jsonb(label), mid, pos))
                    if updated.rowcount != 1:
                        raise ValueError('Ingredient changed')
                count += 1
            total = portion(row['ingredients'])
            if total is None or any(Decimal(total[k]) != Decimal(value)
                                    for k, value in zip(NUTRIENTS, expected.totals)):
                raise ValueError('Unexpected portion totals')
            estimated += int(total['estimated'])
            if mode == 'apply':
                updated = c.execute("""UPDATE meals SET nutrition=%s, revision=revision+1, updated_at=now()
                    WHERE id=%s AND revision=%s AND nutrition IS NULL""", (Jsonb(total), mid, expected.revision))
                if updated.rowcount != 1:
                    raise ValueError('Meal changed')
            if mode == 'verify' and (row.get('nutrition') != total or row['revision'] < expected.revision + 1):
                raise ValueError('Saved total mismatch')
        return dict(meals=len(plan.meals), ingredients=count, estimated=estimated)

    if mode == 'apply':
        return server.transaction({'fill_nutrition': plan.model_dump()}, plan.operation_key, process)
    with server.connect(snapshot=True) as c:
        return process(c)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['check', 'apply', 'verify'])
    mode = parser.parse_args().mode
    try:
        plan = Plan.model_validate_json(sys.stdin.buffer.read())
        result = run(plan, mode)
    except Exception as exc:
        # Logs must not contain meal contents, profile IDs or database credentials.
        raise SystemExit(f'Nutrition {mode} failed ({type(exc).__name__}). Check labels, totals and versions.') from None
    print(json.dumps({k: result[k] for k in ('meals', 'ingredients', 'estimated', 'already_applied') if k in result}))


if __name__ == '__main__':
    main()
