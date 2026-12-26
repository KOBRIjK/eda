"""Offline OAuth and the real ASGI transport, only disposable data and read-only calls."""
import asyncio
import json
from unittest.mock import patch

import httpx
import psycopg
import pytest

from eda_invites import enable_data
from eda_lavka import PATH, PORT, SCOPE, main, owner_app
from eda_oauth import METADATA
from eda_state import save_state
from mcp_contract import assert_tools
from test_access import CONFIG, ISSUER, MAIL, RESOURCE, access, database, offline_signer
from test_mcp_roles import provision_logins

OWNER = 'owner@example.invalid'
LAVKA = RESOURCE.removesuffix('/mcp') + PATH
LIST = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
STATUS = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
          'params': {'name': 'lavka_status', 'arguments': {}}}


def sse_result(response):
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/event-stream')
    message, = (line.removeprefix('data:') for line in response.iter_lines() if line.startswith('data:'))
    return json.loads(message)['result']


def test_server_requires_explicit_mode_and_oauth(monkeypatch):
    with patch('eda_lavka.uvicorn.run') as start, patch('yandex_lavka_mcp.server.run') as local:
        for mode in ('', 'invalid', 'owner'):
            monkeypatch.setenv('EDA_LAVKA_MODE', mode)
            monkeypatch.delenv('EDA_OAUTH_JWKS_URL', raising=False)
            with pytest.raises(SystemExit):
                main()
            start.assert_not_called()
            local.assert_not_called()
        monkeypatch.setenv('EDA_LAVKA_MODE', 'owner')
        monkeypatch.setenv('EDA_LOCAL_OWNER_MODE', '1')
        monkeypatch.setenv('EDA_OAUTH_RESOURCE', RESOURCE)
        monkeypatch.setenv('EDA_OAUTH_ISSUER', ISSUER)
        monkeypatch.setenv('EDA_OAUTH_JWKS_URL', CONFIG.jwks)
        main()
        assert start.call_count == 1 and start.call_args.kwargs['port'] == PORT
        assert not start.call_args.kwargs['access_log']
        local.assert_not_called()


def test_only_bound_owner_can_access_lavka(access, monkeypatch):
    d = access
    monkeypatch.setenv('EDA_LOCAL_OWNER_MODE', '1')
    monkeypatch.setenv('EDA_OAUTH_RESOURCE', RESOURCE)
    monkeypatch.setenv('EDA_OAUTH_ISSUER', ISSUER)
    monkeypatch.setenv('EDA_OAUTH_JWKS_URL', CONFIG.jwks)
    d.manage('invite-owner', OWNER)
    d.manage('invite', MAIL)
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
    with psycopg.connect(d.login) as c:
        guest = c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, 'friend', MAIL)).fetchone()[0]
        assert guest and guest != d.owner
    logins = provision_logins(d)
    monkeypatch.setenv('EDA_DATABASE_URL', logins['lavka'])
    monkeypatch.setenv('EDA_MCP_SERVICE', 'lavka')
    monkeypatch.delenv('EDA_MCP_ADMIN', raising=False)
    save_state('lavka_config', {'context': {'test': 'private-fixture-only'}})
    app = owner_app()
    sign = offline_signer(app, monkeypatch)

    def identity(**changes):
        claims = dict(aud=LAVKA, scope=SCOPE, sub='owner', email=OWNER)
        return sign(**{**claims, **changes})

    async def check(client):
        assert (await client.post('/mcp', json=LIST)).status_code == 404
        assert (await client.get('/account')).status_code == 404
        meta = (await client.get(METADATA + PATH)).json()
        assert meta['resource'] == LAVKA and meta['scopes_supported'] == ['eda:lavka']
        challenge = await client.post(PATH, json=LIST)
        assert challenge.status_code == 401
        assert METADATA + PATH in challenge.headers['www-authenticate']
        headers = identity()
        assert (await client.post(PATH, headers=headers, json=LIST)).status_code == 403
        assert d.manage('status', OWNER) == 'pending'
        assert d.admit(ISSUER, 'owner', OWNER) == d.owner

        for changes in [dict(aud=RESOURCE), dict(aud=[RESOURCE, LAVKA]), dict(iss='wrong'),
                        dict(exp=1), dict(scope='eda:access eda:data'), dict(email_verified=False),
                        dict(sub='friend', email=MAIL), dict(sub='friend'), dict(email=MAIL)]:
            other = identity(**changes)
            other['X-User-Id'] = str(d.owner)
            result = await client.post(PATH, headers=other, json=STATUS)
            assert result.status_code in (401, 403)
            assert 'private-fixture-only' not in result.text and 'location' not in result.text
        assert (await client.get(PATH, headers=identity(sub='friend', email=MAIL))).status_code == 403
        assert (await client.post(PATH + '?q=1', headers=headers, json=LIST)).status_code == 401
        listing = await client.post(PATH, headers=headers, json=LIST)
        assert_tools('lavka', sse_result(listing)['tools'])
        assert 'checkout_preview' not in listing.text and 'confirm_order' not in listing.text
        status = await client.post(PATH, headers=headers, json=STATUS)
        assert 'private-fixture-only' not in status.text
        result = sse_result(status)
        expected = {'authenticated': False, 'location_set': False, 'location': None, 'base_url': 'default'}
        assert result['isError'] is False and result['structuredContent'] == expected
        block, = result['content']
        assert block['type'] == 'text' and json.loads(block['text']) == expected
        with psycopg.connect(d.admin) as c:
            c.execute('UPDATE users SET is_active=false WHERE id=%s', (d.owner,))
        assert (await client.post(PATH, headers=headers, json=LIST)).status_code == 403
        with psycopg.connect(d.admin) as c:
            c.execute('UPDATE users SET is_active=true WHERE id=%s', (d.owner,))
        d.manage('revoke', OWNER)
        assert (await client.post(PATH, headers=headers, json=STATUS)).status_code == 403
        with patch('eda_lavka.psycopg.connect', side_effect=RuntimeError('private-fixture-only')):
            failed = await client.post(PATH, headers=headers, json=LIST)
            assert failed.status_code == 503 and 'private-fixture-only' not in failed.text

    async def run():
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url='http://127.0.0.1:8005',
                                         headers={'Accept': 'application/json, text/event-stream'}) as client:
                await check(client)

    asyncio.run(run())
