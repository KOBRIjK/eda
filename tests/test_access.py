"""Only synthetic credentials, offline JWKS and disposable PostgreSQL schemas."""
import asyncio
import hashlib
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from psycopg import sql
from psycopg.conninfo import make_conninfo

from eda_access import DATA_SCOPE, METADATA, SCOPE, Settings, create_app
from eda_invites import enable_data, enable_social, manage, revoke_consent, setup
from eda_users import as_user, bind_user
from mcp_contract import assert_tools, text_result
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
    d.oauth_role = role
    d.extra_roles.append(role)
    return d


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


def test_registration_single_use_and_account_isolation(access):
    d = access
    role, password = 'signup_' + uuid4().hex, secrets.token_hex(24)
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_social(c, password, role)
        enable_social(c, password, role)
    d.extra_roles.append(role)
    login = make_conninfo(d.admin, user=role, password=password)

    def issue(email=MAIL):
        with psycopg.connect(d.admin) as c:
            manage(c, 'invite', email, ISSUER)
            code = c.execute('SELECT eda_issue_registration(%s,%s)', (email, ISSUER)).fetchone()[0]
            return hashlib.sha256(code.encode()).digest()

    def query(stmt, *args):
        with psycopg.connect(login) as c:
            return c.execute(stmt, args).fetchone()[0]

    def register(proof, email=MAIL):
        return query('SELECT eda_register(%s,%s,%s,%s,%s)', ISSUER, email, proof,
                     secrets.token_urlsafe(32), secrets.token_hex(64))

    for who in (d.login, login):
        for table in ('eda_registration_links', 'eda_passwords'):
            with psycopg.connect(who) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(sql.SQL('SELECT * FROM {}').format(sql.Identifier(table)))
        with psycopg.connect(who) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute('SELECT eda_issue_registration(%s,%s)', (MAIL, ISSUER))
    with psycopg.connect(d.login) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute('SELECT eda_password_user(%s,%s)', (ISSUER, MAIL))
    d.manage('invite-owner', 'owner@example.invalid')
    with psycopg.connect(d.admin) as c, pytest.raises(psycopg.errors.NoDataFound):
        c.execute('SELECT eda_issue_registration(%s,%s)', ('owner@example.invalid', ISSUER))
    old, proof = issue(), issue()
    assert register(old) is None
    assert query('SELECT eda_registration_email(%s,%s)', ISSUER, proof) == MAIL
    assert query('SELECT eda_registration_email(%s,%s)', ISSUER + 'other', proof) is None
    assert register(proof, 'owner@example.invalid') is None
    other = 'other@example.invalid'
    other_proof = issue(other)
    assert register(proof, other) is None
    d.manage('revoke', other)
    assert register(other_proof, other) is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [v for v in pool.map(register, [proof, proof]) if v]
    assert len(winners) == 1
    subject, = winners
    assert subject.startswith('password:') and d.manage('status') == 'accepted'
    assert register(proof) is None
    assert d.admit(ISSUER, 'social:other', MAIL) is None
    assert query('SELECT eda_password_user(%s,%s)', ISSUER, MAIL)['id'] == subject
    with psycopg.connect(d.login) as c:
        guest = c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, subject, MAIL)).fetchone()[0]
        assert guest and guest != d.owner
    with psycopg.connect(d.admin) as c:
        c.execute('UPDATE users SET is_active=false WHERE id=%s', (guest,))
    assert query('SELECT eda_password_user(%s,%s)', ISSUER, MAIL) is None
    social = 'social@example.invalid'
    unused = issue(social)
    assert d.admit(ISSUER, 'social:first', social)
    assert register(unused, social) is None
    expired = 'expired@example.invalid'
    stale = issue(expired)
    with psycopg.connect(d.admin) as c:
        c.execute("UPDATE eda_invitations SET expires_at=now()-interval '1 second' WHERE email=%s", (expired,))
    assert register(stale, expired) is None


