"""Opt-in OAuth 2.1 resource server. Never forward requests to the local owner MCPs."""
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import anyio
import jwt
import psycopg
import uvicorn
from jwt.exceptions import PyJWKClientConnectionError
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from eda_invites import ROLE, https_url, normalize_email
from eda_users import as_user

SCOPE = 'eda:access'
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


class Access:
    def __init__(self, app, settings, admit):
        self.app = app
        self.settings = settings
        self.admit = admit
        self.origin = settings.resource.removesuffix('/mcp')
        self.challenge = f'Bearer resource_metadata="{self.origin}{METADATA}/mcp", scope="{SCOPE}"'
        self.keys = jwt.PyJWKClient(settings.jwks, timeout=5, lifespan=300)

    def verify(self, token):
        header = jwt.get_unverified_header(token)
        kid = header.get('kid')
        if (header.get('alg') != 'RS256' or header.get('typ') not in ('at+jwt', 'application/at+jwt')
                or not isinstance(kid, str) or not 1 <= len(kid) <= 256):
            raise ValueError('Invalid token header')
        key = self.keys.get_signing_key(kid)
        claims = jwt.decode(token, key.key, algorithms=['RS256'], issuer=self.settings.issuer,
                            audience=self.settings.resource,
                            options={'require': ['exp', 'iat', 'iss', 'aud', 'sub', 'client_id']})
        if not isinstance(claims['sub'], str) or not 1 <= len(claims['sub'].strip()) <= 512:
            raise ValueError('Invalid subject')
        scopes = claims.get('scope')
        if (not isinstance(scopes, str) or SCOPE not in scopes.split()
                or claims.get('email_verified') is not True):
            raise PermissionError
        return claims['iss'], claims['sub'], normalize_email(claims.get('email'))

    async def authorize(self, request):
        if request.headers.get('origin') not in (None, self.origin):
            return JSONResponse({'error': 'forbidden'}, 403)
        if request.url.path in (METADATA, METADATA + '/mcp') and request.method == 'GET':
            return JSONResponse({'resource': self.settings.resource,
                                 'authorization_servers': [self.settings.issuer],
                                 'scopes_supported': [SCOPE], 'bearer_methods_supported': ['header']})
        if request.url.path != '/mcp':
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
            identity = await anyio.to_thread.run_sync(self.verify, token)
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
        return profile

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
        with as_user(result):
            await self.app(dict(scope, headers=clean), receive, send)


def admit(issuer, subject, email):
    with psycopg.connect(host='postgres', dbname='eda', user=ROLE,
                         password=os.environ['EDA_ACCESS_PASSWORD'], connect_timeout=5) as c:
        return c.execute('SELECT public.eda_admit(%s,%s,%s)', (issuer, subject, email)).fetchone()[0]


def create_app(settings, resolve=admit):
    mcp = FastMCP('eda-access', host='0.0.0.0', stateless_http=True, json_response=True)

    @mcp.tool()
    def account_status() -> dict:
        """Проверить авторизацию и действующее приглашение Eda."""
        return {'authenticated': True, 'access': 'invited'}

    return Access(mcp.streamable_http_app(), settings, resolve)


if __name__ == '__main__':
    try:
        if os.getenv('EDA_LOCAL_OWNER_MODE') == '1' or len(os.environ['EDA_ACCESS_PASSWORD']) < 32:
            raise ValueError
        config = Settings(os.environ['EDA_OAUTH_RESOURCE'], os.environ['EDA_OAUTH_ISSUER'],
                          os.environ['EDA_OAUTH_JWKS_URL'])
        app = create_app(config)
    except Exception:
        raise SystemExit('Invalid or missing Eda access configuration.') from None
    uvicorn.run(app, host='0.0.0.0', port=8004, access_log=False, proxy_headers=False)
