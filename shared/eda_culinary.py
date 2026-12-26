"""Culinary vocabulary and versioned decisions, independent of the category tree."""
import csv
from decimal import Decimal
from pathlib import Path

from psycopg import sql

DATA = Path(__file__).with_name('culinary')


def _rows(file):
    with (DATA / file).open(encoding='utf-8', newline='') as source:
        yield from csv.DictReader(source)


def _seed(c):
    # The draft describes forms, never a trusted association with a live food UUID.
    ingredients = list(_rows('ingredients.csv'))
    forms = list(_rows('forms.csv'))
    with c.cursor() as cur:
        cur.executemany('INSERT INTO culinary_groups VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                        [(g['code'], g['name'], g['criteria']) for g in _rows('groups.csv')])
        cur.executemany('INSERT INTO culinary_ingredients VALUES (%s,%s) ON CONFLICT DO NOTHING',
                        [(i['ingredient_id'], i['name']) for i in ingredients])
        cur.executemany("""INSERT INTO culinary_names(ingredient_id,name)
                           VALUES (%s,%s) ON CONFLICT DO NOTHING""",
                        [(i['ingredient_id'], name) for i in ingredients
                         for name in [i['name'], *i['aliases'].split('|')]])
        cur.executemany("""INSERT INTO culinary_forms
                           (form_id,ingredient_id,name,fdc_id,state,weighing_basis,taste,texture,methods)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                        [('fdc-' + f['fdc_id'], f['ingredient_id'], f['name'], f['fdc_id'],
                          f['state'], f['weighing_basis'], f['taste'], f['texture'],
                          f['methods'].split('|')) for f in forms])
        cur.executemany('INSERT INTO culinary_form_groups VALUES (%s,%s) ON CONFLICT DO NOTHING',
                        [('fdc-' + f['fdc_id'], code) for f in forms for code in f['groups'].split('|')])


def install_culinary(c, schema, login):
    """Run inside enable-products, under its locks and transaction."""
    c.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {s}.culinary_groups (
            code text PRIMARY KEY, name text NOT NULL, criteria text NOT NULL
        );
        CREATE TABLE IF NOT EXISTS {s}.culinary_ingredients (
            ingredient_id text PRIMARY KEY, name text NOT NULL
        );
        CREATE TABLE IF NOT EXISTS {s}.culinary_names (
            ingredient_id text NOT NULL REFERENCES {s}.culinary_ingredients,
            name text NOT NULL,
            name_key text GENERATED ALWAYS AS (replace({s}.eda_product_key(name),'ё','е')) STORED,
            PRIMARY KEY (name_key, ingredient_id), CHECK (name_key <> '')
        );
        CREATE TABLE IF NOT EXISTS {s}.culinary_forms (
            form_id text PRIMARY KEY, ingredient_id text NOT NULL REFERENCES {s}.culinary_ingredients,
            name text NOT NULL, fdc_id text UNIQUE,
            state text NOT NULL CHECK (state <> ''),
            weighing_basis text NOT NULL CHECK (weighing_basis IN ('before_cooking','after_cooking','as_served')),
            taste text NOT NULL, texture text NOT NULL,
            methods text[] NOT NULL CHECK (cardinality(methods) > 0)
        );
        CREATE TABLE IF NOT EXISTS {s}.culinary_form_groups (
            form_id text NOT NULL REFERENCES {s}.culinary_forms,
            code text NOT NULL REFERENCES {s}.culinary_groups,
            PRIMARY KEY (form_id, code)
        );

        -- Each decision is an immutable event. NULL user_id designates an owner decision for everyone.
        CREATE TABLE IF NOT EXISTS {s}.culinary_decisions (
            user_id uuid REFERENCES {s}.users(id),
            food_id uuid NOT NULL REFERENCES {s}.catalog_foods,
            food_revision integer NOT NULL CHECK (food_revision > 0),
            form_id text REFERENCES {s}.culinary_forms,
            decision text NOT NULL CHECK (decision IN ('confirmed','rejected','inherit')),
            revision integer NOT NULL CHECK (revision > 0),
            decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK ((decision='inherit') = (form_id IS NULL)),
            CHECK (decision <> 'inherit' OR user_id IS NOT NULL),
            UNIQUE NULLS NOT DISTINCT (user_id, food_id, revision)
        );
        ALTER TABLE {s}.culinary_decisions ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {s}.culinary_decisions FORCE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS read_decisions ON {s}.culinary_decisions;
        DROP POLICY IF EXISTS record_decisions ON {s}.culinary_decisions;
        CREATE POLICY read_decisions ON {s}.culinary_decisions FOR SELECT TO {login}
            USING (EXISTS (SELECT 1 FROM {s}.users u WHERE u.is_active
                AND (user_id IS NULL OR user_id=u.id)));
        CREATE POLICY record_decisions ON {s}.culinary_decisions FOR INSERT TO {login}
            WITH CHECK (EXISTS (SELECT 1 FROM {s}.users u WHERE u.is_active
                AND (user_id=u.id OR (user_id IS NULL AND u.local_owner AND u.is_admin)))
                AND EXISTS (SELECT 1 FROM {s}.catalog_foods f WHERE f.food_id=culinary_decisions.food_id
                            AND f.revision=culinary_decisions.food_revision));
        REVOKE ALL ON {s}.culinary_decisions FROM PUBLIC, {login};
        GRANT SELECT, INSERT (user_id,food_id,food_revision,form_id,decision,revision)
            ON {s}.culinary_decisions TO {login};
    """).format(s=schema, login=login))
    for table in ('culinary_groups', 'culinary_ingredients', 'culinary_names',
                  'culinary_forms', 'culinary_form_groups'):
        c.execute(sql.SQL("""
            REVOKE ALL ON {s}.{table} FROM PUBLIC, {login};
            GRANT SELECT ON {s}.{table} TO {login};
            ALTER TABLE {s}.{table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {s}.{table} FORCE ROW LEVEL SECURITY;
            DROP POLICY IF EXISTS read_vocabulary ON {s}.{table};
            CREATE POLICY read_vocabulary ON {s}.{table} FOR SELECT TO {login}
                USING (EXISTS (SELECT 1 FROM {s}.users WHERE is_active));
        """).format(s=schema, table=sql.Identifier(table), login=login))
    _seed(c)
    c.execute(sql.SQL("""
        CREATE OR REPLACE VIEW {s}.culinary_links WITH (security_invoker=true) AS
        WITH latest AS (
            SELECT DISTINCT ON (user_id, food_id) *
            FROM {s}.culinary_decisions
            WHERE user_id IS NULL OR user_id=NULLIF(current_setting('eda.user_id', true),'')::uuid
            ORDER BY user_id, food_id, revision DESC
        ), links AS (
            SELECT f.food_id, f.revision AS food_revision,
                   coalesce(g.revision,0) AS shared_revision, coalesce(p.revision,0) AS personal_revision,
                   coalesce(g.form_id,d.form_id) AS shared_form_id,
                   CASE WHEN g.food_revision=f.revision THEN g.decision ELSE 'candidate' END AS shared_status,
                   p.form_id AS personal_form_id,
                   CASE WHEN p.food_revision=f.revision THEN p.decision ELSE 'candidate' END AS personal_status
            FROM {s}.catalog_foods f
            LEFT JOIN latest g ON g.food_id=f.food_id AND g.user_id IS NULL
            LEFT JOIN latest p ON p.food_id=f.food_id AND p.user_id IS NOT NULL
            LEFT JOIN {s}.culinary_forms d ON f.source='USDA SR Legacy · FDC ' || d.fdc_id AND f.name=d.name
        )
        SELECT food_id, food_revision, shared_revision, personal_revision, shared_form_id, shared_status,
               personal_form_id IS NOT NULL AS personal,
               coalesce(personal_form_id,shared_form_id) AS form_id,
               CASE WHEN personal_form_id IS NULL THEN shared_status ELSE personal_status END AS status
        FROM links;
        REVOKE ALL ON {s}.culinary_links FROM PUBLIC, {login};
        GRANT SELECT ON {s}.culinary_links TO {login};
    """).format(s=schema, login=login))


