"""Static public clients, authorization code with S256 and audience-bound MCP tokens."""
import re
import time
from urllib.parse import urlsplit

import jwt
from jwt.algorithms import RSAAlgorithm
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import AuthorizationCode, TokenError, construct_redirect_uri
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import JSONResponse, RedirectResponse

from accounts import random_id
from social import ISSUER

MAIN = ISSUER + '/mcp'
LAVKA = ISSUER + '/lavka/mcp'
RESOURCES = {MAIN: {'eda:access', 'eda:data', 'eda:fatsecret'}, LAVKA: {'eda:lavka'}}
SCOPES = sorted(set.union(*RESOURCES.values()))
BROWSER = 'eda-account'
CHATGPT = 'eda-chatgpt'
CHATGPT_SCOPES = {'eda:access', 'eda:data'}
FLOW_COOKIE = '__Host-eda-flow'


def unique(fields):
    return len(fields.multi_items()) == len(fields)


def error(reason='invalid_request'):
    return JSONResponse({'error': reason}, status_code=400)


class Temporary:
    """Bounded, single-worker storage. Never await between checking and consuming a ticket."""
    def __init__(self, lifetime):
        self.items = {}
        self.lifetime = lifetime

    def prune(self):
        while self.items:
            key = next(iter(self.items))
            if self.items[key][0] > time.monotonic():
                break
            self.items.pop(key)

    def put(self, value):
        self.prune()
        if len(self.items) >= 1024:
            raise ValueError('Busy')
        key = random_id()
        self.items[key] = (time.monotonic() + self.lifetime, value)
        return key

    def get(self, key, *, consume=False):
        self.prune()
        entry = self.items.pop(key, None) if consume else self.items.get(key)
        return entry[1] if entry else None


class Issuer:
    def __init__(self, accounts):
        self.accounts = accounts
        config = accounts.config
        self.flows, self.codes = Temporary(600), Temporary(60)
        self.key = RSAAlgorithm.from_jwk(config['key'])
        self.kid = config['key']['kid']
        self.public = RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        self.public.update(kid=self.kid, alg='RS256', use='sig')
        self.clients = {}
        browser = dict(id=BROWSER, redirects=[ISSUER + '/account/callback', ISSUER + '/fatsecret/login'])
        for item in [browser, *config['clients']]:
            cid, urls = item['id'], item['redirects']
            if (not re.fullmatch(r'[\w-]+', cid) or cid in self.clients or not urls
                    or any(urlsplit(url).scheme != 'https' or '#' in url for url in urls)):
                raise ValueError('Invalid client')
            client = OAuthClientInformationFull(client_id=cid, redirect_uris=urls,
                token_endpoint_auth_method='none', grant_types=['authorization_code'],
                response_types=['code'], scope=' '.join(sorted(CHATGPT_SCOPES) if cid == CHATGPT else SCOPES))
            if list(map(str, client.redirect_uris)) != urls:
                raise ValueError('Noncanonical client redirect')
            self.clients[cid] = client

    async def discovery(self, request):
        return JSONResponse(dict(issuer=ISSUER, authorization_endpoint=ISSUER + '/auth',
            token_endpoint=ISSUER + '/token', jwks_uri=ISSUER + '/jwks',
            end_session_endpoint=ISSUER + '/session/end', scopes_supported=SCOPES,
            response_types_supported=['code'], grant_types_supported=['authorization_code'],
            code_challenge_methods_supported=['S256'], token_endpoint_auth_methods_supported=['none'],
            authorization_response_iss_parameter_supported=True))

    async def jwks(self, request):
        return JSONResponse({'keys': [self.public]})

    def client_for(self, fields):
        client = self.clients.get(fields.get('client_id'))
        if client and fields.get('redirect_uri') in map(str, client.redirect_uris):
            return client

    async def auth(self, request):
        q = request.query_params
        client = self.client_for(q)
        if (not unique(q) or not client or q.get('code_challenge_method') != 'S256'
                or not re.fullmatch('[a-zA-Z0-9_-]{43}', q.get('code_challenge', ''))):
            return error()
        resource = q.get('resource')
        if resource not in RESOURCES or (client.client_id in (BROWSER, CHATGPT) and resource != MAIN):
            return error('invalid_target')
        requested = set(q.get('scope', '').split())
        if not requested or not requested <= RESOURCES[resource].intersection(client.scope.split()):
            return error('invalid_scope')
        grant = Grant(self, resource)
        response = await AuthorizationHandler(grant).handle(request)
        if grant.flow:
            response.set_cookie(FLOW_COOKIE, grant.flow, secure=True, httponly=True,
                                samesite='lax', max_age=600)
        return response

    def finish(self, flow, allowed):
        params = flow['params']
        values = dict(iss=ISSUER, state=params.state)
        if allowed:
            flow['expires'] = time.time() + 60
            values['code'] = self.codes.put(flow)
        else:
            values['error'] = 'access_denied'
        uri = construct_redirect_uri(str(params.redirect_uri), **values)
        response = RedirectResponse(uri, 303)
        response.delete_cookie(FLOW_COOKIE, secure=True, httponly=True)
        return response

    async def token(self, request):
        form = await request.form()
        if (not unique(form) or not self.client_for(form) or form.get('grant_type') != 'authorization_code'
                or not re.fullmatch(r'[A-Za-z0-9._~-]{43,128}', form.get('code_verifier', ''))):
            return error()
        # The SDK verifies PKCE and redirect_uri. Bind resource to the original grant too.
        grant = Grant(self, form.get('resource'))
        return await TokenHandler(grant, ClientAuthenticator(grant)).handle(request)


class Grant:
    """Per-request callbacks for the MCP SDK's authorization and token handlers."""
    def __init__(self, server, resource):
        self.server = server
        self.resource = resource
        self.flow = None

    async def get_client(self, client_id):
        return self.server.clients.get(client_id)

    async def authorize(self, client, params):
        self.flow = self.server.flows.put(dict(client=client.client_id, params=params, csrf=random_id()))
        return ISSUER + '/login'

    async def load_authorization_code(self, client, code):
        flow = self.server.codes.get(code)
        if flow and flow['client'] == client.client_id and flow['params'].resource == self.resource:
            params = flow['params']
            return AuthorizationCode(code=code, client_id=client.client_id, subject=flow['subject'],
                expires_at=flow['expires'], scopes=params.scopes, redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=True, code_challenge=params.code_challenge,
                resource=self.resource)

    async def exchange_authorization_code(self, client, authorization_code):
        code = authorization_code
        if not self.server.codes.get(code.code, consume=True):
            raise TokenError('invalid_grant')
        user = self.server.accounts.users[code.subject]
        now = int(time.time())
        scope = ' '.join(code.scopes)
        claims = dict(iss=ISSUER, aud=code.resource, sub=code.subject, client_id=client.client_id,
                      scope=scope, email=user['email'], email_verified=user['verifiedByAdmin'],
                      iat=now, exp=now + 600, jti=random_id())
        token = jwt.encode(claims, self.server.key, algorithm='RS256',
                           headers={'typ': 'at+jwt', 'kid': self.server.kid})
        return OAuthToken(access_token=token, expires_in=600, scope=scope)
