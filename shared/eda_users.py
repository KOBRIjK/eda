"""Trusted request context and transaction-local PostgreSQL identity."""
import os
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import dict_row, tuple_row

CORE_TABLES = ('stock', 'operations', 'events', 'meals', 'meal_ingredients',
               'meal_operations', 'connector_state')
DATA_TABLES = (*CORE_TABLES, 'recipe_templates', 'nutrition_goals')
_user = ContextVar[UUID | None]('eda_user', default=None)
_request_db = ContextVar[str | None]('eda_request_db', default=None)


@contextmanager
def as_user(user_id: UUID, *, data_dsn=None):
    """For trusted server code only. Never expose the ID as an MCP parameter."""
    if not isinstance(user_id, UUID):
        raise ValueError('Expected an internal user UUID')
    token = _user.set(user_id)
    database = _request_db.set(data_dsn)
    try:
        yield
    finally:
        _request_db.reset(database)
        _user.reset(token)


def require_local_service() -> None:
    """Local-only integrations must never run under a request identity, even the owner's."""
    if _user.get() is not None:
        raise PermissionError('This integration is only available to local services')


def has_users(c) -> bool:
    with c.cursor(row_factory=tuple_row) as cur:
        return cur.execute("""
            SELECT to_regclass(format('%I.users', current_schema())) IS NOT NULL
        """).fetchone()[0]


def local_owner(c, *, allow_invited=False) -> UUID:
    """Only local services may coexist with verified, non-admin guest profiles."""
    with c.cursor(row_factory=tuple_row) as cur:
        if cur.execute("SELECT row_security_active('users')").fetchone()[0]:
            raise PermissionError('Local owner lookup requires the local administrator')
        rows = cur.execute("""
            SELECT id FROM users WHERE local_owner AND is_admin AND is_active
        """).fetchall()
        if cur.execute('SELECT 1 FROM users WHERE NOT local_owner LIMIT 1').fetchone():
            enabled = allow_invited and cur.execute("""
                SELECT to_regprocedure(format('%I.eda_admit_data(text,text,text)', current_schema()))
            """).fetchone()[0]
            if not enabled or cur.execute("""
                SELECT 1 FROM users u WHERE NOT u.local_owner AND (u.is_admin OR NOT EXISTS (
                    SELECT 1 FROM eda_invitations i WHERE i.profile_id=u.id AND NOT i.owner_link
                        AND i.accepted_at IS NOT NULL AND i.email=u.email
                        AND u.auth_subject=jsonb_build_array(i.issuer, i.subject)::text
                )) LIMIT 1
            """).fetchone():
                raise PermissionError('Unrecognized profile in local storage')
        if len(rows) != 1:
            raise PermissionError('Expected exactly one active local owner')
        return rows[0][0]


def local_role(owner: UUID) -> str:
    return 'eda_local_' + owner.hex


@contextmanager
def storage_connection(database_url, schema, *, lock_key=None, snapshot=False):
    """The OAuth connection always uses its own restricted login and search path."""
    request_db = _request_db.get()
    dsn = database_url if request_db is None else request_db
    if not dsn:
        raise RuntimeError('Database configuration is required')
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        if snapshot:
            c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        if request_db is None:
            c.execute(sql.SQL('SET LOCAL search_path TO {}').format(sql.Identifier(schema)))
        c.execute("SET LOCAL lock_timeout = '30s'")
        if lock_key is not None:
            c.execute('SELECT pg_advisory_xact_lock(%s::bigint)', (lock_key,))
        yield c


def bind_service(c) -> bool:
    """The local stack explicitly opts in. Never substitute a different authenticated user."""
    service = os.getenv('EDA_MCP_SERVICE')
    if service:
        from eda_mcp_roles import check_login
        require_local_service()
        if os.getenv('EDA_LOCAL_OWNER_MODE') != '1':
            raise PermissionError('Missing local service context')
        check_login(c, service)
        if not has_users(c):
            return False
        with c.cursor(row_factory=tuple_row) as cur:
            owner = cur.execute('SELECT eda_mcp_owner()').fetchone()[0]
        if owner is None:
            raise PermissionError('Local owner unavailable')
        with as_user(owner):
            return bind_user(c)
    if os.environ.get('EDA_LOCAL_OWNER_MODE') == '1' and _user.get() is None and has_users(c):
        # The offline importer and migration tests can bind the original NOLOGIN
        # role. No running MCP receives either this flag or an admin password.
        if os.getenv('EDA_MCP_ADMIN') != '1':
            raise PermissionError('Missing restricted MCP login')
        owner = local_owner(c, allow_invited=True)
        c.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(local_role(owner))))
        with as_user(owner):
            return bind_user(c)
    return bind_user(c)


def bind_user(c) -> bool:
    """Bind before any data access. Only the original local schema allows no user."""
    user_id = _user.get()
    if not has_users(c):
        if user_id is not None:
            raise PermissionError('User isolation is not enabled')
        return False
    if user_id is None:
        raise PermissionError('Missing user context')

    with c.cursor(row_factory=tuple_row) as cur:
        # Fail closed even if the configured login is a superuser or bypasses RLS.
        protected = cur.execute("""
            SELECT bool_and(row_security_active(format('%%I.%%I', current_schema(), t)::regclass))
            FROM unnest(%s::text[]) AS names(t)
        """, (['users', *CORE_TABLES],)).fetchone()[0]
        if not protected:
            raise PermissionError('A restricted database role with row security is required')
        cur.execute("SELECT set_config('eda.user_id', %s, true)", (str(user_id),))
        if not cur.execute('SELECT 1 FROM users WHERE id=%s AND is_active', (user_id,)).fetchone():
            raise PermissionError('Unknown or inactive user')
    return True