def resolve_name(c, name):
    """Resolve the concept only. A single verified food must never break an alias tie."""
    matches = c.execute("""
        SELECT i.ingredient_id, i.name FROM culinary_names n JOIN culinary_ingredients i USING(ingredient_id)
        WHERE n.name_key=replace(eda_product_key(%s),'ё','е') ORDER BY i.ingredient_id
    """, (name,)).fetchall()
    return dict(status='unique' if len(matches) == 1 else 'review', matches=matches)


def decide(c, *, food_id, food_revision, form_id, scope, decision, shared_revision, personal_revision):
    """CAS against both visible decisions. Identity comes only from the bound profile."""
    if scope not in ('personal', 'shared') or decision not in ('confirmed', 'rejected', 'inherit'):
        raise ValueError
    if decision == 'inherit':
        if scope != 'personal' or form_id is not None:
            raise ValueError
    elif not form_id:
        raise ValueError
    c.execute("SET LOCAL lock_timeout = '10s'")
    # Serialise with the existing catalog editor before checking the reviewed snapshot.
    c.execute('SELECT pg_advisory_xact_lock(734216093::bigint)')
    row = c.execute("""
        INSERT INTO culinary_decisions(user_id,food_id,food_revision,form_id,decision,revision)
        SELECT CASE WHEN %s THEN NULL ELSE u.id END, l.food_id, l.food_revision, %s, %s,
               1 + CASE WHEN %s THEN l.shared_revision ELSE l.personal_revision END
        FROM culinary_links l CROSS JOIN users u
        WHERE u.is_active AND l.food_id=%s AND l.food_revision=%s
          AND l.shared_revision=%s AND l.personal_revision=%s
          AND (NOT %s OR (u.local_owner AND u.is_admin))
          AND (%s <> 'inherit' OR l.personal)
        ON CONFLICT DO NOTHING RETURNING revision
    """, (scope == 'shared', form_id, decision, scope == 'shared', food_id, food_revision,
          shared_revision, personal_revision, scope == 'shared', decision)).fetchone()
    if not row:
        raise ValueError