def test_gmail_submission_is_single_and_private(monkeypatch, capsys):
    import eda_mail
    from unittest.mock import patch
    monkeypatch.setenv('EDA_GMAIL_ADDRESS', 'sender@example.invalid')
    monkeypatch.setenv('EDA_GMAIL_APP_PASSWORD', secrets.token_hex(8))
    monkeypatch.delenv('EDA_REGISTRATION_ENABLED', raising=False)
    assert not eda_mail.enabled()
    monkeypatch.setenv('EDA_REGISTRATION_ENABLED', '1')
    assert eda_mail.enabled()
    code = secrets.token_hex(32)
    origin = 'https://eda.example.invalid'
    with patch('smtplib.SMTP_SSL') as connect:
        smtp = connect.return_value.__enter__.return_value
        smtp.send_message.return_value = {}
        assert eda_mail.send_invitation(MAIL, origin, code)
        assert connect.call_args.args == ('smtp.gmail.com', 465)
        assert connect.call_args.kwargs['context'].check_hostname
        assert smtp.send_message.call_args.kwargs['to_addrs'] == [MAIL]
        message = smtp.send_message.call_args.args[0]
        for part in message.iter_parts():
            content = part.get_content()
            assert origin + '/auth/register#' + code in content
            assert '7 дней' in content and 'Яндекс ID' in content and origin + '/account' in content
        smtp.send_message.side_effect = OSError(code)
        assert not eda_mail.send_invitation(MAIL, origin, code)
        assert not eda_mail.send_invitation(MAIL + '\r\nBcc: other@example.invalid', origin, code)
        assert smtp.send_message.call_count == 2
        out, err = capsys.readouterr()
        assert not out and not err


def test_consent_lifetime_and_isolation(access):
    d = access
    role, password = 'consent_test_' + uuid4().hex, secrets.token_hex(24)
    with psycopg.connect(d.admin) as c:
        enable_social(c, password, role)
    d.extra_roles.append(role)
    login = make_conninfo(d.admin, user=role, password=password)
    key = secrets.token_bytes(32)

    def consent(client='eda-chatgpt', fingerprint=key, subject='friend', address=MAIL,
                approve=False, legacy=None):
        with psycopg.connect(login) as c:
            return c.execute('SELECT eda_consent(%s,%s,%s,%s,%s,%s,%s)',
                             (ISSUER, subject, address, client, fingerprint, approve, legacy)).fetchone()[0]

    for dsn in (login, d.login):
        with psycopg.connect(dsn) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute('SELECT * FROM eda_consents')
    with psycopg.connect(d.login) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute('SELECT eda_consent(NULL,NULL,NULL,NULL,NULL,false,NULL)')
    assert not consent(approve=True)
    d.manage('invite')
    assert not consent()
    assert consent(approve=True) and d.manage('status') == 'pending'
    assert d.admit(ISSUER, 'friend', MAIL)
    assert consent() and not consent(subject='other') and not consent(fingerprint=secrets.token_bytes(32))
    d.manage('invite', 'other@example.invalid')
    assert not consent(address='other@example.invalid')
    with psycopg.connect(d.admin) as c:
        enable_social(c, password, role)
        assert c.execute("SELECT expires_at BETWEEN now()+interval '4319 hours' "
                         "AND now()+interval '4320 hours' FROM eda_consents").fetchone()[0]
        c.execute("UPDATE eda_consents SET expires_at=now()")
    assert not consent()
    with ThreadPoolExecutor(2) as pool:
        assert all(pool.map(lambda _: consent(approve=True), range(2)))
    assert consent()
    legacy = int(time.time()) + 600
    assert not consent('lavka', legacy=legacy)
    assert not consent('eda-account', legacy=legacy - 900)
    assert consent('eda-account', legacy=legacy)
    assert consent('eda-account', legacy=legacy + 100)
    with psycopg.connect(d.admin) as c:
        assert c.execute("""SELECT expires_at=to_timestamp(%s)
                            FROM eda_consents WHERE client_id='eda-account'""", (legacy,)).fetchone()[0]
        revoke_consent(c, MAIL, 'eda-account')
    assert not consent('eda-account', legacy=legacy)
    assert not consent('eda-account', fingerprint=secrets.token_bytes(32), legacy=legacy)
    assert consent() and consent('eda-account', approve=True)
    d.manage('revoke')
    assert not consent() and not consent(approve=True)