def enable_user_isolation(c, runtime_role: str) -> None:
    """Explicit, atomic preparation of an empty initialized Eda schema, never on startup."""
    with c.transaction(), c.cursor(row_factory=tuple_row) as cur:
        lock_storage(cur)
        if has_users(c):
            return
        for name in DATA_TABLES:
            if cur.execute(sql.SQL('SELECT 1 FROM {} LIMIT 1').format(sql.Identifier(name))).fetchone():
                raise RuntimeError('Existing data requires an explicit owner migration')
        install_user_schema(cur, runtime_role)


def lock_storage(cur):
    tables = sql.SQL(', ').join(map(sql.Identifier, DATA_TABLES))
    cur.execute("SET LOCAL lock_timeout = '30s'")
    cur.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(tables))


def isolate_table(cur, name, key):
    """Apply the same owner check during migration and later schema additions."""
    cur.execute(sql.SQL("""
        ALTER TABLE {table}
            ADD COLUMN user_id UUID NOT NULL REFERENCES users(id)
                DEFAULT NULLIF(current_setting('eda.user_id', true), '')::uuid,
            DROP CONSTRAINT {pk},
            ADD PRIMARY KEY (user_id, {key});
        ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
        CREATE POLICY own_rows ON {table}
            USING (user_id = (SELECT id FROM users WHERE is_active))
            WITH CHECK (user_id = (SELECT id FROM users WHERE is_active))
    """).format(table=sql.Identifier(name), pk=sql.Identifier(name + '_pkey'),
                key=sql.SQL(key)))


def install_user_schema(cur, runtime_role: str, *, owner: UUID | None = None):
    """Caller holds the exclusive locks and transaction. Only migration supplies an owner."""
    role = sql.Identifier(runtime_role)
    tables = sql.SQL(', ').join(sql.Identifier(name) for name in DATA_TABLES if name != 'nutrition_goals')
    if not cur.execute("""
        SELECT 1 FROM pg_roles WHERE rolname=%s AND NOT rolsuper AND NOT rolbypassrls
            AND NOT rolcreaterole AND rolname <> current_user
    """, (runtime_role,)).fetchone():
        raise ValueError('A separate restricted runtime role is required')

    cur.execute("""
        CREATE TABLE users (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            auth_subject TEXT UNIQUE CHECK (btrim(auth_subject) <> ''),
            email TEXT UNIQUE CHECK (btrim(email) <> ''),
            local_owner BOOLEAN NOT NULL DEFAULT false,
            CHECK ((local_owner AND auth_subject IS NULL AND email IS NULL)
                OR (NOT local_owner AND auth_subject IS NOT NULL AND email IS NOT NULL)),
            is_active BOOLEAN NOT NULL DEFAULT true,
            is_admin BOOLEAN NOT NULL DEFAULT false,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE UNIQUE INDEX one_local_owner ON users (local_owner) WHERE local_owner;
        ALTER TABLE users ENABLE ROW LEVEL SECURITY;
        ALTER TABLE users FORCE ROW LEVEL SECURITY;
        CREATE POLICY own_profile ON users FOR SELECT
            USING (id = NULLIF(current_setting('eda.user_id', true), '')::uuid AND is_active);
        ALTER TABLE events DROP CONSTRAINT events_operation_key_fkey,
                           DROP CONSTRAINT events_stock_id_fkey;
        ALTER TABLE meal_ingredients DROP CONSTRAINT meal_ingredients_meal_id_fkey
    """)
    if owner is not None:
        cur.execute('INSERT INTO users(id, local_owner, is_admin) VALUES (%s, true, true)', (owner,))
        # ADD COLUMN uses this transaction-local default for every existing row.
        cur.execute("SELECT set_config('eda.user_id', %s, true)", (str(owner),))
    keys = {
        'stock': 'id', 'operations': 'key', 'events': 'id',
        'meals': 'id', 'meal_ingredients': 'meal_id, position',
        'meal_operations': 'key', 'connector_state': 'key', 'recipe_templates': 'id',
        'nutrition_goals': 'singleton',
    }
    for name, key in keys.items():
        isolate_table(cur, name, key)
    cur.execute("""
        ALTER TABLE events
            ADD FOREIGN KEY (user_id, operation_key) REFERENCES operations(user_id, key),
            ADD FOREIGN KEY (user_id, stock_id) REFERENCES stock(user_id, id);
        ALTER TABLE meal_ingredients
            ADD FOREIGN KEY (user_id, meal_id) REFERENCES meals(user_id, id)
    """)
    schema = sql.Identifier(cur.execute('SELECT current_schema()').fetchone()[0])
    cur.execute(sql.SQL("""
        GRANT USAGE ON SCHEMA {} TO {role};
        GRANT SELECT (id, is_active) ON users TO {role};
        GRANT SELECT, INSERT, UPDATE ON {tables} TO {role};
        GRANT SELECT, INSERT (settings), UPDATE (settings, revision, updated_at) ON nutrition_goals TO {role};
        GRANT DELETE ON meal_ingredients TO {role}
    """).format(schema, role=role, tables=tables))
    # Replace the pre-profile state policy atomically with the owner restriction.
    from eda_mcp_roles import upgrade_profiles
    upgrade_profiles(cur)
