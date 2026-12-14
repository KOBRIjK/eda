"""Browser-only account linking. Never pass OAuth parameters through MCP."""
import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
from cryptography.fernet import Fernet
from starlette.responses import HTMLResponse, RedirectResponse

from .client import FatSecretClient
from .config import profile_settings

START = '/fatsecret/connect'
LOGIN = '/fatsecret/login'
CALLBACK = '/fatsecret/callback'
COOKIE = '__Host-eda-link'
TTL = 600


@dataclass(frozen=True)
class LinkSettings:
    client_id: str
    authorize_url: str
    token_url: str

    def validate(self, issuer):
        from eda_invites import https_url
        if not self.client_id.strip():
            raise ValueError('Browser client ID required')
        for endpoint in (self.authorize_url, self.token_url):
            if urlsplit(https_url(endpoint)).netloc != urlsplit(issuer).netloc:
                raise ValueError('Browser login endpoints must belong to the configured issuer')


def page(message, *, start=False, status=200):
    button = ('<form method="post" action="/fatsecret/connect">'
              '<button>Войти в Eda и подключить FatSecret</button></form>') if start else ''
    return HTMLResponse(f"""<!doctype html><html lang="ru"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Подключение FatSecret · Eda</title>
        <style>body{{margin:12vh auto;padding:24px;max-width:31rem;background:#f6f7f1;
        font:18px/1.5 system-ui;color:#163e32}}h1{{line-height:1.15}}button{{padding:14px 20px;
        border:0;border-radius:10px;background:#125440;color:white;font:inherit;cursor:pointer}}</style>
        <strong>Eda</strong><h1>Подключение FatSecret</h1><p>{message}</p>{button}</html>""",
        status_code=status)


def single(request, name):
    values = request.query_params.getlist(name)
    if len(values) != 1 or not values[0] or len(values[0]) > 4096:
        raise ValueError('Invalid callback')
    return values[0]


class BrowserLogin:
    callback = LOGIN
    cookie = COOKIE

    def __init__(self, access, settings: LinkSettings):
        settings.validate(access.settings.issuer)
        self.access = access
        self.settings = settings
        self.cipher = Fernet(Fernet.generate_key())

    def redirect(self, url, **session):
        sealed = self.cipher.encrypt(json.dumps(session).encode()).decode()
        if len(sealed) > 3700:
            raise ValueError('Invalid session size')
        response = RedirectResponse(url, status_code=303)
        response.set_cookie(self.cookie, sealed, secure=True, httponly=True, samesite='lax',
                            max_age=TTL, path='/')
        return response

    def start(self):
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        params = dict(response_type='code', client_id=self.settings.client_id,
                      redirect_uri=self.access.origin + self.callback, resource=self.access.settings.resource,
                      scope=' '.join(self.access.scopes), state=state,
                      code_challenge=challenge, code_challenge_method='S256')
        return self.redirect(self.settings.authorize_url + '?' + urlencode(params),
                             stage=self.callback, state=state, verifier=verifier)

    def exchange(self, request, session):
        if not secrets.compare_digest(single(request, 'state'), session['state']):
            raise PermissionError
        if 'iss' in request.query_params and single(request, 'iss') != self.access.settings.issuer:
            raise PermissionError
        response = httpx.post(self.settings.token_url, timeout=10, follow_redirects=False, data={
            'grant_type': 'authorization_code', 'client_id': self.settings.client_id,
            'redirect_uri': self.access.origin + self.callback, 'code': single(request, 'code'),
            'code_verifier': session['verifier'], 'resource': self.access.settings.resource})
        response.raise_for_status()
        return self.access.verify(response.json()['access_token'],
                                  browser_client=self.settings.client_id, with_expiry=True)


class BrowserLink(BrowserLogin):
    def login(self, request, session):
        identity, allowed, _ = self.exchange(request, session)
        if not allowed:
            raise PermissionError
        profile = self.access.admit(*identity)
        if profile is None:
            raise PermissionError
        return self.begin(profile)

    def begin(self, profile, *, account=False):
        from eda_state import fatsecret_profile, pending_link
        from eda_users import as_user

        with as_user(profile, data_dsn=self.access.data_dsn):
            state = fatsecret_profile()
            if state['token'] is not None:
                return page('Аккаунт уже подключён. Существующая привязка сохранена.')
            client = FatSecretClient(profile_settings(state))
            grant, url = client.request_authorization(self.access.origin + CALLBACK)
            nonce = secrets.token_urlsafe(32)
            pending_link(hashlib.sha256(nonce.encode()).digest())
            return self.redirect(url, stage=CALLBACK, profile=str(profile), nonce=nonce, grant=grant, account=account)

    def finish(self, request, session):
        from eda_state import fatsecret_profile, pending_link, save_fatsecret_token
        from eda_users import as_user

        if not secrets.compare_digest(single(request, 'oauth_token'), session['grant']['oauth_token']):
            raise PermissionError
        verifier = single(request, 'oauth_verifier')
        with as_user(UUID(session['profile']), data_dsn=self.access.data_dsn):
            # Commit consumption before the external exchange. A replay cannot send it again.
            pending_link(hashlib.sha256(session['nonce'].encode()).digest(), consume=True)
            state = fatsecret_profile()
            if state['token'] is not None:
                return page('Аккаунт уже подключён. Существующая привязка сохранена.')
            client = FatSecretClient(profile_settings(state))
            token = client.exchange_authorization(session['grant'], verifier)
            save_fatsecret_token(token)
        if session.get('account'):
            return RedirectResponse('/account', status_code=303)
        return page('FatSecret подключён. Вернитесь в чат и проверьте статус подключения.')

    def handle(self, request):
        path = request.scope['path']
        try:
            if path == START and request.method == 'GET':
                result = page('Войдите под тем же аккаунтом Eda, что и в чате. Затем разрешите '
                              'доступ к своему дневнику и весу на сайте FatSecret. '
                              'Не отправляйте ссылки и коды в чат.', start=True)
            elif path == START and request.method == 'POST' and request.headers.get('origin') == self.access.origin:
                result = self.start()
            elif request.method == 'GET' and path in (LOGIN, CALLBACK):
                session = json.loads(self.cipher.decrypt(request.cookies[COOKIE].encode(), ttl=TTL))
                if session['stage'] != path or 'error' in request.query_params:
                    raise PermissionError
                result = self.login(request, session) if path == LOGIN else self.finish(request, session)
            else:
                raise PermissionError
        except Exception:
            result = page('Подключение не подтверждено. Проверьте статус в Eda. Если аккаунт '
                          'ещё не подключён, начните заново.', status=400)
        if path == CALLBACK or (path == LOGIN and result.status_code != 303):
            result.delete_cookie(COOKIE, secure=True, httponly=True, samesite='lax', path='/')
        result.headers.update({'Cache-Control': 'no-store',
                               'Referrer-Policy': 'same-origin' if path == START else 'no-referrer',
                               'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; "
                               "frame-ancestors 'none'; base-uri 'none'; "
                               f"form-action 'self' {self.settings.authorize_url}",
                               'X-Content-Type-Options': 'nosniff'})
        return result