def test_refresh_rotation(access, monkeypatch):
    from eda_refresh import RefreshStore, digest

    d = access
    role, password = 'refresh_test_' + uuid4().hex, secrets.token_hex(24)
    with psycopg.connect(d.admin) as c:
        enable_social(c, password, role)
    d.extra_roles.append(role)
    store = RefreshStore(password)
    monkeypatch.setattr(store, 'connect', lambda: psycopg.connect(d.admin, user=role, password=password))
    d.manage('invite')
    assert d.admit(ISSUER, 'friend', MAIL)
    scope = 'eda:access offline_access'

    def issue():
        return store.issue('client', RESOURCE, scope, 'friend', MAIL)

    def rotate(token, client='client', target=None, requested=None):
        return store.rotate(token, client, target, requested, ISSUER, lambda *args: True)

    token = issue()
    with store.connect() as c:
        assert c.execute('SELECT digest FROM eda_refresh_tokens').fetchone()[0] == digest(token)
        original = c.execute('SELECT expires_at FROM eda_refresh_sessions').fetchone()[0]
    assert rotate(token, client='other') is None
    assert rotate(token, target='https://other.example/mcp') is None
    assert rotate(token, requested='eda:lavka') is None
    next_token = rotate(token, target=RESOURCE, requested=scope)[-1]
    assert token != next_token
    with store.connect() as c:
        assert c.execute('SELECT expires_at FROM eda_refresh_sessions').fetchone()[0] == original
    assert rotate(token) is None
    assert rotate(next_token) is None
    token = issue()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(rotate, [token, token]))
    winner, = [result for result in results if result]
    assert rotate(winner[-1]) is None
    for column in ('idle_until', 'expires_at'):
        token = issue()
        with psycopg.connect(d.admin) as c:
            c.execute(sql.SQL('UPDATE eda_refresh_sessions SET {}=now()').format(sql.Identifier(column)))
        assert rotate(token) is None
    token = issue()
    d.manage('revoke')
    assert rotate(token) is None


def test_social_invitation(access):
    d = access
    role = 'social_test_' + uuid4().hex
    password = secrets.token_hex(24)
    with psycopg.connect(d.admin) as c:
        enable_social(c, password, role)
        enable_social(c, password, role)
        schema = c.execute('SELECT current_schema()').fetchone()[0]
    d.extra_roles.append(role)
    login = make_conninfo(d.admin, user=role, password=password, options=f'-csearch_path={schema}')

    def allowed(email=MAIL, subject='social:first'):
        with psycopg.connect(login) as c:
            return c.execute('SELECT eda_social_allowed(%s,%s,%s)', (ISSUER, email, subject)).fetchone()[0]

    for query in ('SELECT * FROM eda_invitations', 'SELECT * FROM stock',
                  'SELECT eda_admit(NULL,NULL,NULL)'):
        with psycopg.connect(login) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(query)
    assert not allowed()
    d.manage('invite-owner', 'owner@example.invalid')
    assert not allowed('owner@example.invalid')
    d.manage('invite')
    assert allowed() and d.manage('status') == 'pending'
    with psycopg.connect(d.admin) as c:
        c.execute('UPDATE eda_invitations SET expires_at=now()')
    assert not allowed()
    d.manage('invite')
    assert d.admit(ISSUER, 'social:first', MAIL)
    assert allowed() and not allowed(subject='social:second')
    d.manage('revoke')
    assert not allowed()


