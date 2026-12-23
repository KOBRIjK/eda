import hmac
import asyncio
import os
from ipaddress import ip_address
import time
from collections import deque
from pathlib import Path

import httpx
import jwt
import psycopg
from jinja2 import Environment, FileSystemLoader
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

import social
from linking import Linking, PATH as LINKS_PATH
from accounts import Accounts, binding, load, random_id
from oauth import BROWSER, MAIN, FLOW_COOKIE, ISSUER, Issuer, Temporary, error, unique

SESSION = '__Host-eda-identity'
CONSENT = '__Host-eda-account-consent'
CONSENT_TTL = 180 * 86400
web_dir = Path(os.environ.get('EDA_WEB_DIR') or Path(__file__).resolve().parents[2] / 'eda-web')
template_dir = web_dir / 'website/frontend/templates/identity'
templates = Environment(loader=FileSystemLoader(template_dir), autoescape=True, auto_reload=False)
# Validate the complete set at startup, before accepting login requests.
templates.get_template('base.html')
pages = {kind: templates.get_template(f'{kind}.html')
         for kind in ('login', 'consent', 'unbound', 'logout', 'done', 'error', 'links')}


def page(kind, **kwargs):
    return HTMLResponse(pages[kind].render(**kwargs))


def account_request(flow):
    params = flow['params']
    return (flow['client'] == BROWSER and params.resource == MAIN
            and str(params.redirect_uri) == ISSUER + '/account/callback'
            and set(params.scopes) == {'eda:access', 'eda:data'})


class PasswordAttempts:
    """One worker. Reserve before awaiting the password check, bound memory by the global cap."""
    def __init__(self):
        self.recent = deque()

    def reserve(self, now, email, ticket, forwarded):
        while self.recent and self.recent[0][0] <= now - 60:
            self.recent.popleft()
        try:
            ip = ip_address(forwarded.rsplit(',', 1)[-1].strip())
        except ValueError:
            ip = None
        address = email.strip().lower()
        if (len(self.recent) >= 120
                or sum(a == address for _, a, _, _ in self.recent) >= 6
                or sum(t == ticket for _, _, t, _ in self.recent) >= 10
                or (ip and sum(i == ip for _, _, _, i in self.recent) >= 20)):
            return False
        self.recent.append((now, address, ticket, ip))
        return True


