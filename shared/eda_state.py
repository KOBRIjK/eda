"""Shared PostgreSQL storage for connector configuration. Never log payloads/DSNs."""
import os

import psycopg
from psycopg.types.json import Jsonb

from eda_users import bind_service, has_users, require_local_service


def initialize_state():
    with psycopg.connect(os.environ['EDA_DATABASE_URL']) as c:
        if has_users(c):
            return
        c.execute('CREATE TABLE IF NOT EXISTS connector_state (key TEXT PRIMARY KEY, value JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())')


def _state_connection(key):
    if key == 'lavka_config':
        require_local_service()
    return psycopg.connect(os.environ['EDA_DATABASE_URL'])


def load_state(key):
    with _state_connection(key) as c:
        bind_service(c)
        row = c.execute('SELECT value FROM connector_state WHERE key=%s', (key,)).fetchone()
        return row[0] if row else None


def save_state(key, value, only_if_absent=False):
    suffix = 'DO NOTHING' if only_if_absent else 'DO UPDATE SET value=EXCLUDED.value, updated_at=now()'
    with _state_connection(key) as c:
        target = '(user_id, key)' if bind_service(c) else '(key)'
        result = c.execute('INSERT INTO connector_state(key,value) VALUES(%s,%s) ON CONFLICT '
                           + target + ' ' + suffix, (key, Jsonb(value)))
        if only_if_absent and result.rowcount == 0:
            raise ValueError('State already exists; refusing to overwrite')


def fatsecret_profile():
    """Only available inside a verified data request. No owner or file fallback."""
    from eda_users import bind_user, storage_connection
    try:
        with storage_connection(None, None) as c:
            bind_user(c)
            state = c.execute('SELECT eda_fatsecret_state() AS state').fetchone()['state']
            if state is None:
                raise PermissionError
            return state
    except Exception:
        raise RuntimeError('Personal FatSecret connection unavailable') from None


def pending_link(digest: bytes, *, consume=False):
    from eda_users import bind_user, storage_connection
    with storage_connection(None, None) as c:
        bind_user(c)
        if consume:
            row = c.execute("""
                DELETE FROM eda_fatsecret_pending WHERE digest=%s AND expires_at>clock_timestamp()
                RETURNING 1
            """, (digest,)).fetchone()
            if not row:
                raise PermissionError('Link expired or already used')
        else:
            c.execute("""
                INSERT INTO eda_fatsecret_pending(digest) VALUES (%s)
                ON CONFLICT(user_id) DO UPDATE SET digest=excluded.digest, expires_at=excluded.expires_at
            """, (digest,))


def save_fatsecret_token(token):
    from eda_users import bind_user, storage_connection
    with storage_connection(None, None) as c:
        bind_user(c)
        if not c.execute('SELECT eda_save_fatsecret(%s) AS saved', (Jsonb(token),)).fetchone()['saved']:
            raise ValueError('Existing authorization kept or access denied')