def test_social_link_session_conflicts_and_revocation(access):
    d = access
    role, password = 'link_test_' + uuid4().hex, secrets.token_hex(24)
    owner_mail = 'owner@example.invalid'
    d.manage('invite-owner', owner_mail)
    d.manage('invite')
    primary = 'social:' + '1' * 64
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_social(c, password, role)
        schema = c.execute('SELECT current_schema()').fetchone()[0]
        c.execute("""CREATE TABLE eda_web_sessions (
            user_id uuid, digest bytea PRIMARY KEY, created_at timestamptz DEFAULT now(),
            expires_at timestamptz DEFAULT now()+interval '1 day')""")
    d.extra_roles.append(role)
    login = make_conninfo(d.admin, user=role, password=password, options=f'-csearch_path={schema}')
    with psycopg.connect(d.login) as c:
        owner = c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, 'owner', owner_mail)).fetchone()[0]
        friend = c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, primary, MAIL)).fetchone()[0]
        assert owner == d.owner and friend and friend != owner
    with psycopg.connect(d.admin) as c:
        c.execute('INSERT INTO eda_web_sessions(user_id,digest) VALUES (%s,%s),(%s,%s)',
                  (owner, b'owner', friend, b'friend'))
    for dsn, query in [(login, 'SELECT * FROM eda_social_links'),
                       (login, 'SELECT * FROM eda_web_sessions'),
                       (d.login, 'SELECT eda_login_methods(NULL,NULL)')]:
        with psycopg.connect(dsn) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(query)

    address, candidate = 'linked@gmail.com', 'social:' + '2' * 64

    def link(session=b'friend', expected=primary, method='google', sub=candidate, email=address):
        with psycopg.connect(login) as c:
            return c.execute('SELECT eda_login_methods(%s,%s,%s,%s,%s,%s)',
                             (ISSUER, session, expected, method, sub, email)).fetchone()[0]

    def lookup(sub=candidate, email=address, method='google'):
        with psycopg.connect(login) as c:
            return c.execute('SELECT eda_linked_user(%s,%s,%s,%s)',
                             (ISSUER, method, sub, email)).fetchone()[0]

    def replace(previous, sub, email, session=b'owner', expected='owner', method='yandex'):
        with psycopg.connect(login) as c:
            return c.execute('SELECT eda_login_methods(%s,%s,%s,%s,%s,%s,%s::timestamptz)',
                             (ISSUER, session, expected, method, sub, email, previous)).fetchone()[0]

    assert not link(b'bad') and not link(b'owner') and not link(email=owner_mail)
    assert not link(b'owner', 'owner', sub=primary) and not lookup()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(link, [b'friend', b'friend']))
    saved, = [r for r in results if r]
    assert saved['id'] == primary and saved['email'] == MAIL and saved['links'] == {'google': address}
    assert not replace(saved['versions']['google'], 'social:' + '3'*64, 'third@gmail.com',
                       b'friend', primary, 'google')
    with psycopg.connect(d.admin) as c:
        enable_social(c, password, role)
    assert not link(b'owner', 'owner') and not link(sub='social:' + '3'*64, email='other@gmail.com')
    assert not lookup(email=MAIL) and not lookup(sub=primary) and not lookup(method='yandex')
    assert lookup() == dict(id=primary, email=MAIL)
    assert d.admit(ISSUER, primary, MAIL) == friend
    original = link(b'owner', 'owner', 'yandex', 'social:' + '4'*64, owner_mail)
    previous = original['versions']['yandex']
    replacement = 'social:' + '5'*64
    assert not link(b'owner', 'owner', 'yandex', replacement, 'new@ya.ru')
    assert not replace(previous, candidate, 'new@ya.ru')
    assert not replace(previous, replacement, address)
    assert not replace(previous, replacement, 'new@ya.ru', b'invalid')
    assert lookup('social:' + '4'*64, owner_mail, 'yandex') == dict(id='owner', email=owner_mail)
    changed = replace(previous, replacement, 'new@ya.ru')
    assert changed['links'] == {'yandex': 'new@ya.ru'} and changed['versions']['yandex'] != previous
    assert not replace(previous, 'social:' + '6'*64, 'older@ya.ru')
    assert not lookup('social:' + '4'*64, owner_mail, 'yandex')
    assert lookup(replacement, 'new@ya.ru', 'yandex') == dict(id='owner', email=owner_mail)
    assert d.admit(ISSUER, 'owner', owner_mail) == owner
    with psycopg.connect(d.admin) as c:
        c.execute("UPDATE eda_web_sessions SET created_at=now()-interval '181 days'")
        c.execute('UPDATE users SET is_active=false WHERE id=%s', (friend,))
    assert not lookup()
    with psycopg.connect(login) as c:
        assert not c.execute('SELECT eda_login_methods(%s,%s)', (ISSUER, b'owner')).fetchone()[0]
    with psycopg.connect(d.admin) as c:
        c.execute('UPDATE users SET is_active=true WHERE id=%s', (friend,))
    assert lookup()
    d.manage('revoke')
    assert not lookup()
    d.manage('invite', address)
    with psycopg.connect(login) as c:
        assert not c.execute('SELECT eda_social_allowed(%s,%s,%s)', (ISSUER, address, candidate)).fetchone()[0]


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


def test_offline_access_is_advertised_only_to_mcp():
    origin = RESOURCE.removesuffix('/mcp')
    local = Settings(RESOURCE, origin, origin + '/jwks')
    app = create_app(local, data_dsn='fixture')
    assert app.scopes == [SCOPE, DATA_SCOPE]
    assert 'offline_access' in app.challenge

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            response = await client.get(METADATA)
            assert response.json()['scopes_supported'] == [SCOPE, DATA_SCOPE, 'offline_access']

    asyncio.run(check())


