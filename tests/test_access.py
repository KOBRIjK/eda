"""Only synthetic credentials, offline JWKS and disposable PostgreSQL schemas."""
import asyncio
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from psycopg import sql
from psycopg.conninfo import make_conninfo

from eda_access import METADATA, SCOPE, Settings, create_app
from eda_invites import manage, setup
from test_users import database, migration

RESOURCE = 'https://eda.example.invalid/mcp'
ISSUER = 'https://id.example.invalid/'
MAIL = 'friend@example.invalid'
CONFIG = Settings(RESOURCE, ISSUER, ISSUER + 'keys')


@pytest.fixture
def access(database):
    d = database
    role = 'oauth_test_' + uuid4().hex
    password = secrets.token_hex(24)
    try:
        with psycopg.connect(d.admin) as c:
            with pytest.raises(ValueError):
                setup(c, password, role)
            migration.migrate_owner(c)
            c.commit()
            setup(c, password, role)
            setup(c, password, role)
            schema = c.execute('SELECT current_schema()').fetchone()[0]
        d.login = make_conninfo(d.admin, user=role, password=password, options=f'-csearch_path={schema}')

        def admit(issuer, sub, email):
            with psycopg.connect(d.login) as c:
                return c.execute('SELECT eda_admit(%s,%s,%s)', (issuer, sub, email)).fetchone()[0]

        def admin(action, email=MAIL):
            with psycopg.connect(d.admin) as c:
                return manage(c, action, email, ISSUER)

        d.admit, d.manage = admit, admin
        yield d
    finally:
        with psycopg.connect(d.admin) as c:
            # Drop only grants in this test's schema, before the fixture drops that schema.
            if c.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (role,)).fetchone():
                schema = c.execute('SELECT current_schema()').fetchone()[0]
                c.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION eda_admit(text,text,text) FROM {}')
                          .format(sql.Identifier(role)))
                c.execute(sql.SQL('REVOKE USAGE ON SCHEMA {} FROM {}')
                          .format(sql.Identifier(schema), sql.Identifier(role)))
                c.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))


def test_limited_login_expiry_and_owner(access):
    d = access
    for table in ('users', 'connector_state', 'stock', 'meals', 'eda_invitations'):
        with psycopg.connect(d.login) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(sql.SQL('SELECT * FROM {}').format(sql.Identifier(table)))
    assert d.manage('invite') == 'invited'
    with psycopg.connect(d.admin) as c:
        c.execute("UPDATE eda_invitations SET expires_at=now()-interval '1 minute'")
    assert d.manage('status') == 'expired'
    assert d.admit(ISSUER, 'friend', MAIL) is None
    d.manage('invite')
    assert d.admit(ISSUER + 'other', 'friend', MAIL) is None
    friend = d.admit(ISSUER, 'friend', MAIL)
    assert friend and friend != d.owner
    assert d.manage('status') == 'accepted'
    owner_mail = 'owner@example.invalid'
    d.manage('invite-owner', owner_mail)
    assert d.admit(ISSUER, 'friend', owner_mail) is None
    assert d.admit(ISSUER, 'owner', owner_mail) == d.owner
    assert d.p.pantry_status()['stock_batches'] == 0
    with psycopg.connect(d.admin) as c:
        c.execute('UPDATE users SET is_active=false')
    assert d.admit(ISSUER, 'owner', owner_mail) is None


def test_atomic_claim_and_revoke(access):
    d = access
    d.manage('invite')
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda sub: d.admit(ISSUER, sub, MAIL), ['one', 'two']))
    assert sum(value is not None for value in results) == 1
    winner = 'one' if results[0] else 'two'
    assert d.admit(ISSUER, winner, MAIL) == (results[0] or results[1])
    assert d.manage('revoke') == 'revoked'
    assert not d.admit(ISSUER, winner, MAIL)
    with pytest.raises(ValueError):
        d.manage('invite')


def test_mcp_authorization(access, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    app = create_app(CONFIG, access.admit)
    monkeypatch.setattr(app.keys, 'get_signing_key', lambda kid: SimpleNamespace(key=key.public_key()))

    def bearer(**overrides):
        now = int(time.time())
        claims = dict(iss=ISSUER, aud=RESOURCE, sub='account', iat=now, exp=now+300,
                      client_id='test', scope=SCOPE, email=MAIL.upper(), email_verified=True)
        typ = overrides.pop('typ', 'at+jwt')
        signer = overrides.pop('signer', key)
        token = jwt.encode({**claims, **overrides}, signer, algorithm='RS256',
                           headers={'kid': 'key', 'typ': typ})
        return {'Authorization': 'Bearer ' + token}

    async def exercise(client):
        rpc = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        for path in (METADATA, METADATA + '/mcp'):
            response = await client.get(path)
            assert response.json()['resource'] == RESOURCE
            assert response.json()['authorization_servers'] == [ISSUER]
        response = await client.post('/mcp', json=rpc)
        assert response.status_code == 401 and 'resource_metadata=' in response.headers['www-authenticate']
        assert (await client.post('/mcp', headers=bearer(), json=rpc)).status_code == 403
        access.manage('invite')
        for invalid in [dict(iss='wrong'), dict(aud='wrong'), dict(exp=1), dict(typ='JWT'),
                        dict(signer=rsa.generate_private_key(public_exponent=65537, key_size=2048))]:
            assert (await client.post('/mcp', headers=bearer(**invalid), json=rpc)).status_code == 401
        for invalid in [dict(email_verified=False), dict(email_verified='true'),
                        dict(scope='other'), dict(email='unknown@example.invalid')]:
            assert (await client.post('/mcp', headers=bearer(**invalid), json=rpc)).status_code == 403
        assert access.manage('status') == 'pending'
        headers = bearer()
        response = await client.post('/mcp', headers=headers, json=rpc)
        assert response.status_code == 200
        assert [tool['name'] for tool in response.json()['result']['tools']] == ['account_status']
        rpc.update(method='tools/call', params={'name': 'account_status', 'arguments': {}})
        response = await client.post('/mcp', headers=headers, json=rpc)
        assert not response.json()['result']['isError']
        assert MAIL not in response.text.lower() and 'Bearer' not in response.text
        assert (await client.post('/mcp', headers=bearer(sub='other'), json=rpc)).status_code == 403
        access.manage('revoke')
        assert (await client.post('/mcp', headers=headers, json=rpc)).status_code == 403

    async def run():
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=RESOURCE[:-4],
                                         headers={'Accept': 'application/json, text/event-stream'}) as client:
                await exercise(client)

    asyncio.run(run())


def test_settings_require_https_and_fixed_path():
    for value in ['http://example.invalid/mcp', 'https://example.invalid/other', RESOURCE + '?x=y']:
        with pytest.raises(ValueError):
            Settings(value, ISSUER, CONFIG.jwks)
