"""One curated catalog. Receipt and recipe names remain private to each profile."""
import csv
from pathlib import Path

from psycopg import sql

from eda_culinary import install_culinary
from eda_invites import access_role
from eda_users import local_owner


def seed_catalog(c):
    """Only on first installation. Never reset owner edits on subsequent upgrades."""
    categories = {}
    with Path(__file__).with_name('foods.csv').open(encoding='utf-8', newline='') as source:
        for row in csv.DictReader(source):
            path = ()
            for name in row['category'].split('/'):
                parent = categories.get(path)
                path += (name,)
                if path not in categories:
                    categories[path] = c.execute(
                        'INSERT INTO food_categories(name, parent_id) VALUES (%s,%s) RETURNING category_id',
                        (name, parent)).fetchone()[0]
            c.execute("""INSERT INTO catalog_foods
                         (category_id,name,calories_kcal,protein_g,fat_g,carbs_g,source)
                         VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                      (categories[path], row['name'], row['calories_kcal'], row['protein_g'],
                       row['fat_g'], row['carbs_g'], 'USDA SR Legacy · FDC ' + row['fdc_id']))


def install_catalog(c, schema, login):
    first_install = not c.execute("""SELECT to_regclass(
        format('%I.catalog_foods', current_schema()))""").fetchone()[0]
    c.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {s}.food_categories (
            category_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            parent_id uuid REFERENCES {s}.food_categories,
            name text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
            name_key text GENERATED ALWAYS AS ({s}.eda_product_key(name)) STORED,
            revision integer NOT NULL DEFAULT 1,
            UNIQUE NULLS NOT DISTINCT (parent_id, name_key),
            CHECK (name_key <> '' AND parent_id IS DISTINCT FROM category_id)
        );
        CREATE OR REPLACE FUNCTION {s}.eda_check_category() RETURNS trigger
            LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $body$
        BEGIN
            PERFORM pg_advisory_xact_lock(734216093::bigint);
            IF EXISTS (
                WITH RECURSIVE parents(id) AS (
                    SELECT NEW.parent_id UNION
                    SELECT c.parent_id FROM {s}.food_categories c JOIN parents p ON c.category_id=p.id
                )
                SELECT 1 FROM parents WHERE id=NEW.category_id
            ) THEN
                RAISE EXCEPTION 'Category cycle' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END;
        $body$;
        CREATE OR REPLACE TRIGGER check_category AFTER INSERT OR UPDATE OF parent_id ON {s}.food_categories
            FOR EACH ROW EXECUTE FUNCTION {s}.eda_check_category();
        CREATE TABLE IF NOT EXISTS {s}.catalog_foods (
            food_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            category_id uuid NOT NULL REFERENCES {s}.food_categories,
            name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
            name_key text GENERATED ALWAYS AS ({s}.eda_product_key(name)) STORED UNIQUE,
            calories_kcal numeric(10,6) NOT NULL CHECK (calories_kcal BETWEEN 0 AND 1000),
            protein_g numeric(10,6) NOT NULL CHECK (protein_g BETWEEN 0 AND 100),
            fat_g numeric(10,6) NOT NULL CHECK (fat_g BETWEEN 0 AND 100),
            carbs_g numeric(10,6) NOT NULL CHECK (carbs_g BETWEEN 0 AND 100),
            source text NOT NULL CHECK (length(source) <= 200 AND {s}.eda_product_key(source) <> ''),
            revision integer NOT NULL DEFAULT 1,
            CHECK (name_key <> '')
        );
        CREATE INDEX IF NOT EXISTS catalog_by_category ON {s}.catalog_foods(category_id);
        ALTER TABLE {s}.products ADD COLUMN IF NOT EXISTS food_id uuid REFERENCES {s}.catalog_foods;
        GRANT UPDATE (food_id) ON {s}.products TO {login};
        CREATE INDEX IF NOT EXISTS products_by_food ON {s}.products(user_id, food_id);
        REVOKE ALL ON {s}.food_categories, {s}.catalog_foods FROM PUBLIC, {login};
        GRANT SELECT (local_owner, is_admin) ON {s}.users TO {login};
        GRANT SELECT, INSERT (name, parent_id), UPDATE (name, parent_id, revision)
            ON {s}.food_categories TO {login};
        GRANT SELECT, INSERT (name, category_id, calories_kcal, protein_g, fat_g, carbs_g, source),
            UPDATE (name, category_id, calories_kcal, protein_g, fat_g, carbs_g, source, revision)
            ON {s}.catalog_foods TO {login};
    """).format(s=schema, login=login))
    for table in ('food_categories', 'catalog_foods'):
        c.execute(sql.SQL("""
            ALTER TABLE {s}.{table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {s}.{table} FORCE ROW LEVEL SECURITY;
            DROP POLICY IF EXISTS catalog_read ON {s}.{table};
            DROP POLICY IF EXISTS catalog_manage ON {s}.{table};
            CREATE POLICY catalog_read ON {s}.{table} FOR SELECT TO {login}
                USING (EXISTS (SELECT 1 FROM {s}.users WHERE is_active));
            CREATE POLICY catalog_manage ON {s}.{table} TO {login}
                USING (EXISTS (SELECT 1 FROM {s}.users WHERE is_active AND local_owner AND is_admin));
        """).format(s=schema, table=sql.Identifier(table), login=login))
    if first_install:
        seed_catalog(c)


