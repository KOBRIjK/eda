"""Server-rendered Eda account. Only the browser PKCE flow starts a session."""
import hashlib
import json
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qsl
from uuid import UUID

import anyio
import psycopg
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from psycopg.rows import dict_row
from starlette.responses import HTMLResponse, RedirectResponse, Response

from eda_invites import normalize_email
from eda_users import as_user, bind_user
from fatsecret_connector.link import BrowserLogin, COOKIE, TTL

ROOT = Path(__file__).parent
TEMPLATE = Environment(loader=FileSystemLoader(ROOT), autoescape=True,
                       undefined=StrictUndefined).get_template('page.html')
SESSION = '__Host-eda-account'
NOTICE = '__Host-eda-notice'
MAX_AGE = 1800
PAGES = {'/account': 'home', '/account/stock': 'stock', '/account/meals': 'meals',
         '/account/access': 'access'}
ACTIONS = {'invite', 'pause', 'resume', 'revoke'}
LIMIT = 25


def render(view, status=200, **values):
    return HTMLResponse(TEMPLATE.render(view=view, **values), status_code=status)


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def operation(c, sid, name, target=None):
    value = c.execute('SELECT eda_account(%s,%s,%s) AS result',
                      (name, target, digest(sid))).fetchone()['result']
    if value is None:
        raise PermissionError
    return value


def inventory(c, view, query, page):
    if view == 'stock':
        sql = """
            SELECT name, quantity, unit, location, expires_on, note FROM stock
            WHERE (quantity IS NULL OR quantity::numeric>0)
              AND strpos(lower(name || ' ' || location), lower(%s))>0
            ORDER BY expires_on NULLS LAST, name, id
        """
    else:
        sql = """
            SELECT name, grams, date, meal, note, (SELECT jsonb_agg(jsonb_build_object(
                'name', i.name, 'grams', i.grams::text, 'note', i.note) ORDER BY i.position)
                FROM meal_ingredients i WHERE i.meal_id=m.id) AS ingredients
            FROM meals m WHERE strpos(lower(name), lower(%s))>0
            ORDER BY updated_at DESC, id
        """
    return c.execute(sql + ' LIMIT %s OFFSET %s', (query, LIMIT+1, (page-1)*LIMIT)).fetchall()


