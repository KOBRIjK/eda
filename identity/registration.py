"""Exchange a mailed invitation for a short-lived form. Only the final POST claims it."""
import hashlib
import hmac
import re
import secrets

import psycopg
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse

from accounts import random_id
from oauth import FLOW_COOKIE, ISSUER, Temporary, unique

PATH = '/auth/register'
TICKET = '__Host-eda-registration'
TTL = 900
INVALID = 'Ссылка недействительна или уже использована. Войдите в Eda или попросите новое приглашение.'


class Registration:
    def __init__(self, login, template):
        self.login = login
        self.accounts = login.issuer.accounts
        self.template = template
        self.tickets = Temporary(TTL)

    def page(self, status=200, **values):
        return HTMLResponse(self.template.render(**values), status)

    async def handle(self, request):
        if request.method == 'GET':
            request.state.registration_nonce = secrets.token_hex(16)
            return self.page(nonce=request.state.registration_nonce)
        form = await request.form()
        if not unique(form):
            return self.page(400, error=INVALID)
        try:
            if set(form) == {'code'}:
                return await self.open_link(request, form['code'].strip())
            return await self.finish(request, form)
        except psycopg.Error:
            return self.page(503, error='Регистрация временно недоступна. Откройте ссылку из письма позже.')

    async def open_link(self, request, code):
        # Also accept pasting the whole link when the email reader drops its fragment.
        code = code.removeprefix(ISSUER + PATH + '#')
        if not re.fullmatch('[a-f0-9]{64}', code):
            return self.page(400, error=INVALID)
        proof = hashlib.sha256(code.encode()).digest()
        limited = self.login.password_limit(request, proof, proof.hex())
        if limited:
            return limited
        email = await run_in_threadpool(self.accounts.registration_email,
                                        self.login.identity_password, ISSUER, proof)
        if not email:
            return self.page(400, error=INVALID)
        entry = dict(email=email, csrf=random_id(), proof=proof)
        ticket = self.tickets.put(entry)
        response = self.page(email=email, csrf=entry['csrf'])
        response.set_cookie(TICKET, ticket, max_age=TTL, secure=True, httponly=True, samesite='strict')
        return response

    async def finish(self, request, form):
        ticket = request.cookies.get(TICKET)
        entry = self.tickets.get(ticket)
        if (not entry or set(form) != {'uid', 'password', 'repeat'}
                or not hmac.compare_digest(entry['csrf'].encode(), form['uid'].encode())):
            return self.page(400, error=INVALID)
        password = form['password']
        if not 14 <= len(password) <= 256 or password != form['repeat']:
            return self.page(400, email=entry['email'], csrf=entry['csrf'],
                             error='Введите одинаковый пароль длиной от 14 до 256 символов.')
        limited = self.login.password_limit(request, ticket, entry['email'])
        if limited:
            return limited
        self.tickets.get(ticket, consume=True)
        async with self.login.slots:
            user = await run_in_threadpool(self.accounts.register, self.login.identity_password,
                                           ISSUER, entry['proof'], entry['email'], password)
        if not user:
            return self.page(400, error=INVALID)
        # Do not continue an unrelated client's authorization in this browser.
        self.login.issuer.flows.get(request.cookies.get(FLOW_COOKIE), consume=True)
        response = self.page(registered=True, email=user['email'])
        for name in (TICKET, FLOW_COOKIE):
            response.delete_cookie(name, secure=True, httponly=True)
        return self.login.signed_in(None, user, response)
