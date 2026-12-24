"""Manage social logins from a live web session, independently of OAuth client grants."""
import hashlib
import hmac
import time

import httpx
import jwt
import psycopg
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse

import social
from accounts import binding, random_id
from oauth import ISSUER, Temporary, unique

PATH = '/auth/links'
ACCOUNT = '__Host-eda-account'
TICKET = '__Host-eda-link-method'
TTL = 600
EXPIRED = 'Подтверждение устарело. Откройте способы входа заново.'
CONFLICT = 'Этот способ входа уже занят. Выберите другой аккаунт.'
UNAVAILABLE = 'Сейчас не удалось проверить способы входа. Попробуйте позже.'


def session_hash(request):
    sid = request.cookies.get(ACCOUNT)
    # Account.sign_in issues a UUID, a dot and a 32-byte URL-safe secret.
    if sid and sid.isascii() and len(sid) == 36 + 1 + 43:
        return hashlib.sha256(sid.encode()).digest()


def primary_method(account):
    # Only the original, provider-verified invitation address identifies the
    # reserved slot. Authentication always checks the provider subject as well.
    if account['id'].startswith('social:'):
        return 'yandex' if account['email'].rsplit('@', 1)[-1] in social.YANDEX_DOMAINS else 'google'


class Linking:
    def __init__(self, login, page):
        self.login = login
        self.accounts = login.issuer.accounts
        self.page = page
        self.tickets = Temporary(TTL)

    def failure(self, message, status=400):
        response = self.page('links', error=message)
        response.status_code = status
        return response

    def flow(self, request):
        flow = self.tickets.get(request.cookies.get(TICKET))
        if flow and flow['session'] == session_hash(request):
            return flow

    async def profile(self, session, expected=None, pending=None):
        return await run_in_threadpool(self.accounts.methods, self.login.identity_password,
                                       ISSUER, session, expected, pending)

    async def handle(self, request):
        session = session_hash(request)
        if not session:
            return RedirectResponse('/account', 303)
        if not self.login.identity_password:
            return self.failure(UNAVAILABLE, 503)
        try:
            account = await self.profile(session)
            if not account:
                return self.failure('Войдите в личный кабинет заново.', 403)
            if request.method == 'POST':
                return await self.submit(request, account)
        except psycopg.Error:
            return self.failure(UNAVAILABLE, 503)
        flow = self.flow(request)
        if not flow or flow['id'] != account['id']:
            flow = dict(session=session, id=account['id'], email=account['email'], csrf=random_id())
            ticket = self.tickets.put(flow)
        else:
            ticket = request.cookies[TICKET]
        pending = flow.get('pending')
        if pending and pending['previous'] != account['versions'].get(pending['name']):
            flow.pop('pending')
            flow['error'] = EXPIRED
        response = self.page('links', account=account, providers=list(self.login.providers),
                             password=self.accounts.has_password(account['id']),
                             primary=primary_method(account),
                             pending=flow.get('pending'), csrf=flow['csrf'],
                             error=flow.pop('error', None), notice=flow.pop('notice', None))
        response.set_cookie(TICKET, ticket, max_age=TTL, secure=True, httponly=True, samesite='lax')
        return response

    async def save(self, flow, link):
        try:
            saved = await self.profile(flow['session'], flow['id'], link)
        except psycopg.Error:
            return self.failure(UNAVAILABLE, 503)
        if saved:
            flow['notice'] = 'Готово. Теперь можно входить через ' + link['email'] + '.'
        else:
            flow['error'] = CONFLICT
        return RedirectResponse(PATH, 303)

    async def submit(self, request, account):
        form = await request.form()
        flow = self.flow(request)
        if (not flow or not unique(form) or flow['id'] != account['id']
                or not hmac.compare_digest(form.get('uid', '').encode(), flow['csrf'].encode())):
            return self.failure(EXPIRED)
        # Consume the form before any I/O. Old tabs cannot replace a different account.
        flow['csrf'] = random_id()
        flow.pop('social', None)
        action = form.get('action', '')
        pending = flow.pop('pending', None)
        if pending:
            if action == 'cancel':
                return RedirectResponse(PATH, 303)
            if (action != 'allow' or not self.accounts.has_password(account['id'])
                    or not account['links'].get(pending['name'])
                    or pending['previous'] != account['versions'].get(pending['name'])):
                return self.failure(EXPIRED)
            revision = flow['csrf']
            user, limited = await self.login.check_password(
                request, request.cookies[TICKET], account['email'], form.get('password', ''))
            if self.flow(request) is not flow or revision != flow['csrf']:
                return self.failure(EXPIRED)
            if limited:
                return limited
            if user and user['id'] == account['id']:
                return await self.save(flow, pending)
            flow['pending'] = pending
            flow['error'] = 'Проверьте пароль Eda.'
            return RedirectResponse(PATH, 303)

        name = action.removeprefix('replace-')
        if name not in self.login.providers or name == primary_method(account):
            return self.failure(EXPIRED)
        replacing = action != name
        if replacing:
            if (not self.accounts.has_password(account['id']) or not account['links'].get(name)
                    or not account.get('versions', {}).get(name)):
                return self.failure(EXPIRED)
        elif name in account['links']:
            return self.failure(EXPIRED)
        flow['social'], url = social.start(name, self.login.providers[name][0],
                                           request_email=True, choose=True)
        if replacing:
            flow['social']['previous'] = account['versions'][name]
        return RedirectResponse(url, 303)

    async def callback(self, request):
        flow = self.flow(request)
        pending = flow and flow.get('social')
        q = request.query_params
        if not pending or pending['state'] != q.get('state'):
            return None  # The ordinary sign-in flow has its own cookie and state.
        name = request.path_params['provider']
        if (not unique(q) or name != pending['name'] or time.monotonic() >= pending['expires']):
            return self.failure(EXPIRED)
        del flow['social']
        flow['csrf'] = random_id()
        revision = flow['csrf']
        if 'error' in q or not q.get('code'):
            flow['error'] = 'Подтверждение отменено. Способы входа не изменились.'
            return RedirectResponse(PATH, 303)
        try:
            subject, email = await social.identify(pending, q['code'], self.login.providers[name],
                                                   self.login.transport)
        except (ValueError, KeyError, TypeError, jwt.PyJWTError, httpx.HTTPError):
            return self.failure(UNAVAILABLE)
        if self.flow(request) is not flow or revision != flow['csrf']:
            return self.failure(EXPIRED)
        candidate = self.accounts.candidate(name, subject)
        if not email:
            flow['error'] = 'Подтвердите основную почту у провайдера и разрешите доступ к её адресу.'
        elif (binding(self.accounts.config, name, subject) in self.accounts.links
              or (email in self.accounts.emails and email != flow['email'])):
            flow['error'] = CONFLICT
        else:
            link = dict(name=name, email=email, candidate=candidate)
            if 'previous' not in pending:
                # This path is INSERT-only, even if another tab just linked this provider.
                return await self.save(flow, link)
            flow['pending'] = dict(link, previous=pending['previous'])
        return RedirectResponse(PATH, 303)
