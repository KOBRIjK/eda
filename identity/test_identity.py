import copy
import re
import time
import unittest
from uuid import uuid4
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import psycopg
from starlette.testclient import TestClient

import social
from accounts import Accounts, add_user, binding, initial, random_id
from registration import PATH as REGISTER, TICKET as REGISTRATION
from eda_oauth import BearerGate, Settings
from linking import ACCOUNT, PATH, TICKET
from oauth import BROWSER, ISSUER, MAIN, LAVKA
from server import CONSENT, CONSENT_TTL, PasswordAttempts, SESSION, create_app, page

EMAIL = 'person@example.org'
PASSWORD = random_id()
ORIGIN = {'Origin': ISSUER}
CLIENT = 'mcp-test'
CALLBACK = 'https://client.example/callback'


def query(response):
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers['location']).query).items()}


def csrf(response):
    return re.search(r'name="uid" value="([^"]+)"', response.text)[1]


class TemplateTest(unittest.TestCase):
    def test_consent_escapes_external_values(self):
        flow = dict(client='<client>', csrf='"test"', params=dict(scopes=['<scope>']))
        html = page('consent', flow=flow, email='<email>').body.decode()
        for value in ('client', 'scope', 'email'):
            self.assertIn(f'&lt;{value}&gt;', html)
            self.assertNotIn(f'<{value}>', html)
        self.assertIn('value="&#34;test&#34;"', html)


class LoginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = initial()
        add_user(cls.config, EMAIL, PASSWORD)
        cls.user = cls.config['users'][0]
        for name in ('google', 'yandex'):
            cls.user[name] = binding(cls.config, name, '123')
        cls.config['clients'].append(dict(id=CLIENT, redirects=[CALLBACK, CALLBACK + '/second']))
        cls.config['clients'].append(dict(id='other-client', redirects=[CALLBACK]))
        cls.config['clients'].append(dict(id='eda-chatgpt', redirects=[CALLBACK]))
        cls.google = initial()['key']

    def external(self, req):
        self.assertEqual(req.url.scheme, 'https')
        if req.url.host == 'www.googleapis.com':
            return httpx.Response(200, json={'keys': [{k: self.google[k] for k in ('kid','kty','n','e','alg')}]})
        if req.url.host == 'login.yandex.ru':
            self.assertTrue(req.headers['Authorization'].startswith('OAuth '))
            return httpx.Response(200, json=dict(id=self.subject, client_id=self.yandex_client, **self.profile))
        data = parse_qs(req.content.decode())
        self.assertTrue(social.challenge(data['code_verifier'][0]) == self.external_params['code_challenge'])
        if req.url.host == 'oauth.yandex.ru':
            return httpx.Response(200, json={'access_token': random_id()})
        self.assertEqual(req.url.host, 'oauth2.googleapis.com')
        now = int(time.time())
        token = jwt.encode(dict(iss='https://accounts.google.com', sub=self.subject, iat=now,
                                exp=now+300, aud='google', nonce=self.external_params['nonce'], **self.profile),
                           jwt.PyJWK.from_dict(self.google).key, algorithm='RS256',
                           headers={'kid': self.google['kid']})
        return httpx.Response(200, json={'id_token': token})

    def setUp(self):
        self.saved = set()

        def consent(password, issuer, subject, email, client, key, approve, legacy_until):
            if approve or legacy_until:
                self.saved.add(key)
            return key in self.saved

        self.store = self.enterContext(patch.object(Accounts, 'consent', side_effect=consent))
        self.configure(self.config)

    def configure(self, config, *, database=True, registration=False):
        env = dict(GOOGLE_CLIENT_ID='google', GOOGLE_CLIENT_SECRET=random_id(),
                   YANDEX_CLIENT_ID='yandex', YANDEX_CLIENT_SECRET=random_id())
        self.profile = {}
        self.expected_email = EMAIL
        self.expected_id = self.user['id']
        if database:
            env['EDA_IDENTITY_PASSWORD'] = random_id()
        if registration:
            env['EDA_REGISTRATION_ENABLED'] = '1'
        self.subject, self.yandex_client = '123', 'yandex'
        app = create_app(config, env, httpx.MockTransport(self.external))
        self.web = self.enterContext(TestClient(app, base_url=ISSUER, follow_redirects=False))
        self.verifier = random_id()
        self.params = dict(client_id=BROWSER, redirect_uri=ISSUER+'/account/callback',
                           resource=MAIN, response_type='code', scope='eda:access eda:data',
                           state=random_id(), code_challenge_method='S256',
                           code_challenge=social.challenge(self.verifier))

    def begin(self):
        result = self.web.get('/auth', params=self.params)
        self.assertEqual(result.status_code, 302)
        page = self.web.get(result.headers['location'])
        self.assertEqual(page.headers['referrer-policy'], 'same-origin')
        for provider in ('google', 'yandex'):
            self.assertIn(f'value="{provider}"', page.text)
        return csrf(page)

    def post(self, uid, action, **data):
        return self.web.post('/login', headers=ORIGIN, data=dict(uid=uid, action=action, **data))

    def start_social(self, name):
        response = self.post(self.begin(), name)
        self.external_params = query(response)
        self.assertEqual(self.external_params['redirect_uri'], ISSUER+'/login/'+name)
        return dict(state=self.external_params['state'], code=random_id())

    def grant(self, name):
        if name == 'password':
            response = self.post(self.begin(), name, email=EMAIL, password=PASSWORD)
        else:
            params = self.start_social(name)
            url = '/login/'+name
            self.assertEqual(self.web.get(url, params={**params, 'state':'wrong'}).status_code, 400)
            response = self.web.get(url, params=params)
            self.assertEqual(self.web.get(url, params=params).status_code, 400)
        self.assertEqual(response.status_code, 303)
        page = self.web.get('/login')
        self.assertIn(self.expected_email, page.text)
        self.assertNotIn(self.params['resource'], page.text)
        if self.params['client_id'] != BROWSER:
            self.assertIn(self.params['client_id'], page.text)
        uid = csrf(page)
        result = query(self.post(uid, 'allow'))
        self.assertEqual(self.post(uid, 'allow').status_code, 400)
        self.assertTrue(result['state'] == self.params['state'])
        self.assertEqual(result['iss'], ISSUER)
        return dict(grant_type='authorization_code', client_id=self.params['client_id'],
                    redirect_uri=self.params['redirect_uri'], resource=self.params['resource'],
                    code=result['code'], code_verifier=self.verifier)

    def verify_flow(self, name):
        form = self.grant(name)
        for changes in (dict(code_verifier=random_id()), dict(resource='https://other.example/mcp'),
                        dict(redirect_uri=ISSUER+'/fatsecret/login')):
            self.assertEqual(self.web.post('/token', data={**form, **changes}).status_code, 400)
        response = self.web.post('/token', data=form)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.web.post('/token', data=form).status_code, 400)
        token = response.json()['access_token']
        settings = Settings(MAIN, ISSUER, ISSUER+'/jwks')
        gate = BearerGate(None, settings, None, path=form['resource'][len(ISSUER):],
                          required=self.params['scope'].split())
        keys = self.web.get('/jwks').json()
        self.assertNotIn('d', keys['keys'][0])
        with patch.object(gate.keys, 'fetch_data', return_value=keys):
            identity, _ = gate.verify(token, browser_client=form['client_id'])
            self.assertEqual(identity, (ISSUER, self.expected_id, self.expected_email))
            gate.resource = MAIN if form['resource'] == LAVKA else LAVKA
            with self.assertRaises(jwt.InvalidAudienceError):
                gate.verify(token)

    def test_login_requires_same_origin(self):
        uid = self.begin()
        for origin in ('null', 'https://other.example'):
            response = self.web.post('/login', headers={'Origin': origin}, data=dict(uid=uid, action='google'))
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.post(uid, 'google').status_code, 303)

    def test_password(self):
        self.verify_flow('password')

    def test_registration_uses_only_mailed_address_and_requires_fresh_consent(self):
        self.assertEqual(self.web.get(REGISTER).status_code, 404)
        self.configure(self.config, registration=True)
        self.begin()
        address = 'new@example.org'
        subject = 'password:' + str(uuid4())
        first = self.web.get(REGISTER)
        self.assertIn("script-src 'nonce-", first.headers['content-security-policy'])
        self.assertEqual(first.headers['cache-control'], 'no-store')
        code = 'a' * 64
        data = dict(code=ISSUER + REGISTER + '#' + code)
        with patch.object(Accounts, 'registration_email', return_value=address) as lookup, \
                patch.object(Accounts, 'register', return_value=dict(id=subject, email=address)) as save:
            self.assertEqual(self.web.post(REGISTER, data=data).status_code, 400)
            self.assertEqual(self.web.post(REGISTER, headers=ORIGIN, data={'code':'bad'}).status_code, 400)
            lookup.assert_not_called()
            form = self.web.post(REGISTER, headers=ORIGIN, data=data)
            self.assertTrue(address in form.text and code not in form.text)
            self.assertEqual(len(lookup.call_args.args[-1]), 32)
            self.assertIn(REGISTRATION, self.web.cookies)
            fields = dict(uid=csrf(form), password=PASSWORD, repeat=PASSWORD)
            for change in (dict(uid='wrong'), dict(email=EMAIL), dict(password='x', repeat='x'),
                           dict(repeat='different'), dict(password='X'*257, repeat='X'*257)):
                response = self.web.post(REGISTER, headers=ORIGIN, data={**fields, **change})
                self.assertEqual(response.status_code, 400)
                self.assertTrue(PASSWORD not in response.text)
            save.assert_not_called()
            result = self.web.post(REGISTER, headers=ORIGIN, data=fields)
            self.assertIn('/account/login', result.text)
            self.assertTrue(save.call_args.args[-2:] == (address, PASSWORD))
            self.assertNotIn(REGISTRATION, self.web.cookies)
            self.assertEqual(self.web.post(REGISTER, headers=ORIGIN, data=fields).status_code, 400)
            self.assertEqual(save.call_count, 1)
            self.assertEqual(self.web.get('/login').headers['location'], '/account')
            self.assertEqual(self.web.get('/auth', params=self.params).status_code, 302)
            consent = self.web.get('/login')
            self.assertIn(address, consent.text)
            self.assertIn('value="allow"', consent.text)
            self.assertFalse(self.saved)

    def test_registration_password_round_trip_and_config_priority(self):
        accounts = Accounts(self.config)
        address = 'guest@example.org'
        principal = 'password:' + str(uuid4())
        with patch.object(accounts, 'connect') as connect:
            query = connect.return_value.__enter__.return_value.execute
            query.return_value.fetchone.return_value = (EMAIL,)
            self.assertIsNone(accounts.registration_email('db', ISSUER, b'proof'))
            self.assertIsNone(accounts.register('db', ISSUER, b'proof', EMAIL, PASSWORD))
            query.return_value.fetchone.return_value = (principal,)
            user = accounts.register('db', ISSUER, b'proof', address, PASSWORD)
            self.assertTrue(accounts.known(user) and accounts.has_password(user['id']))
            salt, verifier = query.call_args.args[1][-2:]
            self.assertTrue(len(verifier) == 128 and verifier != PASSWORD)
            query.return_value.fetchone.return_value = (dict(**user, salt=salt, hash=verifier),)
            self.assertEqual(accounts.authenticate(address.upper(), PASSWORD, 'db', ISSUER), user)
            self.assertIsNone(accounts.authenticate(address, 'wrong', 'db', ISSUER))
            query.reset_mock()
            self.assertEqual(accounts.authenticate(EMAIL, PASSWORD, 'db', ISSUER)['id'], self.user['id'])
            query.assert_not_called()

    def test_account_pkce_cookie_survives_identity_login_and_logout(self):
        # Account.start stores state and verifier here before redirecting to /auth.
        name = '__Host-eda-login'
        sealed = random_id()
        self.web.cookies.set(name, sealed, domain=urlsplit(ISSUER).hostname, path='/')
        self.grant('password')
        self.assertTrue(self.web.cookies.get(name) == sealed)
        page = self.web.get('/session/end')
        self.assertEqual(page.headers['referrer-policy'], 'same-origin')
        uid = csrf(page)
        self.web.post('/session/end', headers=ORIGIN, data=dict(uid=uid))
        self.assertTrue(self.web.cookies.get(name) == sealed)

    def test_remember_account_after_logout(self):
        self.grant('password')
        uid = csrf(self.web.get('/session/end'))
        self.web.post('/session/end', headers=ORIGIN, data=dict(uid=uid))
        self.params.update(state=random_id(), scope='eda:data eda:access')
        params = self.start_social('google')
        self.assertEqual(self.web.get('/login/google', params=params).status_code, 303)
        response = self.web.get('/login')
        self.assertEqual(response.status_code, 303)
        result = query(response)
        self.assertTrue(result['state'] == self.params['state'])
        self.assertIn('code', result)
        self.assertEqual(self.web.get('/login').headers['location'], '/account')

    def test_consent_is_limited_to_standard_account_request(self):
        self.grant('password')
        for change in (dict(client_id='eda-chatgpt', redirect_uri=CALLBACK),
                       dict(redirect_uri=ISSUER+'/fatsecret/login'),
                       dict(scope='eda:access eda:data eda:fatsecret')):
            self.web.get('/auth', params={**self.params, **change})
            page = self.web.get('/login')
            self.assertIn(EMAIL, page.text)

    def test_consent_expiry_and_tampering(self):
        self.configure(self.config, database=False)
        self.grant('password')
        with patch('server.time', wraps=time) as clock:
            clock.time.return_value = time.time() + CONSENT_TTL + 1
            self.web.get('/auth', params=self.params)
            self.assertIn(EMAIL, self.web.get('/login').text)
        value = self.web.cookies.get(CONSENT)
        self.web.cookies.set(CONSENT, value + 'x', domain=urlsplit(ISSUER).hostname, path='/')
        self.web.get('/auth', params=self.params)
        self.assertIn(EMAIL, self.web.get('/login').text)

    def test_consent_is_bound_to_profile(self):
        self.grant('password')
        uid = csrf(self.web.get('/session/end'))
        self.web.post('/session/end', headers=ORIGIN, data=dict(uid=uid))
        other = dict(self.user, id=random_id(), email='other@example.org')
        config = copy.deepcopy(self.config)
        config['users'] = [other]
        with TestClient(create_app(config, dict(EDA_IDENTITY_PASSWORD=random_id())),
                        base_url=ISSUER, follow_redirects=False) as client:
            client.cookies.update(self.web.cookies)
            client.get('/auth', params=self.params)
            uid = csrf(client.get('/login'))
            client.post('/login', headers=ORIGIN, data=dict(uid=uid, action='password',
                                                          email=other['email'], password=PASSWORD))
            self.assertIn(other['email'], client.get('/login').text)

    def test_import_only_valid_account_consent(self):
        self.configure(self.config, database=False)
        self.grant('password')
        previous = self.web.cookies
        self.configure(self.config)
        self.web.cookies.update(previous)
        params = self.start_social('google')
        self.web.get('/login/google', params=params)
        self.assertEqual(self.web.get('/login').status_code, 303)
        self.assertTrue(self.store.call_args.args[-1] > time.time())
        self.assertFalse(self.store.call_args.args[-2])
        self.params.update(client_id='eda-chatgpt', redirect_uri=CALLBACK)
        self.web.get('/auth', params=self.params)
        self.assertIn('value="allow"', self.web.get('/login').text)
        self.assertIsNone(self.store.call_args.args[-1])

    def test_remember_across_browsers_and_restarts(self):
        for client, resource, scope, redirect in [
                (BROWSER, MAIN, 'eda:access eda:data', ISSUER + '/account/callback'),
                ('eda-chatgpt', MAIN, 'eda:access eda:data offline_access', CALLBACK),
                (CLIENT, LAVKA, 'eda:lavka offline_access', CALLBACK)]:
            with self.subTest(client=client):
                self.configure(self.config)
                self.params.update(client_id=client, resource=resource, scope=scope, redirect_uri=redirect)
                self.grant('google')
                self.assertNotIn(CONSENT, self.web.cookies)
                self.configure(self.config)
                self.params.update(client_id=client, resource=resource, redirect_uri=redirect,
                                   scope=' '.join(reversed(scope.split())))
                params = self.start_social('yandex')
                self.web.get('/login/yandex', params=params)
                result = query(self.web.get('/login'))
                self.assertEqual(result['state'], self.params['state'])
                self.assertIn('code', result)
                self.assertFalse(self.store.call_args.args[-2])
                self.assertEqual(self.web.get('/login').headers['location'], '/account')

    def test_external_reconnect_requires_active_choice_and_current_grant(self):
        self.params.update(client_id=CLIENT, resource=LAVKA, scope='eda:lavka', redirect_uri=CALLBACK)
        self.grant('google')
        for change in (dict(client_id='other-client'), dict(redirect_uri=CALLBACK+'/second'),
                       dict(scope='eda:lavka offline_access'), dict(prompt='consent')):
            self.web.get('/auth', params={**self.params, **change})
            page = self.web.get('/login')
            self.assertIn('value="allow"', page.text)
            self.assertEqual(self.post(csrf(page), 'continue').status_code, 400)
            self.assertEqual(query(self.post(csrf(page), 'cancel'))['error'], 'access_denied')
        self.assertEqual(len(self.saved), 1)
        for revoke in (False, True):
            self.web.get('/auth', params=self.params)
            page = self.web.get('/login')
            self.assertIn('value="continue"', page.text)
            self.assertEqual(self.post(csrf(page), 'allow').status_code, 400)
            if revoke:
                self.saved.clear()
            result = query(self.post(csrf(page), 'continue'))
            self.assertEqual('code' in result, not revoke)
            self.assertFalse(self.store.call_args.args[-2])
            self.assertEqual(self.post(csrf(page), 'continue').status_code, 400)

    def test_consent_storage_unavailable(self):
        self.post(self.begin(), 'password', email=EMAIL, password=PASSWORD)
        page = self.web.get('/login')
        self.store.side_effect = psycopg.OperationalError('private')
        response = self.post(csrf(page), 'allow')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('private', response.text)
        self.web.get('/auth', params=self.params)
        self.assertEqual(self.web.get('/login').status_code, 503)

    def test_external_switch_requires_login_and_invalidates_the_form(self):
        self.params.update(client_id='eda-chatgpt', redirect_uri=CALLBACK)
        self.grant('google')
        self.web.get('/auth', params=self.params)
        page = self.web.get('/login')
        self.assertIn('value="continue"', page.text)
        self.assertEqual(self.post(csrf(page), 'switch').status_code, 303)
        self.assertEqual(self.post(csrf(page), 'continue').status_code, 400)
        self.assertIn('value="google"', self.web.get('/login').text)

    def test_fatsecret_never_inherits_a_saved_consent(self):
        self.params.update(redirect_uri=ISSUER+'/fatsecret/login', scope='eda:access eda:data eda:fatsecret')
        self.grant('google')
        self.web.get('/auth', params=self.params)
        self.assertIn('value="allow"', self.web.get('/login').text)
        self.store.assert_not_called()

    def test_google(self):
        self.verify_flow('google')

    def test_yandex(self):
        self.verify_flow('yandex')

    def test_lavka(self):
        self.params.update(resource=LAVKA, client_id=CLIENT, redirect_uri=CALLBACK, scope='eda:lavka')
        self.verify_flow('password')

    def test_mcp(self):
        self.params.update(client_id=CLIENT, redirect_uri=CALLBACK, scope='eda:access eda:data eda:fatsecret')
        self.verify_flow('password')

    def test_chatgpt_only_pantry_and_meals(self):
        self.params.update(client_id='eda-chatgpt', redirect_uri=CALLBACK)
        for changes in (dict(scope='eda:access eda:data eda:fatsecret'),
                        dict(resource=LAVKA, scope='eda:lavka'),
                        dict(redirect_uri=CALLBACK + '/other')):
            self.assertEqual(self.web.get('/auth', params={**self.params, **changes}).status_code, 400)
        self.verify_flow('password')

    def test_refresh_eda(self):
        self.check_refresh('eda-chatgpt', MAIN, 'eda:access eda:data offline_access')

    def test_refresh_lavka(self):
        self.check_refresh(CLIENT, LAVKA, 'eda:lavka offline_access')

    def check_refresh(self, client, resource, scope):
        self.params.update(client_id=client, redirect_uri=CALLBACK, resource=resource, scope=scope)
        form = self.grant('password')
        first, second = random_id(), random_id()
        with patch('oauth.RefreshStore.issue', return_value=first) as issue:
            pair = self.web.post('/token', data=form).json()
            issue.assert_called_once_with(client, resource, scope, self.expected_id, EMAIL)
            self.assertTrue(pair.get('refresh_token') == first)
        data = dict(client_id=client, grant_type='refresh_token', refresh_token=first)

        def rotate(token, cid, target, requested, issuer, valid):
            self.assertTrue(token == first and cid == client and target is None and requested is None)
            self.assertTrue(valid(resource, scope, self.expected_id, EMAIL))
            self.assertFalse(valid(resource, scope, self.expected_id, 'other@example.org'))
            return resource, scope, self.expected_id, EMAIL, second

        with patch('oauth.RefreshStore.rotate', side_effect=rotate):
            response = self.web.post('/token', data=data)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            renewed = response.json()
            self.assertTrue(renewed.get('refresh_token') == second)
            self.assertTrue(pair['access_token'] != renewed['access_token'])
            key = jwt.PyJWK(self.web.get('/jwks').json()['keys'][0]).key
            claims = jwt.decode(renewed['access_token'], key, algorithms=['RS256'], audience=resource)
            self.assertEqual(claims['exp']-claims['iat'], 600)
            self.assertEqual((claims['client_id'], claims['scope']), (client, scope))
        with patch('oauth.RefreshStore.rotate', return_value=None):
            self.assertEqual(self.web.post('/token', data=data).json(), {'error': 'invalid_grant'})

    def test_offline_scope_restrictions(self):
        self.params.update(scope='eda:access offline_access')
        self.assertEqual(self.web.get('/auth', params=self.params).status_code, 400)
        self.params.update(client_id=CLIENT, redirect_uri=CALLBACK, scope='offline_access')
        self.assertEqual(self.web.get('/auth', params=self.params).status_code, 400)

    def test_discovery(self):
        for path in ('oauth-authorization-server', 'openid-configuration'):
            meta = self.web.get('/.well-known/'+path).json()
            self.assertIn('refresh_token', meta['grant_types_supported'])
            self.assertIn('offline_access', meta['scopes_supported'])
            self.assertEqual(meta['issuer'], ISSUER)
            self.assertEqual(meta['jwks_uri'], ISSUER+'/jwks')
            self.assertEqual(meta['code_challenge_methods_supported'], ['S256'])

    def test_reject_invalid_requests(self):
        for changes in (dict(resource=LAVKA, scope='eda:lavka'), dict(scope='eda:lavka'),
                        dict(redirect_uri=ISSUER+'/other'), dict(code_challenge_method='plain'),
                        dict(code_challenge=''), dict(resource='https://other.example/mcp')):
            self.assertEqual(self.web.get('/auth', params={**self.params, **changes}).status_code, 400)
        uid = self.begin()
        self.assertEqual(self.web.post('/login', data=dict(uid=uid, action='allow')).status_code, 400)
        self.assertEqual(self.post(uid, 'allow').status_code, 400)
        self.assertEqual(self.post(uid, 'password', email=EMAIL, password='wrong').status_code, 401)

    def test_account_revokes_identity(self):
        self.grant('password')
        key = self.web.cookies.get(SESSION)
        data = dict(revoke_session=key)
        self.assertEqual(self.web.post('/session/end', data=data).status_code, 400)
        self.assertIn('uid', self.web.get('/session/end').text)
        self.web.cookies.clear()
        for _ in range(2):
            self.assertEqual(self.web.post('/session/end', headers=ORIGIN, data=data).status_code, 204)
        self.web.cookies.set(SESSION, key)
        self.begin()  # Even a saved copy must lead to the password form.

    def test_password_limits(self):
        uid = self.begin()
        with patch.object(Accounts, 'authenticate', return_value=None) as verify:
            for _ in range(6):
                self.assertEqual(self.post(uid, 'password', email=EMAIL).status_code, 401)
            blocked = self.post(self.begin(), 'password', email=' ' + EMAIL.upper())
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(verify.call_count, 6)
            self.assertEqual(self.post(self.begin(), 'password', email='other@example.org').status_code, 401)

    def test_limiter_windows(self):
        attempts = PasswordAttempts()
        for i in range(20):
            self.assertTrue(attempts.reserve(0, str(i), str(i), '192.0.2.1'))
        self.assertFalse(attempts.reserve(59, 'new', 'new', 'x, 192.0.2.1'))
        self.assertTrue(attempts.reserve(59, 'new', 'new', '192.0.2.2'))
        self.assertTrue(attempts.reserve(60, 'new', 'new', '192.0.2.1'))
        attempts = PasswordAttempts()
        for i in range(120):
            self.assertTrue(attempts.reserve(0, str(i), str(i // 10), ''))
            if i == 9:
                self.assertFalse(attempts.reserve(0, 'next', '0', ''))
        self.assertFalse(attempts.reserve(1, 'extra', 'extra', ''))

    def test_logout(self):
        self.grant('password')
        uid = csrf(self.web.get('/session/end'))
        self.web.post('/session/end', headers=ORIGIN, data=dict(uid=uid))
        self.begin()

    def test_google_nonce(self):
        params = self.start_social('google')
        self.external_params['nonce'] = 'wrong'
        self.assertEqual(self.web.get('/login/google', params=params).status_code, 400)

    def test_yandex_client(self):
        self.yandex_client = 'wrong'
        params = self.start_social('yandex')
        self.assertEqual(self.web.get('/login/yandex', params=params).status_code, 400)

    def invited_flow(self, provider, address):
        self.subject = 'new-guest'
        self.expected_email = address
        self.expected_id = 'social:' + binding(self.config, 'social:' + provider, self.subject)
        with patch('accounts.psycopg.connect') as connect:
            cursor = connect.return_value.__enter__.return_value.execute
            cursor.return_value.fetchone.side_effect = [(None,), (True,)]
            self.verify_flow(provider)
            self.assertEqual(cursor.call_args.args[1], (ISSUER, address, self.expected_id))
        self.assertIn('email', self.external_params['scope'])
        self.assertNotIn(address, Accounts(self.config).emails)

    def test_invited_google(self):
        self.profile = dict(email='Guest@Gmail.com', email_verified=True)
        self.invited_flow('google', 'guest@gmail.com')

    def test_invited_yandex(self):
        self.profile = dict(default_email='guest@yandex.ru', emails=['guest@yandex.ru'])
        self.invited_flow('yandex', 'guest@yandex.ru')

    def test_email_trust(self):
        for flag in (False, 'true', 1, None):
            self.assertIsNone(social.trusted_email('google', dict(email='a@gmail.com', email_verified=flag)))
        external = dict(email='a@example.org', email_verified=True)
        self.assertIsNone(social.trusted_email('google', external))
        self.assertEqual(social.trusted_email('google', dict(external, hd='example.org')), 'a@example.org')
        self.assertIsNone(social.trusted_email('yandex', dict(default_email=EMAIL, emails=[EMAIL])))
        self.assertIsNone(social.trusted_email('yandex', dict(default_email='a@ya.ru', emails=[])))
        with patch('accounts.psycopg.connect') as connect:
            connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (None,)
            self.assertIsNone(Accounts(self.config).invited('google', 'other', EMAIL, ISSUER, random_id()))
            self.assertEqual(connect.return_value.__enter__.return_value.execute.call_count, 1)

    def link_setup(self, guest=False):
        config = copy.deepcopy(self.config)
        user = config['users'][0]
        del user['google'], user['yandex']
        self.configure(config)
        self.assertEqual(self.web.get(PATH).headers['location'], '/account')
        self.set_account()
        self.subject = 'new'
        self.profile = dict(email='new@gmail.com', email_verified=True)
        self.account = dict(id=user['id'], email=EMAIL, links={}, versions={})
        if guest:
            self.account.update(id=Accounts(config).candidate('yandex', 'first'), email='first@ya.ru')
        self.methods = self.enterContext(patch.object(Accounts, 'methods', return_value=self.account))

    def set_account(self):
        self.web.cookies.set(ACCOUNT, str(uuid4()) + '.' + random_id(),
                             domain=urlsplit(ISSUER).hostname, path='/')

    def link_post(self, action, uid=None, **extra):
        return self.web.post(PATH, headers=ORIGIN, data=dict(
            uid=uid or csrf(self.web.get(PATH)), action=action, **extra))

    def choose(self, provider, *, replace=False):
        response = self.link_post('replace-' + provider if replace else provider)
        self.external_params = query(response)
        if provider == 'google':
            self.assertEqual(self.external_params['prompt'], 'select_account')
        else:
            self.assertEqual(self.external_params['force_confirm'], 'yes')
        return dict(state=self.external_params['state'], code=random_id())

    def writes(self):
        return [call.args[-1] for call in self.methods.call_args_list if call.args[-1]]

    def test_first_link_immediate_and_login(self):
        self.link_setup()
        view = self.web.get(PATH)
        self.assertEqual(view.headers['referrer-policy'], 'same-origin')
        uid = csrf(view)
        self.assertEqual(self.web.post(PATH, data=dict(uid=uid, action='google')).status_code, 400)
        self.assertEqual(self.link_post('replace-google').status_code, 400)
        self.assertEqual(self.link_post('google', 'incorrect').status_code, 400)
        self.assertEqual(self.link_post('password', password=PASSWORD).status_code, 400)
        params = self.choose('google')
        for path, state in [('/login/google', 'bad'), ('/login/yandex', params['state'])]:
            self.assertEqual(self.web.get(path, params=dict(params, state=state)).status_code, 400)
        self.assertEqual(self.web.get('/login/google', params=params).headers['location'], PATH)
        expected, pending = self.methods.call_args.args[-2:]
        self.assertEqual(expected, self.expected_id)
        self.assertEqual(pending['email'], 'new@gmail.com')
        self.assertEqual(pending['candidate'], Accounts(self.config).candidate('google', 'new'))
        self.assertNotIn('previous', pending)
        self.assertEqual(self.web.get('/login/google', params=params).status_code, 400)
        view = self.web.get(PATH)
        self.assertIn('new@gmail.com', view.text)
        self.assertIn(EMAIL, view.text)
        self.assertNotIn(SESSION, self.web.cookies)
        self.assertEqual(self.link_post('allow', uid).status_code, 400)
        self.assertEqual(self.link_post('allow', csrf(view)).status_code, 400)
        self.assertEqual(len(self.writes()), 1)
        with patch('accounts.psycopg.connect') as connect:
            cursor = connect.return_value.__enter__.return_value.execute
            cursor.return_value.fetchone.return_value = (self.account,)
            self.verify_flow('google')
            self.assertEqual(cursor.call_count, 1)

    def test_primary_social_link(self):
        self.link_setup(guest=True)
        self.assertEqual(self.link_post('yandex').status_code, 400)
        self.web.get('/login/google', params=self.choose('google'))
        self.assertEqual(self.writes()[0]['email'], 'new@gmail.com')
        uid = csrf(self.web.get(PATH))
        self.account['links']['google'] = 'new@gmail.com'
        self.account['versions']['google'] = 'v1'
        self.assertEqual(self.link_post('replace-google', uid).status_code, 400)

    def test_guest_google_primary_is_not_replaceable(self):
        self.link_setup(guest=True)
        self.account.update(id=Accounts(self.config).candidate('google', 'first'), email='first@gmail.com')
        self.assertEqual(self.link_post('google').status_code, 400)
        self.profile = dict(default_email='new@ya.ru', emails=['new@ya.ru'])
        self.web.get('/login/yandex', params=self.choose('yandex'))
        self.assertEqual(self.writes()[0]['email'], 'new@ya.ru')

    def test_yandex_conflict_and_cancellation(self):
        self.link_setup()
        params = self.choose('yandex')
        self.web.get('/login/yandex', params=dict(state=params['state'], error='access_denied'))
        self.assertEqual(self.web.get('/login/yandex', params=params).status_code, 400)
        self.assertEqual(self.link_post('allow').status_code, 400)
        self.assertFalse(self.writes())
        self.profile = dict(default_email='new@ya.ru', emails=['new@ya.ru'])
        self.methods.side_effect = lambda *args: None if args[-1] else self.account
        self.web.get('/login/yandex', params=self.choose('yandex'))
        self.assertEqual(self.writes()[0]['email'], 'new@ya.ru')
        self.assertIn('уже занят', self.web.get(PATH).text)
        self.assertNotIn(SESSION, self.web.cookies)

    def test_replacement_requires_password_for_each_change(self):
        self.link_setup()
        self.account.update(links={'google': 'old@gmail.com'}, versions={'google': 'v1'})
        self.assertEqual(self.link_post('google').status_code, 400)
        self.web.get('/login/google', params=self.choose('google', replace=True))
        view = self.web.get(PATH)
        self.assertIn('new@gmail.com', view.text)
        self.assertFalse(self.writes())
        self.link_post('allow', csrf(view), password='wrong')
        self.assertIn('Проверьте пароль', self.web.get(PATH).text)
        self.assertFalse(self.writes())
        self.assertEqual(self.link_post('allow', csrf(view), password=PASSWORD).status_code, 400)
        self.link_post('allow', password=PASSWORD, email='injected@gmail.com')
        change, = self.writes()
        self.assertEqual((change['previous'], change['email']), ('v1', 'new@gmail.com'))
        self.web.get('/login/google', params=self.choose('google', replace=True))
        self.link_post('allow')
        self.assertEqual(self.link_post('cancel').status_code, 303)
        self.assertEqual(len(self.writes()), 1)

    def test_stale_replacement_does_not_save(self):
        self.link_setup()
        self.account.update(links={'yandex': 'old@ya.ru'}, versions={'yandex': 'v1'})
        self.profile = dict(default_email='new@ya.ru', emails=['new@ya.ru'])
        self.web.get('/login/yandex', params=self.choose('yandex', replace=True))
        uid = csrf(self.web.get(PATH))
        self.account['versions']['yandex'] = 'v2'
        self.assertEqual(self.link_post('allow', uid, password=PASSWORD).status_code, 400)
        self.assertFalse(self.writes())

    def test_registered_method_cannot_be_replaced(self):
        config = copy.deepcopy(self.config)
        del config['users'][0]['yandex']
        self.configure(config)
        self.set_account()
        account = dict(id=self.expected_id, email=EMAIL, links={})
        with patch('accounts.psycopg.connect') as connect:
            connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (account,)
            self.assertEqual(self.link_post('replace-google').status_code, 400)
            self.assertEqual(self.link_post('google').status_code, 400)
            self.assertEqual(self.link_post('yandex').status_code, 303)
            self.assertEqual(account['links'], {'google': None})

    def test_link_dies_with_session_or_ticket(self):
        self.link_setup()
        self.profile['email_verified'] = False
        self.web.get('/login/google', params=self.choose('google'))
        self.assertEqual(self.link_post('allow').status_code, 400)
        self.profile['email_verified'] = True
        params = self.choose('google')
        self.set_account()
        self.assertEqual(self.web.get('/login/google', params=params).status_code, 400)
        params = self.choose('google')
        self.web.cookies.delete(TICKET)
        self.assertEqual(self.web.get('/login/google', params=params).status_code, 400)
        uid = csrf(self.web.get(PATH))
        self.methods.return_value = None
        self.assertEqual(self.link_post('google', uid).status_code, 403)
        self.assertFalse(self.writes())

    def test_no_invitation(self):
        self.subject = 'new-guest'
        self.profile = dict(email='guest@gmail.com', email_verified=True)
        with patch('accounts.psycopg.connect') as connect:
            connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (False,)
            params = self.start_social('google')
            response = self.web.get('/login/google', params=params)
        self.assertRegex(response.text, r'<code>[^<]+</code>')
        self.assertNotIn(SESSION, self.web.cookies)

    def test_unbound(self):
        self.subject = 'not-linked'
        params = self.start_social('google')
        response = self.web.get('/login/google', params=params)
        self.assertRegex(response.text, r'<code>[^<]+</code>')
        self.assertIn('name="uid"', self.web.get('/login').text)

    def test_configuration(self):
        self.assertFalse(social.providers({}))
        with self.assertRaises(ValueError):
            social.providers({'GOOGLE_CLIENT_ID':'google'})
        for extra in (dict(verifiedByAdmin=False), dict(yandex=self.user['google'])):
            config = copy.deepcopy(self.config)
            config['users'][0].update(extra)
            with self.assertRaises(ValueError):
                Accounts(config)
