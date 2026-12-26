"""Explicit in-place migration of one local PostgreSQL inventory. No startup hook."""
import os
import sys
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

from eda_users import (DATA_TABLES, as_user, bind_user, has_users, install_user_schema,
                       local_owner, local_role, lock_storage)


def counts(cur):
    return {name: cur.execute(sql.SQL('SELECT count(*) FROM {}').format(
        sql.Identifier(name))).fetchone()[0] for name in DATA_TABLES}


def migrate_owner(c) -> bool:
    """Return False on an already verified migration. Never merge existing profiles."""
    import eda_nutrition_goals
    from meals import recipes

    with c.transaction(), c.cursor(row_factory=tuple_row) as cur:
        if not cur.execute("SELECT to_regclass(format('%I.recipe_templates', current_schema()))").fetchone()[0]:
            recipes.prepare_schema(c)
        eda_nutrition_goals.prepare_schema(c)
        lock_storage(cur)
        schema = cur.execute('SELECT current_schema()').fetchone()[0]
        if cur.execute("""
            SELECT count(*) FROM pg_tables
            WHERE schemaname=%s AND tablename = ANY(%s)
        """, (schema, list(DATA_TABLES))).fetchone()[0] != len(DATA_TABLES):
            raise RuntimeError('All Eda tables must belong to one schema')
        existing = has_users(c)
        if existing:
            cur.execute('LOCK TABLE users IN SHARE MODE')
            owner = local_owner(c)
        else:
            owner = uuid4()
        before = counts(cur)
        role = local_role(owner)
        if not existing:
            # The role and every schema change roll back together on any failure.
            cur.execute(sql.SQL('CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEROLE NOBYPASSRLS')
                        .format(sql.Identifier(role)))
            install_user_schema(cur, role, owner=owner)

        if not cur.execute("""
            SELECT 1 FROM pg_roles WHERE rolname=%s AND NOT rolcanlogin AND NOT rolsuper
                AND NOT rolcreaterole AND NOT rolbypassrls
        """, (role,)).fetchone():
            raise RuntimeError('Invalid local runtime role')
        cur.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(role)))
        with as_user(owner):
            bind_user(c)
            if counts(cur) != before:
                raise RuntimeError('Incomplete owner migration')
        return not existing


def main():
    if sys.argv[1:] != ['--after-backup'] or os.getenv('EDA_LOCAL_OWNER_MODE') != '1':
        raise SystemExit('Use the owner migration script from the project root.')
    try:
        with psycopg.connect(os.environ['EDA_DATABASE_URL']) as c:
            c.execute('SET LOCAL search_path TO public')
            changed = migrate_owner(c)
    except Exception:
        # Database exceptions can include row contents or connection parameters.
        raise SystemExit('Owner migration failed. Verify database status before retrying.') from None
    print('Owner migration verified.' if changed else 'Existing owner verified. No changes.')


if __name__ == '__main__':
    main()
