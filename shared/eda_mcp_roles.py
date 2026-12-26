"""Separate PostgreSQL logins for local MCPs. Only access-admin may provision them."""
import hashlib
import os

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import tuple_row

from eda_users import has_users, local_owner

SERVICES = ('pantry', 'meals', 'fatsecret', 'lavka')


def logins(schema):
    # Roles are cluster-wide. Disposable schemas must never reuse production logins.
    suffix = '' if schema == 'public' else '_' + hashlib.sha256(schema.encode()).hexdigest()[:24]
    return {name: 'eda_mcp_' + name + suffix for name in SERVICES}


# NOINHERIT alone does not prevent SET ROLE. Reject memberships in either direction.
SAFE_ROLE = """
    r.rolcanlogin AND NOT r.rolsuper AND NOT r.rolbypassrls AND NOT r.rolinherit
    AND NOT r.rolcreaterole AND NOT r.rolcreatedb AND NOT r.rolreplication
    AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member=r.oid OR roleid=r.oid)
    AND NOT has_schema_privilege(r.oid, current_schema(), 'CREATE')
    AND NOT has_database_privilege(r.oid, current_database(), 'CREATE')
"""


def check_login(c, service):
    """Check the authenticated principal, not just the effective role."""
    with c.cursor(row_factory=tuple_row) as cur:
        schema, name, safe = cur.execute(f"""
            SELECT current_schema(), session_user, current_user=session_user AND {SAFE_ROLE}
            FROM pg_roles r WHERE rolname=session_user
        """).fetchone()
        if not safe or not schema or name != logins(schema).get(service):
            raise PermissionError('A dedicated restricted MCP login is required')
        if service in ('lavka', 'fatsecret') and not cur.execute(
                "SELECT row_security_active('connector_state')").fetchone()[0]:
            raise PermissionError('Connector row security is required')


def ensure_login(c, schema, name, password):
    """Provision a restricted service login without taking over pre-existing roles."""
    marker = f'eda-mcp:{c.info.dbname}:{schema}:{name}'
    existing = c.execute(f"""
        SELECT {SAFE_ROLE}, shobj_description(r.oid, 'pg_authid')
        FROM pg_roles r WHERE rolname=%s
    """, (name,)).fetchone()
    if existing is not None:
        if existing != (True, marker):
            raise RuntimeError('Unexpected or privileged service login')
        # An ordinary re-run must never silently change an existing password.
        return
    verifier = c.pgconn.encrypt_password(password.encode(), name.encode(), b'scram-sha-256').decode()
    c.execute(sql.SQL("""
        CREATE ROLE {role} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS PASSWORD {verifier};
        COMMENT ON ROLE {role} IS {marker}
    """).format(role=sql.Identifier(name), verifier=sql.Literal(verifier), marker=sql.Literal(marker)))
    if not c.execute(f'SELECT {SAFE_ROLE} FROM pg_roles r WHERE rolname=%s', (name,)).fetchone()[0]:
        raise RuntimeError('Service login can create objects in the application schema')


def _identifiers(schema):
    names = {key: sql.Identifier(name) for key, name in logins(schema).items()}
    return dict(names, s=sql.Identifier(schema), roles=sql.SQL(', ').join(names.values()))


def _profiles(cur, schema):
    # Restrict the existing own_profile policy even if a client supplies a different
    # eda.user_id. Preserve the local_owner checks without exposing invitations.
    cur.execute(sql.SQL("""
        DROP POLICY IF EXISTS mcp_single_profile ON {s}.connector_state;
        CREATE OR REPLACE FUNCTION {s}.eda_mcp_owner() RETURNS uuid
            LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        BEGIN
            IF EXISTS (SELECT 1 FROM {s}.users WHERE NOT local_owner) THEN
                IF to_regprocedure(format('%I.eda_admit_data(text,text,text)', {schema})) IS NULL
                    THEN RETURN NULL;
                END IF;
                IF EXISTS (SELECT 1 FROM {s}.users u WHERE NOT u.local_owner AND
                    (u.is_admin OR NOT EXISTS (
                        SELECT 1 FROM {s}.eda_invitations i WHERE i.profile_id=u.id AND NOT i.owner_link
                        AND i.accepted_at IS NOT NULL AND i.email=u.email
                        AND u.auth_subject=jsonb_build_array(i.issuer, i.subject)::text
                    ))) THEN RETURN NULL;
                END IF;
            END IF;
            RETURN (SELECT id FROM {s}.users WHERE local_owner AND is_admin AND is_active);
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_mcp_owner() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_mcp_owner() TO {roles};
        REVOKE ALL ON {s}.users FROM PUBLIC, {roles};
        GRANT SELECT (id, is_active) ON {s}.users TO {roles};
        DROP POLICY IF EXISTS mcp_owner_only ON {s}.users;
        CREATE POLICY mcp_owner_only ON {s}.users AS RESTRICTIVE FOR SELECT TO {roles}
            USING (id = (SELECT {s}.eda_mcp_owner()));

        CREATE OR REPLACE FUNCTION {s}.eda_mcp_lavka_owner(provider text, subject_id text, address text)
            RETURNS uuid LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        BEGIN
            IF to_regclass(format('%I.eda_invitations', {schema})) IS NULL THEN RETURN NULL; END IF;
            RETURN (SELECT profile_id FROM {s}.eda_invitations
                WHERE profile_id={s}.eda_mcp_owner() AND owner_link AND accepted_at IS NOT NULL
                  AND revoked_at IS NULL AND issuer=provider AND subject=subject_id AND email=address);
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_mcp_lavka_owner(text,text,text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_mcp_lavka_owner(text,text,text) TO {lavka}
    """).format(**_identifiers(schema), schema=sql.Literal(schema)))


