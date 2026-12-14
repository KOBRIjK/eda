"""Browser account tests with offline OAuth, mock FatSecret and isolated PostgreSQL."""
import re
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
import pytest

from eda_access import create_app
from website.backend.account import SESSION
from website.backend.fatsecret import CALLBACK
from website.backend.schema import enable_account
from test_access import CONFIG, MAIL, access, database, offline_signer
from test_personal import LINK, ORIGIN, OWNER, SCOPES, call, exercise, personal, response


@pytest.fixture
def web(personal, monkeypatch):
    d = personal
    with psycopg.connect(d.admin) as c:
        enable_account(c, d.oauth_role)
        enable_account(c, d.oauth_role)
    d.app = create_app(CONFIG, data_dsn=d.login, link=LINK, account=LINK)
    d.sign = offline_signer(d.app, monkeypatch)
    d.friend = d.sign(scope=SCOPES)
    d.local = d.sign(scope=SCOPES, email=OWNER, sub='owner')
    return d


async def login(client, d, email=MAIL, scope=SCOPES, status=303):
    start = await client.post('/account/login', headers={'Origin': ORIGIN})
    assert start.status_code == 303
    auth = parse_qs(urlsplit(start.headers['location']).query)
    assert auth['redirect_uri'] == [ORIGIN + '/account/callback']
    assert auth['code_challenge_method'] == ['S256']
    signed = d.sign(email=email, sub='owner' if email == OWNER else 'account',
                    scope=scope, client_id=LINK.client_id)
    reply = httpx.Response(200, request=httpx.Request('POST', LINK.token_url),
                           json={'access_token': signed['Authorization'].split()[1]})
    with patch('httpx.post', return_value=reply):
        result = await client.get('/account/callback', params={'code': 'demo', 'state': auth['state'][0]})
    assert result.status_code == status
    if status == 303:
        assert all(k in result.headers.get('set-cookie', '') for k in ['HttpOnly', 'Secure', 'SameSite=lax'])


async def page(client, path='/account'):
    result = await client.get(path)
    assert result.status_code == 200
    assert 'no-store' in result.headers['cache-control']
    assert "frame-ancestors 'none'" in result.headers['content-security-policy']
    assert all(v not in result.text for v in ['fixture-owner', 'fixture-only', 'not-for-sharing', 'oauth_token'])
    return result.text


def field(html, name='csrf'):
    match = re.search('name="' + name + '" value="([^"]+)"', html)
    if not match:
        raise AssertionError('missing form field ' + name)
    return match.group(1)


async def submit(client, html, action, origin=ORIGIN, status=303, **values):
    path = '/account/access' if 'email' in values else '/account'
    result = await client.post(path, headers={'Origin': origin},
                               data={'action': action, 'csrf': field(html), **values})
    assert result.status_code == status
    return result


def test_opt_in_and_state(personal):
    d = personal
    with pytest.raises(ValueError):
        create_app(CONFIG, account=LINK)

    async def check(client):
        assert (await client.get('/account')).status_code == 404

    exercise(d, check)


def test_login_logout_and_scope(web):
    d = web

    async def check(client):
        html = await page(client)
        assert 'Войти в Eda' in html and 'href="/account/style.css"' in html
        assert (await client.get('/account/')).status_code == 303
        css = await client.get('/account/style.css')
        assert css.status_code == 200 and css.headers['content-type'].startswith('text/css')
        assert css.content
        for path in ('/account/templates/base.html', '/account/backend/account.py',
                     '/website/frontend/templates/home.html', '/website/backend/schema.py'):
            assert (await client.get(path)).status_code == 404
        assert (await client.post('/account/login')).status_code == 403
        await client.post('/account/login', headers={'Origin': ORIGIN})
        with patch('httpx.post') as exchange:
            assert (await client.get('/account/callback?state=wrong&code=x')).status_code == 403
            exchange.assert_not_called()
        await login(client, d, email='stranger@example.invalid', status=403)
        await login(client, d, scope='eda:access eda:data')
        old = client.cookies.get(SESSION)
        html = await page(client)
        assert MAIL in html and 'FatSecret' not in html and OWNER not in html
        await submit(client, html, 'connect', status=403)
        await submit(client, html, 'logout', csrf='wrong', status=403)
        await submit(client, html, 'logout', origin='https://other.invalid', status=403)
        await submit(client, html, 'logout')
        assert 'Войти в Eda' in await page(client)
        assert (await client.get('/account', headers={'Cookie': SESSION + '=' + old})).status_code == 403

    exercise(d, check)