def test_mcp_authorization(access, monkeypatch):
    app = create_app(CONFIG, access.admit)
    bearer = offline_signer(app, monkeypatch)

    async def exercise(client):
        rpc = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        for path in ('/account', '/account/style.css', '/fatsecret/connect'):
            assert (await client.get(path)).status_code == 404
        for path in (METADATA, METADATA + '/mcp'):
            response = await client.get(path)
            assert response.json()['resource'] == RESOURCE
            assert response.json()['authorization_servers'] == [ISSUER]
            assert response.json()['scopes_supported'] == ['eda:access']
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
        assert_tools('access', response.json()['result']['tools'])
        rpc.update(method='tools/call', params={'name': 'account_status', 'arguments': {}})
        response = await client.post('/mcp', headers=headers, json=rpc)
        assert text_result(response.json()['result']) == {'authenticated': True, 'access': 'invited'}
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


def offline_signer(app, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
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

    return bearer


def test_product_directory_upgrade_and_replay(access):
    from eda_products import enable_products

    d = access
    d.manage('invite')
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
    with psycopg.connect(d.login) as c:
        guest = c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, 'friend', MAIL)).fetchone()[0]
    rice = d.p.StockInput(name='Рис  Белый', unit='g', quantity='80')
    initial = d.p.receive_stock([rice], 'receive', 'test')['items'][0]
    portion = dict(calories_kcal='120', protein_g='4', fat_g='4', carbs_g='17')
    meal = d.m.Meal(name='Lunch', nutrition=portion, ingredients=[dict(name=' рис белый ', grams='50')])
    old = d.m.save_meals([meal], 'meal')['items'][0]
    with psycopg.connect(d.admin) as c:
        enable_products(c, d.oauth_role)
        enable_products(c, d.oauth_role)
    updated = d.p.list_stock()['items'][0]
    product = updated['product_id']
    assert updated == dict(initial, product_id=product)
    assert d.m.get_meal(old['id']) == dict(old, ingredients=[dict(old['ingredients'][0], product_id=product)])
    assert d.p.receive_stock([rice], 'receive', 'test')['already_applied']
    assert d.m.save_meals([meal], 'meal')['already_applied']
    assert len(d.p.stock_history()['events']) == 1
    # Auto-assignment applies even when a client omits the catalog field on a full edit.
    edit = d.m.Meal(name=meal.name, ingredients=meal.ingredients, meal_id=old['id'], expected_revision=1)
    assert d.m.save_meals([edit], 'edit')['items'][0]['nutrition'] == old['nutrition']
    with as_user(guest, data_dsn=d.login):
        assert not d.p.list_stock()['items']
        with pytest.raises(ValueError, match='product_id'):
            d.p.receive_stock([rice.model_copy(update={'product_id': product})], 'new', 'test')
        other = d.p.receive_stock([rice], 'new', 'test')['items'][0]['product_id']
        assert product != other
        meal.ingredients[0].product_id = product
        with pytest.raises(ValueError, match='product_id'):
            d.m.save_meals([meal], 'new')
        assert d.m.meals_status()['count'] == 0
        meal.ingredients[0].product_id = other
        assert d.m.save_meals([meal], 'new')['items'][0]['ingredients'][0]['product_id'] == other
        with psycopg.connect(d.login) as c:
            bind_user(c)
            assert c.execute('SELECT product_id FROM products').fetchall() == [(other,)]
            assert not c.execute('SELECT 1 FROM products WHERE product_id=%s', (product,)).fetchall()
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                c.execute('UPDATE products SET alias_of=%s', (product,))


