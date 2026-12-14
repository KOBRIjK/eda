"""Browser-only account linking. Never pass OAuth parameters through MCP."""
import hashlib
import json
import secrets
from uuid import UUID

from starlette.responses import RedirectResponse

from fatsecret_connector.client import FatSecretClient
from fatsecret_connector.config import profile_settings

from .auth import BrowserLogin, TTL, single
from .rendering import render

START = '/fatsecret/connect'
LOGIN = '/fatsecret/login'
CALLBACK = '/fatsecret/callback'
COOKIE = '__Host-eda-link'


def page(message, *, start=False, status=200):
    return render('fatsecret', status, start=start, message=message)


class BrowserLink(BrowserLogin):
    callback = LOGIN
    cookie = COOKIE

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