def test_owner_actions_and_user_boundaries(web):
    d = web

    async def check(owner):
        await login(owner, d, OWNER)
        html = await page(owner, '/account/access')
        assert MAIL in html
        assert 'Доступ отозван' not in await page(owner, '/account/access?notice=revoke')
        await submit(owner, html, 'pause', email=OWNER, status=403)
        await submit(owner, html, 'invite', email=MAIL)
        other = 'new@example.invalid'
        await submit(owner, html, 'invite', email=other)
        assert d.manage('status', other) == 'pending'
        assert 'Приглашение действует' in await page(owner, '/account/access')
        assert 'Приглашение действует' not in await page(owner, '/account/access')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=d.app), base_url=ORIGIN) as guest:
            await login(guest, d)
            user = await page(guest)
            assert other not in user and '/account/access' not in user
            assert all(name not in user.lower() for name in ('лавка', 'lavka', 'not-for-sharing'))
            assert (await guest.get('/account/lavka')).status_code == 404
            assert (await guest.get('/account/access', headers={'X-User-Id': str(d.owner)})).status_code == 403
            await submit(guest, user, 'invite', email='bad@example.invalid', status=403)
            await submit(owner, html, 'pause', email=MAIL)
            assert (await guest.get('/account')).status_code == 403
            assert (await guest.post('/mcp', headers=d.friend)).status_code == 403
            await submit(owner, html, 'resume', email=MAIL)
            assert (await guest.get('/account')).status_code == 403
            await login(guest, d)
            await submit(owner, html, 'revoke', email=MAIL, status=403)
            assert MAIL in await page(guest)
            await submit(owner, html, 'revoke', email=MAIL, confirm='yes')
            assert (await guest.get('/account')).status_code == 403
            assert (await guest.post('/mcp', headers=d.friend)).status_code == 403
            await submit(owner, html, 'invite', email=MAIL)
            assert d.manage('status') == 'revoked'
        assert OWNER in await page(owner)

    exercise(d, check)


def test_account_data_and_search(web):
    d = web

    async def check(client):
        await call(client, d.local, 'receive_stock', items=[{'name': 'Private', 'unit': 'g'}],
                   operation_key='test', reason='test')
        await call(client, d.friend, 'receive_stock', items=[
            {'name': '<script>Tea</script>', 'unit': 'g'},
            {'name': 'Rice', 'unit': 'g', 'quantity': '200'}], operation_key='test', reason='test')
        await call(client, d.friend, 'save_meals', operation_key='test', items=[
            {'name': 'Porridge', 'ingredients': [{'name': 'Oats', 'grams': '5'}]}])
        await login(client, d)
        stock = await page(client, '/account/stock?q=tea')
        assert '&lt;script&gt;' in stock and '<script>' not in stock and 'Остаток неизвестен' in stock
        assert 'Rice' not in stock
        stock = await page(client, '/account/stock')
        assert 'Rice' in stock and 'Private' not in stock
        meals = await page(client, '/account/meals?q=PORRIDGE')
        assert 'Porridge' in meals and 'Oats' in meals
        await login(client, d, OWNER)
        assert 'Porridge' not in await page(client, '/account/meals')
        assert 'Private' in await page(client, '/account/stock')

    exercise(d, check)


def test_link_disconnect_and_stale_confirmation(web):
    d = web

    async def check(client):
        await login(client, d)
        html = await page(client)
        with patch('requests.sessions.Session.send', side_effect=[
                response('oauth_token=temp&oauth_token_secret=mock&oauth_callback_confirmed=true'),
                response('oauth_token=fixture-friend&oauth_token_secret=fixture-only')]) as send:
            await submit(client, html, 'connect')
            result = await client.get(CALLBACK, params={'oauth_token': 'temp', 'oauth_verifier': 'test-code'})
            assert result.status_code == 303 and result.headers['location'] == '/account'
            html = await page(client)
            version = field(html, 'version')
            await submit(client, html, 'disconnect', version=version, status=403)
            await submit(client, html, 'disconnect', version='stale', confirm='yes', status=403)
            assert (await call(client, d.friend, 'fatsecret_status'))['connected']
            await submit(client, html, 'disconnect', version=version, confirm='yes')
            assert not (await call(client, d.friend, 'fatsecret_status'))['connected']
            assert (await call(client, d.local, 'fatsecret_status'))['connected']
            assert send.call_count == 2

    exercise(d, check)