def menu_options(c, *, group, state, method, ingredient_id=None, form_id=None, weighing_basis=None):
    """Confirmed A1 gram options. Bindings and batches are read in the same profile snapshot."""
    rows = c.execute("""
        SELECT l.food_id, l.food_revision, l.personal, l.personal_revision, l.shared_revision,
               cf.form_id, cf.ingredient_id, cf.state, cf.weighing_basis,
               f.name, f.calories_kcal, f.protein_g, f.fat_g, f.carbs_g, f.source,
               p.product_id, p.revision AS product_revision,
               coalesce((SELECT jsonb_agg(jsonb_build_object('stock_id',s.id,'revision',s.revision,
                   'quantity',s.quantity,'unit',s.unit) ORDER BY s.id)
                   FROM stock s WHERE s.user_id=p.user_id AND s.product_id=p.product_id), '[]') AS lots
        FROM culinary_links l JOIN catalog_foods f USING(food_id)
        JOIN culinary_forms cf USING(form_id) JOIN culinary_form_groups g USING(form_id)
        LEFT JOIN products p ON p.food_id=l.food_id AND p.alias_of IS NULL
            AND p.user_id=NULLIF(current_setting('eda.user_id', true),'')::uuid
        WHERE l.status='confirmed' AND g.code=%s AND cf.state=%s
          AND EXISTS (SELECT 1 FROM unnest(cf.methods) m WHERE eda_product_key(m)=eda_product_key(%s))
          AND (%s::text IS NULL OR cf.ingredient_id=%s)
          AND (%s::text IS NULL OR cf.form_id=%s)
          AND (%s::text IS NULL OR cf.weighing_basis=%s)
        ORDER BY f.name_key, f.food_id, p.product_id
    """, (group, state, method, ingredient_id, ingredient_id, form_id, form_id,
          weighing_basis, weighing_basis)).fetchall()
    return [_option(row) for row in rows]


