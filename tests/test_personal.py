"""Only disposable PostgreSQL schemas, synthetic identities and intercepted HTTP."""
import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import httpx
import psycopg
import pytest
import requests
from psycopg.types.json import Jsonb

from eda_access import create_app
from eda_fatsecret_setup import enable_fatsecret
from eda_invites import enable_data
from eda_state import fatsecret_profile, load_state, save_fatsecret_token, save_state
from eda_users import as_user
from website.backend.auth import LinkSettings
from website.backend.fatsecret import CALLBACK, COOKIE, LOGIN, START
from test_access import CONFIG, ISSUER, MAIL, RESOURCE, access, database, offline_signer

ORIGIN = RESOURCE.removesuffix('/mcp')
LINK = LinkSettings('browser', ISSUER + 'authorize', ISSUER + 'exchange')
SCOPES = 'eda:access eda:data eda:fatsecret'
OWNER = 'owner@example.invalid'


def grant(label):
    return {'oauth_token': label, 'oauth_token_secret': 'fixture-only'}


@pytest.fixture
def personal(access, monkeypatch):
    d = access
    d.manage('invite')
    d.manage('invite-owner', OWNER)
    save_state('fatsecret_credentials', {'consumer_key': 'fixture', 'consumer_secret': 'fixture'})
    save_state('fatsecret_token', grant('fixture-owner'))
    save_state('fatsecret_weight_defaults', {'goal_weight_kg': 77})
    save_state('lavka_config', {'unrelated': 'not-for-sharing'})
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_fatsecret(c, d.oauth_role)
        enable_fatsecret(c, d.oauth_role)
    d.app = create_app(CONFIG, data_dsn=d.login, link=LINK)
    d.sign = offline_signer(d.app, monkeypatch)
    d.friend = d.sign(scope=SCOPES)
    d.local = d.sign(scope=SCOPES, email=OWNER, sub='owner')
    return d


async def call(client, headers, name, fail=False, **args):
    response = await client.post('/mcp', headers=headers, json={
        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
        'params': {'name': name, 'arguments': args}})
    assert response.status_code == 200
    assert all(value not in response.text for value in
               ['fixture-owner', 'fixture-friend', 'fixture-only', 'not-for-sharing', 'oauth_token'])
    result = response.json()['result']
    assert result['isError'] is fail, name
    if not fail:
        return json.loads(result['content'][0]['text'])


def exercise(d, test):
    async def run():
        async with d.app.app.router.lifespan_context(d.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=d.app), base_url=ORIGIN,
                                         headers={'Accept': 'application/json, text/event-stream'}) as client:
                await test(client)
    asyncio.run(run())


def response(body):
    reply = requests.Response()
    reply.status_code = 200
    reply._content = body.encode()
    return reply