def upgrade_profiles(cur):
    """Called under the owner migration's exclusive lock, before any user can connect."""
    if cur.execute("""SELECT 1 FROM pg_policies WHERE schemaname=current_schema()
                    AND tablename='connector_state' AND policyname='mcp_single_profile'""").fetchone():
        _profiles(cur, cur.execute('SELECT current_schema()').fetchone()[0])


def setup(c, passwords):
    """Create missing tables and logins in the administrator's transaction, never at MCP login."""
    import eda_nutrition_goals
    from meals import recipes, server as meals
    from pantry import server as pantry

    values = [passwords[name] for name in SERVICES]
    reserved = (c.info.password, os.getenv('EDA_ACCESS_PASSWORD'), os.getenv('EDA_IDENTITY_PASSWORD'))
    if len(set(values)) != len(values) or any(len(p) < 32 or p in reserved for p in values):
        raise ValueError('Provide four distinct dedicated MCP passwords')
    with c.transaction():
        c.execute("SET LOCAL lock_timeout = '30s'")
        c.execute('SELECT pg_advisory_xact_lock(734216091::bigint)')
        schema = c.execute('SELECT current_schema()').fetchone()[0]
        names = logins(schema)
        for service, name in names.items():
            ensure_login(c, schema, name, passwords[service])
        profiles = has_users(c)
        if profiles:
            local_owner(c, allow_invited=True)
            recipes.prepare_schema(c)
            eda_nutrition_goals.prepare_schema(c)
        else:
            pantry.prepare_schema(c)
            meals.prepare_schema(c)
        c.execute(sql.SQL("""
            GRANT USAGE ON SCHEMA {s} TO {roles};
            REVOKE ALL ON {s}.stock, {s}.operations, {s}.events, {s}.meals,
                {s}.meal_ingredients, {s}.meal_operations, {s}.recipe_templates, {s}.nutrition_goals,
                {s}.connector_state FROM PUBLIC, {roles};
            GRANT SELECT, INSERT ON {s}.stock, {s}.operations, {s}.events TO {pantry};
            GRANT UPDATE (quantity, nutrition, revision, updated_at) ON {s}.stock TO {pantry};
            GRANT UPDATE (result) ON {s}.operations TO {pantry};

            GRANT SELECT (id, name, unit, nutrition) ON {s}.stock TO {meals};
            GRANT SELECT, INSERT ON {s}.meals, {s}.meal_ingredients, {s}.meal_operations TO {meals};
            GRANT SELECT, INSERT, UPDATE (template, revision, updated_at) ON {s}.recipe_templates TO {meals};
            GRANT SELECT, INSERT (settings), UPDATE (settings, revision, updated_at) ON {s}.nutrition_goals TO {meals};
            GRANT UPDATE (name, grams, date, meal, note, status, recipe, nutrition, revision, updated_at)
                ON {s}.meals TO {meals};
            GRANT DELETE, UPDATE (nutrition) ON {s}.meal_ingredients TO {meals};

            ALTER TABLE {s}.connector_state ENABLE ROW LEVEL SECURITY;
            GRANT SELECT, INSERT ON {s}.connector_state TO {fatsecret}, {lavka};
            GRANT UPDATE (value, updated_at) ON {s}.connector_state TO {lavka};
            DROP POLICY IF EXISTS mcp_fatsecret_keys ON {s}.connector_state;
            CREATE POLICY mcp_fatsecret_keys ON {s}.connector_state AS RESTRICTIVE TO {fatsecret}
                USING (key IN ('fatsecret_credentials', 'fatsecret_token', 'fatsecret_weight_defaults'))
                WITH CHECK (key='fatsecret_token');
            DROP POLICY IF EXISTS mcp_lavka_key ON {s}.connector_state;
            CREATE POLICY mcp_lavka_key ON {s}.connector_state AS RESTRICTIVE TO {lavka}
                USING (key='lavka_config') WITH CHECK (key='lavka_config')
        """).format(**_identifiers(schema)))
        if profiles:
            _profiles(c, schema)
        else:
            c.execute(sql.SQL("""
                DROP POLICY IF EXISTS mcp_single_profile ON {s}.connector_state;
                CREATE POLICY mcp_single_profile ON {s}.connector_state
                    TO {fatsecret}, {lavka} USING (true) WITH CHECK (true)
            """).format(**_identifiers(schema)))


def provision():
    if os.getenv('EDA_MCP_ADMIN') != '1':
        raise PermissionError('Use access-admin setup-mcp')
    dsn = os.environ['EDA_DATABASE_URL']
    passwords = {s: os.environ[f'EDA_{s.upper()}_PASSWORD'] for s in SERVICES}
    with psycopg.connect(dsn) as c:
        c.execute('SET LOCAL search_path TO public')
        setup(c, passwords)
    # Verify a real connection per login. SET ROLE would not exercise authentication.
    for service, name in logins('public').items():
        with psycopg.connect(make_conninfo(dsn, user=name, password=passwords[service])) as c:
            check_login(c, service)
