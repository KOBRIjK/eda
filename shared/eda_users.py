"""Trusted request context and transaction-local PostgreSQL identity."""
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

from psycopg import sql
from psycopg.rows import tuple_row

DATA_TABLES = ('stock', 'operations', 'events', 'meals', 'meal_ingredients',
               'meal_operations', 'connector_state')
_user = ContextVar[UUID | None]('eda_user', default=None)


@contextmanager
def as_user(user_id: UUID):
    """For trusted server code only. Never expose the ID as an MCP parameter."""
    if not isinstance(user_id, UUID):
        raise ValueError('Expected an internal user UUID')
    token = _user.set(user_id)
    try:
        yield
    finally:
        _user.reset(token)


def has_users(c) -> bool:
    with c.cursor(row_factory=tuple_row) as cur:
        return cur.execute("""
            SELECT to_regclass(format('%I.users', current_schema())) IS NOT NULL
        """).fetchone()[0]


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
        """, (['users', *DATA_TABLES],)).fetchone()[0]
        if not protected:
            raise PermissionError('A restricted database role with row security is required')
        cur.execute("SELECT set_config('eda.user_id', %s, true)", (str(user_id),))
        if not cur.execute('SELECT 1 FROM users WHERE id=%s AND is_active', (user_id,)).fetchone():
            raise PermissionError('Unknown or inactive user')
    return True


def enable_user_isolation(c, runtime_role: str) -> None:
    """Explicit, atomic preparation of an empty initialized Eda schema, never on startup."""
    role = sql.Identifier(runtime_role)
    tables = sql.SQL(', ').join(map(sql.Identifier, DATA_TABLES))
    with c.transaction(), c.cursor(row_factory=tuple_row) as cur:
        cur.execute("SET LOCAL lock_timeout = '30s'")
        cur.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(tables))
        if has_users(c):
            # A second execution must not assign ownership or change permissions.
            return
        for name in DATA_TABLES:
            if cur.execute(sql.SQL('SELECT 1 FROM {} LIMIT 1').format(sql.Identifier(name))).fetchone():
                raise RuntimeError('Existing data requires an explicit owner migration')
        if not cur.execute("""
            SELECT 1 FROM pg_roles WHERE rolname=%s AND NOT rolsuper AND NOT rolbypassrls
                AND NOT rolcreaterole AND rolname <> current_user
        """, (runtime_role,)).fetchone():
            raise ValueError('A separate restricted runtime role is required')

        cur.execute("""
            CREATE TABLE users (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                auth_subject TEXT NOT NULL UNIQUE CHECK (btrim(auth_subject) <> ''),
                email TEXT NOT NULL UNIQUE CHECK (btrim(email) <> ''),
                is_active BOOLEAN NOT NULL DEFAULT true,
                is_admin BOOLEAN NOT NULL DEFAULT false,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            ALTER TABLE users ENABLE ROW LEVEL SECURITY;
            ALTER TABLE users FORCE ROW LEVEL SECURITY;
            CREATE POLICY own_profile ON users FOR SELECT
                USING (id = NULLIF(current_setting('eda.user_id', true), '')::uuid AND is_active);
            ALTER TABLE events DROP CONSTRAINT events_operation_key_fkey,
                               DROP CONSTRAINT events_stock_id_fkey;
            ALTER TABLE meal_ingredients DROP CONSTRAINT meal_ingredients_meal_id_fkey
        """)
        keys = {
            'stock': 'id', 'operations': 'key', 'events': 'id',
            'meals': 'id', 'meal_ingredients': 'meal_id, position',
            'meal_operations': 'key', 'connector_state': 'key',
        }
        for name, key in keys.items():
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
            GRANT DELETE ON meal_ingredients TO {role}
        """).format(schema, role=role, tables=tables))