def test_shared_foods_required_nutrition_owner_and_hierarchy(access):
    from eda_products import enable_products

    d = access
    d.manage('invite')
    d.manage('invite-owner', 'owner@example.invalid')
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_products(c, d.oauth_role)
    with psycopg.connect(d.login) as c:
        assert not c.execute('SELECT * FROM catalog_foods').fetchall()
        owner = c.execute("SELECT eda_admit_data(%s,'owner','owner@example.invalid')", (ISSUER,)).fetchone()[0]
        guest = c.execute("SELECT eda_admit_data(%s,'friend',%s)", (ISSUER, MAIL)).fetchone()[0]
    with as_user(owner), psycopg.connect(d.login) as c:
        bind_user(c)
        assert c.execute("SELECT count(*) FROM catalog_foods").fetchone()[0] == 164
        assert c.execute("SELECT calories_kcal FROM catalog_foods WHERE name='Банан'").fetchone() == (89,)
        root = c.execute("INSERT INTO food_categories(name) VALUES ('Тест') RETURNING category_id").fetchone()[0]
        leaf = c.execute("INSERT INTO food_categories(name,parent_id) VALUES ('Лист',%s) RETURNING category_id",
                         (root,)).fetchone()[0]
        with pytest.raises(psycopg.errors.CheckViolation), c.transaction():
            c.execute('UPDATE food_categories SET parent_id=%s WHERE category_id=%s', (leaf, root))
        with pytest.raises(psycopg.errors.UniqueViolation), c.transaction():
            c.execute("INSERT INTO food_categories(name) VALUES (' тест ')")
        for value in (None, -1, 101):
            with pytest.raises(psycopg.IntegrityError), c.transaction():
                c.execute("UPDATE catalog_foods SET protein_g=%s WHERE name='Банан'", (value,))
        c.execute("UPDATE catalog_foods SET name='Банан спелый', category_id=%s WHERE name='Банан'", (leaf,))
    with psycopg.connect(d.admin) as c:
        enable_products(c, d.oauth_role)
    with as_user(guest), psycopg.connect(d.login) as c:
        bind_user(c)
        assert c.execute("SELECT category_id FROM catalog_foods WHERE name='Банан спелый'").fetchone() == (leaf,)
        assert not c.execute("UPDATE catalog_foods SET fat_g=0").rowcount
        assert not c.execute("UPDATE food_categories SET name='Замена'").rowcount
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("INSERT INTO food_categories(name) VALUES ('Ещё')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("""INSERT INTO catalog_foods(name,category_id,calories_kcal,protein_g,fat_g,carbs_g,source)
                         VALUES ('Ещё',%s,0,0,0,0,'тест')""", (leaf,))
    d.manage('revoke')
    with as_user(guest), psycopg.connect(d.login) as c:
        with pytest.raises(PermissionError):
            bind_user(c)
        assert not c.execute("SELECT * FROM catalog_foods").fetchall()


def test_data_permissions_and_revocation(access):
    d = access
    d.manage('invite')
    profile = d.admit(ISSUER, 'friend', MAIL)
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_data(c, d.oauth_role)
    with psycopg.connect(d.login) as c:
        assert c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, 'friend', MAIL)).fetchone()[0] == profile
        assert not c.execute('SELECT * FROM stock').fetchall()
    for statement in ('SELECT * FROM connector_state', 'SELECT * FROM eda_invitations',
                      'SELECT email FROM users', 'UPDATE users SET is_admin=true',
                      'DELETE FROM stock', 'UPDATE events SET reason=reason'):
        with psycopg.connect(d.login) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(statement)
    with as_user(profile), psycopg.connect(d.login) as c:
        assert bind_user(c)
    d.manage('revoke')
    with as_user(profile), psycopg.connect(d.login) as c, pytest.raises(PermissionError):
        bind_user(c)
    # Revocation must not disable the local owner or erase the guest's data.
    assert d.p.pantry_status()['stock_batches'] == 0
    with psycopg.connect(d.admin) as c:
        assert c.execute('SELECT count(*) FROM users').fetchone()[0] == 2


def test_authenticated_pantry_and_meals(access, monkeypatch):
    d = access
    owner_email = 'owner@example.invalid'
    other_email = 'second@example.invalid'
    d.manage('invite-owner', owner_email)
    d.manage('invite')
    d.manage('invite', other_email)
    first_id = d.admit(ISSUER, 'a', MAIL)  # Already accepted before the upgrade.
    local = d.p.receive_stock([d.p.StockInput(name='local', unit='g')], 'same', 'test')['items']
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
    app = create_app(CONFIG, data_dsn=d.login)
    bearer = offline_signer(app, monkeypatch)
    scopes = SCOPE + ' ' + DATA_SCOPE
    owner = bearer(sub='owner', email=owner_email, scope=scopes)
    a = bearer(sub='a', email=MAIL, scope=scopes)
    b = bearer(sub='b', email=other_email, scope=scopes)
    b['X-User-Id'] = str(first_id)

    async def exercise(client):
        async def rpc(headers, method, params=None, status=200):
            body = {'jsonrpc': '2.0', 'id': 1, 'method': method}
            if params is not None:
                body['params'] = params
            response = await client.post('/mcp', json=body, headers=headers)
            assert response.status_code == status
            assert str(first_id) not in response.text and str(d.owner) not in response.text
            if status == 200:
                return response.json()['result']

        async def call(headers, name, fail=False, **arguments):
            result = await rpc(headers, 'tools/call', {'name': name, 'arguments': arguments})
            assert result['isError'] is fail, name
            if not fail:
                return text_result(result)

        meta = (await client.get(METADATA)).json()
        assert meta['scopes_supported'] == ['eda:access', 'eda:data']
        for scope in ('eda:access', 'eda:data'):
            await rpc(bearer(sub='a', scope=scope), 'tools/list', status=403)
        for headers in (a, owner, bearer(sub='a', scope=scopes + ' eda:fatsecret')):
            tools = (await rpc(headers, 'tools/list'))['tools']
            assert_tools('data', tools)
            assert all('user_id' not in t['inputSchema']['properties'] for t in tools)
        await call(owner, 'backup_pantry', fail=True)
        with psycopg.connect(d.admin) as c:
            assert c.execute("""SELECT to_regclass('eda_food_preferences'), to_regclass('eda_food_choices'),
                               to_regclass('products')""").fetchone() == (None, None, None)
        assert await call(a, 'get_food_preferences') == {'available': False}
        unavailable = await call(a, 'preview_recipe_variants', template_id='poultry')
        assert unavailable['status'] == 'missing_data' and unavailable['issues'][0]['field'] == 'catalog'
        # Minimal fixture for the optional eda-web schema. Never expose rows without RLS.
        with psycopg.connect(d.admin) as c:
            c.execute(sql.SQL("""
                CREATE TABLE eda_food_preferences(user_id uuid PRIMARY KEY, allergies text[],
                    preferences text[], unwanted text[], share_mcp boolean);
                GRANT SELECT ON eda_food_preferences TO {}
            """).format(sql.Identifier(d.oauth_role)))
            c.execute("INSERT INTO eda_food_preferences VALUES (%s, %s, %s, %s, true)",
                      (first_id, ['Соя'], ['Суп'], ['Лук']))
        assert await call(a, 'get_food_preferences') == {'available': False}
        with psycopg.connect(d.admin) as c:
            c.execute("""ALTER TABLE eda_food_preferences ENABLE ROW LEVEL SECURITY;
                CREATE POLICY own ON eda_food_preferences USING (user_id=current_setting('eda.user_id')::uuid)""")
        assert await call(a, 'get_food_preferences') == {
            'available': True, 'allergies': ['Соя'], 'preferences': ['Суп'], 'unwanted': ['Лук']}
        assert await call(b, 'get_food_preferences') == {'available': False}
        with psycopg.connect(d.admin) as c:
            c.execute("UPDATE eda_food_preferences SET share_mcp=false")
        assert await call(a, 'get_food_preferences') == {'available': False}
        assert (await call(owner, 'list_stock'))['items'] == local
        assert await call(a, 'pantry_status') == {
            'database': 'PostgreSQL', 'stock_batches': 0, 'unknown_quantities': 0,
            'initial_inventory_needed': True, 'automatic_sync': False,
            'units': {'g': 'граммы', 'ml': 'миллилитры', 'pcs': 'штуки', 'pack': 'упаковки'},
            'note': 'Наличие записей не означает, что все запасы дома уже перечислены.'}
        assert await call(b, 'meals_status') == {'database': 'PostgreSQL', 'count': 0, 'automatic_sync': False}

        template = json.loads(Path('/contracts/menu/v1/recipes.json').read_text(encoding='utf-8'))['omelet']
        created = await call(a, 'save_recipe', template=template, operation_key='template')
        rid = created['id']
        assert (await call(a, 'get_recipe', recipe_id=rid))['template'] == template
        assert (await call(b, 'list_recipes'))['total'] == 0
        await call(b, 'get_recipe', fail=True, recipe_id=rid)
        params = dict(recipe_id=rid, expected_revision=1)
        await call(b, 'save_recipe', fail=True, **params, template=template, operation_key='edit-template')
        await call(b, 'save_recipe_portion', fail=True, **params, operation_key='serving')
        preview = await call(a, 'preview_recipe', **params)
        assert (await call(a, 'meals_status'))['count'] == 0
        serving = await call(a, 'save_recipe_portion', **params, operation_key='serving')
        assert serving['items'][0]['nutrition'] == preview['nutrition']
        assert (await call(a, 'list_stock'))['count'] == 0
        assert (await call(b, 'save_recipe', template=template, operation_key='template'))['id'] != rid

        async def seed(headers, label):
            items = [{'name': label, 'unit': 'g', 'quantity': '100'}]
            args = dict(items=items, operation_key='same', reason='test')
            receipt = await call(headers, 'receive_stock', **args)
            item, = receipt['items']
            assert receipt == dict(operation_key='same', already_applied=False, items=[
                dict(items[0], id=str(UUID(item['id'])), revision=1, location='не уточнено', expires_on=None,
                     note='', external_ids={}, nutrition=None, remaining_nutrition=None,
                     updated_at=datetime.fromisoformat(item['updated_at']).isoformat())])
            assert await call(headers, 'receive_stock', **args) == dict(receipt, already_applied=True)
            meal = {'name': label, 'ingredients': [{'name': label, 'grams': '5'}]}
            await call(headers, 'save_meals', fail=True, items=[meal], operation_key='same')
            meal['nutrition'] = dict(calories_kcal='8', protein_g='0', fat_g='0', carbs_g='2')
            saved = await call(headers, 'save_meals', items=[meal], operation_key='same')
            card, = saved['items']
            assert saved == dict(operation_key='same', already_applied=False, items=[
                dict(id=str(UUID(card['id'])), name=label, grams=None, date=None, meal='', note='',
                     status='planned', recipe='', revision=1, nutrition=dict(meal['nutrition'], source=''),
                     ingredients=[dict(name=label, grams='5', note='')],
                     updated_at=datetime.fromisoformat(card['updated_at']).isoformat())])
            assert await call(headers, 'get_meal', meal_id=card['id']) == card
            assert await call(headers, 'save_meals', items=[meal], operation_key='same') == dict(
                saved, already_applied=True)
            return item['id'], card['id']

        (aid, meal_id), (bid, _) = await asyncio.gather(seed(a, 'A'), seed(b, 'B'))
        assert aid != bid
        assert [x['name'] for x in (await call(b, 'list_stock'))['items']] == ['B']
        assert (await call(b, 'stock_history', stock_id=aid))['events'] == []
        await call(b, 'calculate_stock_nutrition', fail=True, stock_id=aid, quantity='5')
        changes = [{'stock_id': i, 'quantity': '10', 'action': 'consume'} for i in [bid, aid]]
        await call(b, 'change_stock', fail=True, changes=changes, operation_key='mix', reason='test')
        assert (await call(b, 'list_stock'))['items'][0]['quantity'] == '100'
        await call(a, 'change_stock', changes=changes[1:], operation_key='eat', reason='test')
        await call(a, 'set_stock_nutrition', stock_id=aid, expected_revision=2,
                   nutrition={'basis_quantity': '100', 'calories_kcal': '30', 'source': 'label'},
                   operation_key='label', reason='test')
        nutrition = await call(a, 'calculate_stock_nutrition', stock_id=aid, quantity='50')
        assert float(nutrition['portion_nutrition']['calories_kcal']) == 15
        await call(b, 'get_meal', fail=True, meal_id=meal_id)
        update = dict(name='Updated', meal_id=meal_id, expected_revision=1,
                      status='cooked', recipe='Mix',
                      ingredients=[dict(name='new', grams='50', nutrition=dict(
                          protein_g='15', fat_g='0', carbs_g='0', calories_kcal='60', source='label'))])
        await call(b, 'save_meals', fail=True, items=[update], operation_key='edit')
        await call(a, 'save_meals', items=[update], operation_key='edit')
        card = await call(a, 'get_meal', meal_id=meal_id)
        assert card['revision'] == 2 and card['status'] == 'cooked'
        assert card['recipe'] == 'Mix' and card['nutrition']['protein_g'] == '7.5'
        assert card['nutrition']['method'] == 'ingredients' and card['ingredients'][0]['nutrition']['unit'] == 'g'
        assert (await call(b, 'list_meals'))['items'][0]['name'] == 'B'
        d.manage('revoke')
        await rpc(a, 'tools/list', status=403)
        with psycopg.connect(d.admin) as c:
            c.execute('UPDATE users SET is_active=false WHERE email=%s', (other_email,))
        await rpc(b, 'tools/list', status=403)
        assert (await call(owner, 'list_stock'))['items'] == local

    async def run():
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=RESOURCE[:-4],
                                         headers={'Accept': 'application/json, text/event-stream'}) as client:
                await exercise(client)

    asyncio.run(run())
    assert d.p.list_stock()['items'] == local
    assert d.m.list_meals()['total'] == 0
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        assert c.execute('SELECT count(*) FROM users').fetchone()[0] == 3