def test_lavka_is_local_only(personal):
    from yandex_lavka_mcp.server import mcp as lavka

    d = personal

    async def check(client):
        local_tools = {tool.name for tool in await lavka.list_tools()}
        assert {'lavka_status', 'checkout_preview', 'confirm_order'} <= local_tools
        for headers in (d.friend, d.local, d.sign(scope=SCOPES + ' eda:lavka')):
            result = await client.post('/mcp', headers=headers, json={
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
            assert result.status_code == 200
            names = {tool['name'] for tool in result.json()['result']['tools']}
            assert {'pantry_status', 'meals_status', 'fatsecret_status'} <= names
            assert names.isdisjoint(local_tools)
            await call(client, headers, 'lavka_status', fail=True)
            assert (await client.get('/lavka/mcp', headers=headers)).status_code == 404

    exercise(d, check)
    with psycopg.connect(d.admin) as c:
        guest = c.execute('SELECT id FROM users WHERE email=%s', (MAIL,)).fetchone()[0]
    for profile in (guest, d.owner):
        with as_user(profile, data_dsn=d.login), patch('eda_state.psycopg.connect') as connect:
            with pytest.raises(PermissionError):
                load_state('lavka_config')
            with pytest.raises(PermissionError):
                save_state('lavka_config', {})
            connect.assert_not_called()
    assert load_state('lavka_config') == {'unrelated': 'not-for-sharing'}


def test_personal_mcp(personal):
    d = personal

    async def check(client):
        old = d.sign(scope='eda:access eda:data')
        assert (await call(client, old, 'pantry_status'))['stock_batches'] == 0
        assert not (await call(client, old, 'fatsecret_status'))['authorized']
        with patch('requests.sessions.Session.send') as send:
            await call(client, old, 'get_diary', fail=True, date='2026-12-01')
            await call(client, d.friend, 'get_diary', fail=True, date='2026-12-01')
            send.assert_not_called()
        assert (await call(client, d.friend, 'fatsecret_status'))['connect_url'] == ORIGIN + START
        assert (await call(client, d.local, 'fatsecret_status'))['connected']
        with psycopg.connect(d.admin) as c:
            uid = c.execute('SELECT id FROM users WHERE email=%s', (MAIL,)).fetchone()[0]
            c.execute('INSERT INTO connector_state(user_id,key,value) VALUES (%s,%s,%s)',
                      (uid, 'fatsecret_weight_defaults', Jsonb({'goal_weight_kg': 68})))
        with as_user(uid, data_dsn=d.login):
            save_fatsecret_token(grant('fixture-friend'))
            with pytest.raises(ValueError):
                save_fatsecret_token(grant('replacement'))
            assert set(fatsecret_profile()) == {'token', 'credentials', 'defaults'}
        with psycopg.connect(d.login) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute('SELECT * FROM connector_state')

        def fake_send(request, **kwargs):
            assert not kwargs.get('allow_redirects')
            auth = request.headers['Authorization']
            owner = b'fixture-owner' in auth
            assert owner or b'fixture-friend' in auth
            if request.method == 'POST':
                body = request.body
                if isinstance(body, bytes):
                    body = body.decode()
                assert float(parse_qs(body)['goal_weight_kg'][0]) == (77 if owner else 68)
            return response(json.dumps({'record': 'a' if owner else 'b'}))

        with patch('requests.sessions.Session.send', side_effect=fake_send) as send:
            for name, args in [('get_diary', {}), ('update_weight', {'current_weight_kg': 80})]:
                results = await asyncio.gather(*(call(client, h, name, date='2026-12-01', **args)
                                                 for h in (d.local, d.friend)))
                assert results == [{'record': 'a'}, {'record': 'b'}]
            assert send.call_count == 4
        with patch('requests.sessions.Session.send', side_effect=requests.Timeout('fixture-only')) as send:
            await call(client, d.friend, 'update_weight', fail=True, date='2026-12-01', current_weight_kg=72)
            assert send.call_count == 1

    exercise(d, check)


def test_browser_link(personal):
    d = personal

    async def check(client):
        landing = await client.get(START)
        assert landing.status_code == 200 and f'<form method="post" action="{START}">' in landing.text
        assert (await client.post(START, headers={'Origin': ISSUER})).status_code == 400
        failure = await client.get(CALLBACK)
        assert failure.status_code == 400 and '<form' not in failure.text

        async def start():
            result = await client.post(START, headers={'Origin': ORIGIN})
            assert result.status_code == 303
            params = parse_qs(urlsplit(result.headers['location']).query)
            assert params['code_challenge_method'] == ['S256']
            return params

        auth = await start()
        with patch('httpx.post') as exchange:
            invalid = await client.get(LOGIN, params={'code': 'code', 'state': 'wrong'})
            assert invalid.status_code == 400
            exchange.assert_not_called()
        auth = await start()
        params = {'code': 'code', 'state': auth['state'][0]}
        reply = httpx.Response(200, request=httpx.Request('POST', LINK.token_url),
                               json={'access_token': d.sign(client_id=LINK.client_id,
                                     scope=SCOPES)['Authorization'].split()[1]})
        temporary = 'oauth_token=temp&oauth_token_secret=mock&oauth_callback_confirmed=true'
        permanent = 'oauth_token=fixture-friend&oauth_token_secret=fixture-only'
        with patch('httpx.post', return_value=reply) as exchange, patch(
                'requests.sessions.Session.send', side_effect=[response(temporary), response(permanent)]) as send:
            result = await client.get(LOGIN, params=params)
            assert result.status_code == 303
            assert urlsplit(result.headers['location']).hostname == 'authentication.fatsecret.com'
            body = exchange.call_args.kwargs['data']
            challenge = hashlib.sha256(body['code_verifier'].encode()).digest()
            assert base64.urlsafe_b64encode(challenge).decode().rstrip('=') == auth['code_challenge'][0]
            pending = client.cookies.get(COOKIE)
            callback = {'oauth_token': 'temp', 'oauth_verifier': 'test-code'}
            bad = await client.get(CALLBACK, params={**callback, 'oauth_token': 'wrong'})
            assert bad.status_code == 400 and send.call_count == 1
            headers = {'Cookie': COOKIE + '=' + pending}
            result = await client.get(CALLBACK, params=callback, headers=headers)
            assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
            assert 'fixture-friend' not in result.text
            assert (await client.get(CALLBACK, params=callback, headers=headers)).status_code == 400
            auth = await start()
            assert (await client.get(LOGIN, params={'code': 'new', 'state': auth['state'][0]})).status_code == 200
            assert send.call_count == 2
        assert (await call(client, d.friend, 'fatsecret_status'))['connected']
        d.manage('revoke')
        assert (await client.post('/mcp', headers=d.friend)).status_code == 403

    exercise(d, check)
