"""Install the per-profile product directory explicitly, including existing names."""
from psycopg import sql

from eda_invites import access_role
from eda_users import local_owner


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
