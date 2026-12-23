"""OAuth resource checks shared by the independent Eda and Lavka endpoints."""
from dataclasses import dataclass
from urllib.parse import urlsplit

import anyio
import jwt
from jwt.exceptions import PyJWKClientConnectionError
from starlette.requests import Request
from starlette.responses import JSONResponse

from eda_invites import https_url, normalize_email

METADATA = '/.well-known/oauth-protected-resource'


@dataclass(frozen=True)
class Settings:
    resource: str
    issuer: str
    jwks: str

    def __post_init__(self):
        for url in (self.resource, self.issuer, self.jwks):
            https_url(url)
        if urlsplit(self.resource).path != '/mcp':
            raise ValueError('The resource must end in /mcp')


class BearerGate:
    exclusive_audience = False

    def __init__(self, app, settings, admit, *, path, required, optional=None, port=None):
        self.app = app
        self.settings = settings
        self.admit = admit
        self.path = path
        self.origin = settings.resource.removesuffix('/mcp')
        # A reverse proxy may preserve the public Host or send its loopback upstream.
        self.hosts = {urlsplit(self.origin).netloc.lower()}
        if port is not None:
            self.hosts.add(f'127.0.0.1:{port}')
        self.resource = self.origin + path
        self.required = set(required)
        self.optional = optional
        # eda-web requests these scopes as eda-account, which cannot use refresh tokens.
        self.scopes = [*required, optional] if optional else list(required)
        self.advertised_scopes = list(self.scopes)
        if settings.issuer == self.origin:
            self.advertised_scopes.append('offline_access')
        self.metadata = METADATA + path
        scopes = ' '.join(self.advertised_scopes)
        self.challenge = f'Bearer resource_metadata="{self.origin}{self.metadata}", scope="{scopes}"'
        self.keys = jwt.PyJWKClient(settings.jwks, timeout=5, lifespan=300)

    def verify(self, token, *, browser_client=None, with_expiry=False):
        header = jwt.get_unverified_header(token)
        kid = header.get('kid')
        if (header.get('alg') != 'RS256' or header.get('typ') not in ('at+jwt', 'application/at+jwt')
                or not isinstance(kid, str) or not 1 <= len(kid) <= 256):
            raise ValueError('Invalid token header')
        key = self.keys.get_signing_key(kid)
        claims = jwt.decode(token, key.key, algorithms=['RS256'], issuer=self.settings.issuer,
                            audience=self.resource,
                            options={'require': ['exp', 'iat', 'iss', 'aud', 'sub', 'client_id']})
        if self.exclusive_audience and claims['aud'] not in (self.resource, [self.resource]):
            raise PermissionError
        if not isinstance(claims['sub'], str) or not 1 <= len(claims['sub'].strip()) <= 512:
            raise ValueError('Invalid subject')
        if browser_client is not None and claims['client_id'] != browser_client:
            raise PermissionError
        scopes = claims.get('scope')
        if (not isinstance(scopes, str) or not self.required.issubset(scopes.split())
                or claims.get('email_verified') is not True):
            raise PermissionError
        identity = claims['iss'], claims['sub'], normalize_email(claims.get('email'))
        allowed = self.optional in scopes.split()
        if with_expiry:
            return identity, allowed, int(claims['exp'])
        return identity, allowed

    async def authorize(self, request):
        hosts = request.headers.getlist('host')
        if len(hosts) != 1 or hosts[0].lower() not in self.hosts:
            return JSONResponse({'error': 'invalid_host'}, 421)
        if request.headers.getlist('origin') not in ([], [self.origin]):
            return JSONResponse({'error': 'forbidden'}, 403)
        if request.method == 'GET' and (request.url.path == self.metadata or
                (self.path == '/mcp' and request.url.path == METADATA)):
            return JSONResponse({'resource': self.resource,
                                 'authorization_servers': [self.settings.issuer],
                                 'scopes_supported': self.advertised_scopes, 'bearer_methods_supported': ['header']})
        if request.url.path != self.path:
            return JSONResponse({'error': 'not_found'}, 404)
        unauthorized = JSONResponse({'error': 'invalid_token'}, 401,
                                    headers={'WWW-Authenticate': self.challenge})
        headers = request.headers.getlist('authorization')
        if len(headers) != 1 or request.scope['query_string']:
            return unauthorized
        scheme, _, token = headers[0].partition(' ')
        if scheme.lower() != 'bearer' or not token or len(token) > 16384:
            return unauthorized
        try:
            identity, allowed = await anyio.to_thread.run_sync(self.verify, token)
        except PermissionError:
            return JSONResponse({'error': 'insufficient_scope'}, 403,
                                headers={'WWW-Authenticate': self.challenge + ', error="insufficient_scope"'})
        except PyJWKClientConnectionError:
            return JSONResponse({'error': 'unavailable'}, 503)
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            return unauthorized
        profile = await anyio.to_thread.run_sync(self.admit, *identity)
        if profile is None:
            return JSONResponse({'error': 'access_denied'}, 403)
        return profile, allowed

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        try:
            result = await self.authorize(Request(scope))
        except Exception:
            # Never include upstream errors, connection parameters or headers.
            result = JSONResponse({'error': 'unavailable'}, 503)
        if isinstance(result, JSONResponse):
            result.headers['Cache-Control'] = 'no-store'
            return await result(scope, receive, send)
        clean = [(name, value) for name, value in scope['headers']
                 if name.lower() not in (b'authorization', b'cookie', b'x-user-id')]
        # Pass only an authenticated request to the in-process FastMCP app.
        request = dict(scope, headers=clean, path='/mcp', raw_path=b'/mcp')
        return await self.dispatch(request, receive, send, *result)

    async def dispatch(self, scope, receive, send, profile, allowed):
        raise NotImplementedError