def enable_diet_catalog(c, role):
    """Whichever feature is installed last connects the two optional schemas."""
    if not c.execute("""SELECT to_regclass(format('%I.eda_food_preferences', current_schema())) IS NOT NULL
                           AND to_regclass(format('%I.catalog_foods', current_schema())) IS NOT NULL""").fetchone()[0]:
        return
    schema = sql.Identifier(c.execute('SELECT current_schema()').fetchone()[0])
    c.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {s}.eda_food_choices (
            user_id uuid NOT NULL REFERENCES {s}.eda_food_preferences(user_id)
                DEFAULT NULLIF(current_setting('eda.user_id', true),'')::uuid,
            list_name text NOT NULL CHECK (list_name IN ('allergies', 'preferences', 'unwanted')),
            food_id uuid REFERENCES {s}.catalog_foods,
            category_id uuid REFERENCES {s}.food_categories,
            CHECK (num_nonnulls(food_id, category_id) = 1),
            UNIQUE (user_id, food_id),
            UNIQUE (user_id, category_id)
        );
        ALTER TABLE {s}.eda_food_choices ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {s}.eda_food_choices FORCE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS own_food_choices ON {s}.eda_food_choices;
        CREATE POLICY own_food_choices ON {s}.eda_food_choices TO {login}
            USING (user_id = (SELECT id FROM {s}.users WHERE is_active))
            WITH CHECK (user_id = (SELECT id FROM {s}.users WHERE is_active));
        REVOKE ALL ON {s}.eda_food_choices FROM PUBLIC, {login};
        GRANT SELECT, INSERT (list_name, food_id, category_id), DELETE
            ON {s}.eda_food_choices TO {login}
    """).format(s=schema, login=sql.Identifier(role)))


def diet_lists(c, *, for_mcp):
    """Read only the active profile. A missing row and withheld consent look identical."""
    if not c.execute("""SELECT row_security_active(to_regclass(
            format('%I.eda_food_preferences', current_schema()))) AS ready""").fetchone()['ready']:
        return None
    return c.execute("""
        SELECT allergies, preferences, unwanted FROM eda_food_preferences
        WHERE (NOT %s OR share_mcp) AND user_id = current_setting('eda.user_id')::uuid
    """, (for_mcp,)).fetchone()


def diet_catalog_available(c):
    return c.execute("""SELECT row_security_active(to_regclass(
        format('%I.eda_food_choices', current_schema()))) AS ready""").fetchone()['ready']


def diet_choices(c):
    """Resolve current public names without exposing the profile ID or private aliases."""
    return c.execute("""
        WITH RECURSIVE tree AS (
            SELECT category_id, name, name AS path FROM food_categories WHERE parent_id IS NULL
            UNION ALL
            SELECT ch.category_id, ch.name, tree.path || ' › ' || ch.name
            FROM food_categories ch JOIN tree ON ch.parent_id=tree.category_id
        )
        SELECT d.list_name, CASE WHEN d.food_id IS NULL THEN 'category' ELSE 'food' END AS kind,
               coalesce(d.food_id, d.category_id)::text AS id, coalesce(f.name, t.name) AS name, t.path
        FROM eda_food_choices d LEFT JOIN catalog_foods f ON f.food_id=d.food_id
        JOIN tree t ON t.category_id=coalesce(d.category_id, f.category_id)
        WHERE d.user_id=current_setting('eda.user_id')::uuid
        ORDER BY kind, t.path, f.name
    """).fetchall()


def enable_products(c, role):
    if access_role(c, role) != (True,):
        raise RuntimeError('Expected the restricted access login')
    local_owner(c, allow_invited=True)
    if not c.execute("""SELECT to_regprocedure(
            format('%I.eda_admit_data(text,text,text)', current_schema()))""").fetchone()[0]:
        raise RuntimeError('Enable data access first')
    schema = sql.Identifier(c.execute('SELECT current_schema()').fetchone()[0])
    c.execute(sql.SQL("""
        SET LOCAL lock_timeout = '30s';
        SELECT pg_advisory_xact_lock(734216089::bigint);
        SELECT pg_advisory_xact_lock(734216090::bigint);
        LOCK TABLE {s}.stock, {s}.meal_ingredients IN ACCESS EXCLUSIVE MODE;
        CREATE OR REPLACE FUNCTION {s}.eda_product_key(text) RETURNS text
            LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE SET search_path = pg_catalog, pg_temp
            AS $$ SELECT lower(btrim(regexp_replace($1, '[[:space:]]+', ' ', 'g'))) $$;
        CREATE TABLE IF NOT EXISTS {s}.products (
            user_id uuid NOT NULL REFERENCES {s}.users(id)
                DEFAULT NULLIF(current_setting('eda.user_id', true),'')::uuid,
            product_id text NOT NULL DEFAULT gen_random_uuid()::text,
            name text NOT NULL,
            name_key text GENERATED ALWAYS AS ({s}.eda_product_key(name)) STORED,
            alias_of text,
            grams_per_ml numeric(16,6) CHECK (grams_per_ml > 0 AND grams_per_ml <= 1000000000),
            grams_per_pcs numeric(16,6) CHECK (grams_per_pcs > 0 AND grams_per_pcs <= 1000000000),
            grams_per_pack numeric(16,6) CHECK (grams_per_pack > 0 AND grams_per_pack <= 1000000000),
            revision integer NOT NULL DEFAULT 1,
            PRIMARY KEY (user_id, product_id), UNIQUE (user_id, name_key),
            CHECK (name_key <> '' AND alias_of IS DISTINCT FROM product_id),
            FOREIGN KEY (user_id, alias_of) REFERENCES {s}.products(user_id, product_id)
        );
        ALTER TABLE {s}.products ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {s}.products FORCE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS own_rows ON {s}.products;
        CREATE POLICY own_rows ON {s}.products TO {login}
            USING (user_id = (SELECT id FROM {s}.users WHERE is_active))
            WITH CHECK (user_id = (SELECT id FROM {s}.users WHERE is_active));
        REVOKE ALL ON {s}.products FROM PUBLIC, {login};
        GRANT SELECT, INSERT (name), UPDATE (alias_of, grams_per_ml, grams_per_pcs,
            grams_per_pack, revision) ON {s}.products TO {login};

        INSERT INTO {s}.products(user_id, name)
        SELECT user_id, min(btrim(name)) FROM (
            SELECT user_id, name FROM {s}.stock
            UNION ALL SELECT user_id, name FROM {s}.meal_ingredients
        ) names GROUP BY user_id, {s}.eda_product_key(name)
        ON CONFLICT (user_id, name_key) DO NOTHING;

        -- The two local writers cannot read each other's tables. Resolve only
        -- the inserted row's spelling, under its own profile, with no public RPC.
        CREATE OR REPLACE FUNCTION {s}.eda_bind_product() RETURNS trigger
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
        DECLARE
            normalized text := {s}.eda_product_key(NEW.name);
        BEGIN
            IF NEW.user_id IS NULL OR NEW.user_id IS DISTINCT FROM
                    NULLIF(current_setting('eda.user_id', true), '')::uuid THEN
                RAISE EXCEPTION 'Missing product profile';
            END IF;
            SELECT coalesce(alias_of, product_id) INTO NEW.product_id
                FROM {s}.products WHERE user_id=NEW.user_id AND name_key=normalized;
            IF NOT FOUND THEN
                PERFORM pg_advisory_xact_lock(734216092::bigint);
                INSERT INTO {s}.products(user_id, name) VALUES (NEW.user_id, btrim(NEW.name))
                    ON CONFLICT (user_id, name_key) DO NOTHING;
                SELECT coalesce(alias_of, product_id) INTO STRICT NEW.product_id
                    FROM {s}.products WHERE user_id=NEW.user_id AND name_key=normalized;
            END IF;
            RETURN NEW;
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_bind_product() FROM PUBLIC;
    """).format(s=schema, login=sql.Identifier(role)))
    install_catalog(c, schema, sql.Identifier(role))
    install_culinary(c, schema, sql.Identifier(role))
    enable_diet_catalog(c, role)
    for table in ('stock', 'meal_ingredients'):
        fk = table + '_profile_product_fkey'
        c.execute(sql.SQL("""
            ALTER TABLE {s}.{table} ADD COLUMN IF NOT EXISTS product_id text;
            UPDATE {s}.{table} t SET product_id=coalesce(p.alias_of, p.product_id)
                FROM {s}.products p WHERE t.product_id IS NULL AND p.user_id=t.user_id
                    AND p.name_key={s}.eda_product_key(t.name);
            ALTER TABLE {s}.{table} ALTER COLUMN product_id SET NOT NULL;
            CREATE OR REPLACE TRIGGER bind_product BEFORE INSERT ON {s}.{table}
                FOR EACH ROW EXECUTE FUNCTION {s}.eda_bind_product();
            GRANT UPDATE (product_id) ON {s}.{table} TO {login};
        """).format(s=schema, table=sql.Identifier(table), login=sql.Identifier(role)))
        if not c.execute("""SELECT 1 FROM pg_constraint WHERE conrelid=to_regclass(
                format('%%I.%%I', current_schema(), %s::text)) AND conname=%s""", (table, fk)).fetchone():
            c.execute(sql.SQL("""
                ALTER TABLE {s}.{table} ADD CONSTRAINT {fk} FOREIGN KEY (user_id, product_id)
                    REFERENCES {s}.products(user_id, product_id)
            """).format(s=schema, table=sql.Identifier(table), fk=sql.Identifier(fk)))