class Account(BrowserLogin):
    callback = '/account/callback'
    cookie = '__Host-eda-login'

    async def handle(self, request):
        path = request.scope['path']
        if path == '/account/style.css' and request.method == 'GET':
            return Response((ROOT / 'style.css').read_bytes(), media_type='text/css')
        form = {}
        try:
            if request.method == 'POST':
                if request.headers.get('origin') != self.access.origin:
                    raise PermissionError
                if path != '/account/login':
                    if request.headers.get('content-type', '').split(';')[0] != 'application/x-www-form-urlencoded':
                        raise PermissionError
                    content = bytearray()
                    async for part in request.stream():
                        if len(content) + len(part) > 4096:
                            raise PermissionError
                        content.extend(part)
                    pairs = parse_qsl(content.decode(), max_num_fields=6, strict_parsing=True)
                    form = dict(pairs)
                    if len(form) != len(pairs):
                        raise PermissionError
            response = await anyio.to_thread.run_sync(self.route, request, form)
        except (PermissionError, ValueError):
            response = render('denied', 403)
        except Exception:
            # Never return OAuth payloads, cookies, database errors or account data.
            response = render('error', 503)
        if path == self.callback:
            response.delete_cookie(self.cookie, secure=True, httponly=True, path='/')
        response.headers.update({
            'Cache-Control': 'private, no-store',
            'Referrer-Policy': 'no-referrer' if path == self.callback else 'same-origin',
            'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
            'Content-Security-Policy': "default-src 'none'; style-src 'self'; img-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self' "
            + self.settings.authorize_url + " https://authentication.fatsecret.com",
        })
        return response

    def sign_in(self, request):
        try:
            sealed = request.cookies[self.cookie]
            state = json.loads(self.cipher.decrypt(sealed.encode(), ttl=TTL))
            if state['stage'] != self.callback or 'error' in request.query_params:
                raise PermissionError
            identity, allowed, expiry = self.exchange(request, state)
            lifetime = min(MAX_AGE, expiry - int(time.time()))
            if lifetime <= 0:
                raise PermissionError
        except Exception:
            raise PermissionError from None
        profile = self.access.admit(*identity)
        if not profile:
            raise PermissionError
        sid = secrets.token_urlsafe(32)
        session = dict(profile=str(profile), sid=sid, csrf=secrets.token_urlsafe(32), fs=allowed)
        with as_user(profile), psycopg.connect(self.access.data_dsn) as c:
            bind_user(c)
            c.execute('DELETE FROM eda_web_sessions WHERE expires_at<=now()')
            c.execute("""INSERT INTO eda_web_sessions(digest,expires_at)
                         VALUES (%s,now()+make_interval(secs=>%s))""", (digest(sid), lifetime))
        result = RedirectResponse('/account', 303)
        result.set_cookie(SESSION, self.cipher.encrypt(json.dumps(session).encode()).decode(),
                          max_age=lifetime, path='/', secure=True, httponly=True, samesite='lax')
        return result

    def redirect_notice(self, path, sid, message):
        response = RedirectResponse(path, 303)
        value = self.cipher.encrypt(json.dumps([sid, message]).encode()).decode()
        response.set_cookie(NOTICE, value, max_age=60, path='/', secure=True, httponly=True, samesite='lax')
        return response

    def read_notice(self, request, sid):
        try:
            raw = self.cipher.decrypt(request.cookies[NOTICE].encode(), ttl=60)
            source, message = json.loads(raw)
            return message if source == sid else None
        except Exception:
            return None

    def route(self, request, form):
        path = request.scope['path']
        if path == '/account/' and request.method == 'GET':
            return RedirectResponse('/account', 303)
        post = request.method == 'POST'
        if path == '/account/login' and post:
            return self.start()
        if path == self.callback and request.method == 'GET':
            return self.sign_in(request)
        if request.method not in ('GET', 'POST') or path not in PAGES:
            return Response(status_code=404)
        try:
            session = json.loads(self.cipher.decrypt(request.cookies[SESSION].encode(), ttl=MAX_AGE))
            profile = UUID(session['profile'])
        except Exception:
            return render('login') if not post else render('denied', 403)

        action = form.get('action')
        if post and not secrets.compare_digest(form.get('csrf', ''), session['csrf']):
            raise PermissionError
        sid = session['sid']
        with as_user(profile), psycopg.connect(self.access.data_dsn, row_factory=dict_row) as c:
            bind_user(c)
            user = operation(c, sid, 'profile')
            if path == '/account/access' and not user['admin']:
                raise PermissionError
            if post:
                if action == 'logout':
                    c.execute('DELETE FROM eda_web_sessions WHERE digest=%s', (digest(sid),))
                    result = RedirectResponse('/account', 303)
                    for key in (SESSION, self.cookie, COOKIE, NOTICE):
                        result.delete_cookie(key, path='/', secure=True, httponly=True)
                    return result
                if action in ACTIONS and path == '/account/access':
                    try:
                        email = normalize_email(form.get('email', '').strip())
                    except ValueError:
                        return self.redirect_notice(path, sid, 'invalid')
                    if action == 'revoke' and form.get('confirm') != 'yes':
                        raise PermissionError
                    ok = operation(c, sid, action, email)
                    return self.redirect_notice(path, sid, action if ok else 'exists')
                if not self.access.link or not session['fs'] or path != '/account':
                    raise PermissionError
                if action == 'disconnect' and form.get('confirm') == 'yes':
                    operation(c, sid, 'disconnect', form.get('version'))
                    return self.redirect_notice(path, sid, 'disconnect')
                if action != 'connect' or user['connection']:
                    raise PermissionError
            else:
                view = PAGES[path]
                args = dict(user=user, csrf=session['csrf'], notice=self.read_notice(request, sid),
                            linked=bool(self.access.link), allowed=session['fs'])
                if user['admin'] and view in ('home', 'access'):
                    args['members'] = operation(c, sid, 'members')
                    args['resource'] = self.access.settings.resource
                if view == 'home':
                    args['summary'] = c.execute("""
                        SELECT (SELECT count(*) FROM stock WHERE quantity IS NULL OR quantity::numeric>0) AS stock,
                               (SELECT count(*) FROM meals) AS meals
                    """).fetchone()
                elif view != 'access':
                    query = request.query_params.get('q', '')[:120].strip()
                    number = request.query_params.get('p', '1')
                    page = max(1, int(number)) if number.isdecimal() and len(number) < 6 else 1
                    rows = inventory(c, view, query, page)
                    args.update(query=query, page=page, more=len(rows)>LIMIT, rows=rows[:LIMIT])
                response = render(view, **args)
                if NOTICE in request.cookies:
                    response.delete_cookie(NOTICE, path='/', secure=True, httponly=True)
                return response
        # No open database transaction while requesting a grant from FatSecret.
        return self.access.link.begin(profile, account=True)