def recipe_cards(c, form_ids, product_id):
    """Resolve the reviewed SR Legacy forms in one profile snapshot. Never infer a personal product."""
    rows = c.execute("""
        SELECT cf.form_id, cf.ingredient_id, cf.state, cf.weighing_basis, cf.methods,
               ARRAY(SELECT g.code FROM culinary_form_groups g WHERE g.form_id=cf.form_id) AS groups,
               f.food_id, f.name, f.calories_kcal, f.protein_g, f.fat_g, f.carbs_g, f.source,
               l.status, l.form_id AS linked_form, l.food_revision, l.personal,
               l.shared_revision, l.personal_revision,
               p.product_id, p.revision AS product_revision, p.grams_per_ml, p.grams_per_pcs
        FROM culinary_forms cf
        LEFT JOIN catalog_foods f ON f.source='USDA SR Legacy · FDC ' || cf.fdc_id AND f.name=cf.name
        LEFT JOIN culinary_links l USING(food_id)
        LEFT JOIN products p ON p.food_id=f.food_id AND p.product_id=%s AND p.alias_of IS NULL
            AND p.user_id=NULLIF(current_setting('eda.user_id', true),'')::uuid
        WHERE cf.form_id=ANY(%s)
    """, (product_id, form_ids)).fetchall()
    return {row['form_id']: row for row in rows}


def _option(row):
    values = {k: format(row[k].normalize(), 'f') for k in ('calories_kcal', 'protein_g', 'fat_g', 'carbs_g')}
    revision = 'p' + str(row['personal_revision']) if row['personal'] else 's' + str(row['shared_revision'])
    food = str(row['food_id'])
    return dict(option_id=f"{row['form_id']}:{food}:{revision}:{row['product_id'] or '-'}",
                ingredient_id=row['ingredient_id'], name=row['name'], state=row['state'],
                weighing_basis=row['weighing_basis'], food_id=food, food_revision=row['food_revision'],
                product_id=row['product_id'], product_revision=row['product_revision'], lots=row['lots'],
                unit='g', grams_per_unit='1',
                nutrition=dict(values, source=row['source'], estimated=False, basis_quantity='100', unit='g'))


class MissingFactor(ValueError):
    """The form is confirmed but cannot be measured in the requested unit."""


def recipe_option(row, role):
    """A match on source and name only identifies a candidate. K1 must confirm this exact form."""
    if not row or not row['food_id']:
        raise ValueError('Нет точной карточки с нужным источником КБЖУ.')
    if row['status'] != 'confirmed':
        if row['status'] == 'rejected':
            raise ValueError('Связь с продуктом отклонена.')
        raise ValueError('Связь с текущей версией карточки не подтверждена.')
    form = row['form_id']
    if (row['linked_form'] != form or role['forms'].get(form) != row['ingredient_id']
            or role['group'] not in row['groups'] or role['method'] not in row['methods']
            or role['state'] != row['state'] or role['weighing_basis'] != row['weighing_basis']):
        raise ValueError('Не подходят форма, группа, способ приготовления или момент взвешивания.')
    # Like T1, recipes never select stock lots. Only an explicit personal product supplies a factor.
    if role['unit'] == 'g':
        return _option(dict(row, product_id=None, product_revision=None, lots=[]))
    unit = role['unit']
    factor = row.get('grams_per_' + unit)
    if not row['product_id'] or factor is None or factor <= 0:
        raise MissingFactor(f'Нет подтверждённой массы в граммах для {unit} у выбранного продукта этой формы.')
    if factor * Decimal(role['max']) >= 10**9:
        raise MissingFactor('Масса выходит за пределы допустимого диапазона.')
    option = _option(dict(row, lots=[]))
    option.update(unit=unit, grams_per_unit=format(factor.normalize(), 'f'),
                  option_id=f"{option['option_id']}:{row['product_revision']}:{unit}")
    return option