class Login:
    def __init__(self, issuer, env, transport):
        self.issuer = issuer
        self.providers = social.providers(env)
        self.transport = transport
        self.identity_password = env.get('EDA_IDENTITY_PASSWORD')
        self.sessions = Temporary(1800)
        self.attempts = PasswordAttempts()
        self.slots = asyncio.Semaphore(2)
        self.linking = Linking(self, page)

    def consent_value(self, session, expires):
        key = self.issuer.accounts.config['cookieKey'].encode()
        message = f'account-consent-v1:{session[0]}:{session[2]}:{expires}'.encode()
        return f'{expires}.' + hmac.digest(key, message, 'sha256').hex()

    def remembered(self, request, session):
        value = request.cookies.get(CONSENT, '')
        expires, _, _ = value.partition('.')
        return (value.isascii() and len(expires) == 10 and expires.isdecimal()
                and time.time() < int(expires)
                and hmac.compare_digest(value, self.consent_value(session, expires)))

    def signed_in(self, flow, user, response):
        flow['subject'], flow['email'] = user['id'], user['email']
        flow['csrf'] = random_id()
        flow.pop('social', None)
        sid = self.sessions.put((user['id'], random_id(), user['email']))
        response.set_cookie(SESSION, sid, max_age=1800, secure=True, httponly=True, samesite='lax')
        return response

    async def login(self, request):
        ticket = request.cookies.get(FLOW_COOKIE)
        flow = self.issuer.flows.get(ticket)
        if not flow:
            return RedirectResponse('/account', 303) if request.method == 'GET' else error()
        sid = request.cookies.get(SESSION)
        session = self.sessions.get(sid)
        if request.method == 'GET':
            if session:
                flow['subject'], flow['email'] = session[0], session[2]
                account = account_request(flow)
                if account and self.remembered(request, session):
                    self.issuer.flows.get(ticket, consume=True)
                    return self.issuer.finish(flow, True)
                params = flow['params']
                if 'offline_access' in params.scopes:
                    notice = 'Продлевать доступ до 180 дней при перерывах меньше 30 дней'
                    scopes = [notice if s == 'offline_access' else s for s in params.scopes]
                    flow = dict(flow, params=params.model_copy(update={'scopes': scopes}))
                return page('consent', flow=flow, email=session[2])
            return page('login', flow=flow, providers=self.providers)

        form = await request.form()
        if not unique(form) or form.get('uid') != flow['csrf']:
            return error()
        action = form.get('action')
        if action in ('cancel', 'allow'):
            if action == 'allow' and (not session or (flow.get('subject'), flow.get('email')) != (session[0], session[2])):
                return error()
            if self.issuer.flows.get(ticket, consume=True) is not flow:
                return error()
            response = self.issuer.finish(flow, action == 'allow')
            if action == 'allow' and account_request(flow):
                value = self.consent_value(session, int(time.time()) + CONSENT_TTL)
                response.set_cookie(CONSENT, value, max_age=CONSENT_TTL, secure=True,
                                    httponly=True, samesite='lax')
            return response
        if action == 'switch':
            self.sessions.get(sid, consume=True)
            flow.pop('subject', None)
            flow.pop('email', None)
            flow['csrf'] = random_id()
            return RedirectResponse('/login', 303)
        if action in self.providers:
            flow['social'], url = social.start(
                action, self.providers[action][0], request_email=bool(self.identity_password))
            return RedirectResponse(url, 303)
        if action != 'password':
            return error()
        user, limited = await self.check_password(
            request, ticket, form.get('email', ''), form.get('password', ''))
        if limited:
            return limited
        if not user:
            response = page('login', flow=flow, providers=self.providers, failed=True)
            response.status_code = 401
            return response
        return self.signed_in(flow, user, RedirectResponse('/login', 303))

    async def check_password(self, request, ticket, email, password):
        if self.slots.locked() or not self.attempts.reserve(
                time.monotonic(), email, ticket, request.headers.get('x-eda-client-ip', '')):
            return None, HTMLResponse('Слишком много попыток. Повторите через минуту.', 429,
                                      headers={'Retry-After': '60'})
        async with self.slots:
            return await run_in_threadpool(self.issuer.accounts.authenticate, email, password), None

    async def callback(self, request):
        linked = await self.linking.callback(request)
        if linked is not None:
            return linked
        flow = self.issuer.flows.get(request.cookies.get(FLOW_COOKIE))
        provider = request.path_params['provider']
        pending = flow and flow.get('social')
        q = request.query_params
        if (not pending or not unique(q) or not q.get('code') or 'error' in q
                or pending['name'] != provider or pending['state'] != q.get('state')
                or time.monotonic() >= pending['expires']):
            return error()
        del flow['social']
        subject, email = await social.identify(pending, q['code'], self.providers[provider], self.transport)
        code = binding(self.issuer.accounts.config, provider, subject)
        user = self.issuer.accounts.links.get(code)
        if not user:
            try:
                user = await run_in_threadpool(self.issuer.accounts.invited, provider, subject,
                                               email, ISSUER, self.identity_password)
            except psycopg.Error:
                return HTMLResponse('Вход временно недоступен. Попробуйте позже.', 503)
            if not user:
                return page('unbound', code=code)
        return self.signed_in(flow, user, RedirectResponse('/login', 303))

    async def logout(self, request):
        if request.method == 'POST':
            form = await request.form()
            # Back-channel logout proves possession of the random session secret.
            # Never use ambient browser cookies for this branch.
            if 'revoke_session' in form:
                key = form['revoke_session']
                if len(form.multi_items()) != 1 or len(key) != 43 or not key.isascii():
                    return error()
                self.sessions.get(key, consume=True)
                return Response(status_code=204)
        sid = request.cookies.get(SESSION)
        session = self.sessions.get(sid)
        if not session:
            return page('done')
        if request.method == 'GET':
            return page('logout', csrf=session[1])
        if form.get('uid') != session[1]:
            return error()
        self.sessions.get(sid, consume=True)
        self.issuer.flows.get(request.cookies.get(FLOW_COOKIE), consume=True)
        response = page('done')
        for cookie in (SESSION, FLOW_COOKIE):
            response.delete_cookie(cookie, secure=True, httponly=True)
        return response


def create_app(config, env=None, transport=None):
    env = os.environ if env is None else env
    issuer = Issuer(Accounts(config), env.get('EDA_IDENTITY_PASSWORD'))
    login = Login(issuer, env, transport)
    app = Starlette(routes=[
        Route('/auth', issuer.auth),
        Route(LINKS_PATH, login.linking.handle, methods=['GET', 'POST']),
        Route('/login', login.login, methods=['GET', 'POST']),
        Route('/login/{provider}', login.callback),
        Route('/session/end', login.logout, methods=['GET', 'POST']),
        Route('/token', issuer.token, methods=['POST']),
        Route('/jwks', issuer.jwks),
        Route('/.well-known/oauth-authorization-server', issuer.discovery),
        Route('/.well-known/openid-configuration', issuer.discovery),
    ])

    async def guard(request, call_next):
        try:
            if request.url.scheme + '://' + request.headers.get('host', '') != ISSUER:
                return error()
            if request.method == 'POST':
                if request.url.path != '/token' and request.headers.get('origin') != ISSUER:
                    return error()
                if request.headers.get('content-type', '').split(';')[0] != 'application/x-www-form-urlencoded':
                    return error()
                if len(await request.body()) > 16384:
                    return error()
            response = await call_next(request)
        except (ValueError, KeyError, TypeError, jwt.PyJWTError, httpx.HTTPError):
            response = page('error')
            response.status_code = 400
        response.headers.update({
            'Cache-Control': 'no-store',
            # no-referrer makes browsers send Origin: null on form POSTs.
            'Referrer-Policy': 'same-origin' if request.url.path in ('/login', '/session/end', LINKS_PATH) else 'no-referrer',
            'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
            'X-Content-Type-Options': 'nosniff',
        })
        return response

    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    return app


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(create_app(load('/private/config.json')), host='0.0.0.0', port=8006,
                proxy_headers=True, forwarded_allow_ips='*', access_log=False)
