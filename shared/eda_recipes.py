"""Administrator setup and login checks for the isolated recipe corpus."""
import hashlib
import os

import psycopg
from psycopg import sql

from eda_mcp_roles import SAFE_ROLE, SERVICES, ensure_login

SCHEMA = 'recipe_corpus'


def login(schema):
    # PostgreSQL roles are cluster-wide, including for disposable test schemas.
    suffix = '' if schema == SCHEMA else '_' + hashlib.sha256(schema.encode()).hexdigest()[:24]
    return 'eda_recipe_import' + suffix


def check_login(c, schema):
    c.execute(sql.SQL('SET LOCAL search_path TO {}, pg_temp').format(sql.Identifier(schema)))
    # Check the authenticated login, including unexpected grants outside the corpus.
    actual, user, safe = c.execute(f"""
        SELECT current_schema(), session_user, current_user=session_user AND {SAFE_ROLE}
            AND NOT EXISTS (
                SELECT 1 FROM pg_class t JOIN pg_namespace n ON n.oid=t.relnamespace
                WHERE n.nspname NOT IN (current_schema(), 'information_schema')
                  AND n.nspname !~ '^pg_' AND t.relkind IN ('r','p','v','m','f')
                  AND has_schema_privilege(r.oid, n.oid, 'USAGE')
                  AND (has_any_column_privilege(r.oid, t.oid, 'SELECT,INSERT,UPDATE')
                       OR has_table_privilege(r.oid, t.oid, 'DELETE,TRUNCATE')))
        FROM pg_roles r WHERE rolname=session_user
    """).fetchone()
    if actual != schema or user != login(schema) or not safe:
        raise PermissionError('A dedicated restricted recipe import login is required')


def setup(c, password, schema=SCHEMA):
    reserved = [c.info.password] + [os.getenv(f'EDA_{name.upper()}_PASSWORD')
                                    for name in (*SERVICES, 'access', 'identity')]
    if len(password) < 32 or password in reserved:
        raise ValueError('Provide a separate recipe import password')
    s, role = sql.Identifier(schema), sql.Identifier(login(schema))
    with c.transaction():
        c.execute("SET LOCAL lock_timeout = '30s'")
        c.execute('SELECT pg_advisory_xact_lock(734216092::bigint)')
        c.execute(sql.SQL('CREATE SCHEMA IF NOT EXISTS {}').format(s))
        if not c.execute("""SELECT nspowner=current_user::regrole FROM pg_namespace
                            WHERE nspname=%s""", (schema,)).fetchone()[0]:
            raise PermissionError('Unexpected recipe schema owner')
        c.execute(sql.SQL('SET LOCAL search_path TO {}, pg_temp').format(s))
        ensure_login(c, schema, login(schema), password)
        # json (not jsonb) retains the original objects, including number spelling.
        # Derive line numbers from the immutable array, without a second writable copy.
        c.execute(sql.SQL("""
            REVOKE ALL ON SCHEMA {s} FROM PUBLIC, {role};
            GRANT USAGE ON SCHEMA {s} TO {role};
            CREATE TABLE IF NOT EXISTS sources (
                source_id text NOT NULL,
                version text NOT NULL,
                revision text NOT NULL,
                source_url text NOT NULL,
                sha256 text NOT NULL,
                metadata jsonb NOT NULL,
                line_count integer NOT NULL CHECK (line_count > 0),
                imported_at timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY (source_id, version)
            );
            CREATE TABLE IF NOT EXISTS recipes (
                source_id text NOT NULL,
                version text NOT NULL,
                recipe_no integer NOT NULL CHECK (recipe_no > 0),
                raw json NOT NULL,
                recipe_id text GENERATED ALWAYS AS (raw->>'slug') STORED,
                PRIMARY KEY (source_id, version, recipe_id),
                UNIQUE (source_id, version, recipe_no),
                FOREIGN KEY (source_id, version) REFERENCES sources
            );
            CREATE OR REPLACE VIEW ingredient_lines AS
                SELECT source_id, version, recipe_id, recipe_no,
                       i.line_no, i.item->>'id' AS ingredient_id, i.item AS raw
                  FROM recipes CROSS JOIN LATERAL
                       json_array_elements(raw->'ingredients') WITH ORDINALITY AS i(item, line_no);
            REVOKE ALL ON sources, recipes, ingredient_lines FROM PUBLIC, {role};
            GRANT SELECT, INSERT ON sources, recipes TO {role};
            GRANT SELECT ON ingredient_lines TO {role}
        """).format(s=s, role=role))


def provision():
    if os.getenv('EDA_MCP_ADMIN') != '1':
        raise PermissionError('Use access-admin setup-recipes')
    dsn = os.environ['EDA_DATABASE_URL']
    password = os.environ['EDA_RECIPE_IMPORT_PASSWORD']
    with psycopg.connect(dsn) as c:
        setup(c, password)
    with psycopg.connect(dsn, user=login(SCHEMA), password=password) as c:
        check_login(c, SCHEMA)
