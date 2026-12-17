"""Local Streamable HTTP boundary for the four owner services in Compose."""
import os
import re
from secrets import compare_digest

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse


def local_token():
    token = os.environ.get('EDA_LOCAL_MCP_TOKEN', '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', token) or token == os.getenv('PGPASSWORD'):
        raise SystemExit('Configure a separate random local MCP token for this service.')
    return token


class LocalMCP:
    def __init__(self, server):
        self._token = local_token().encode('ascii')
        port = server.settings.port
        self.hosts = [f'127.0.0.1:{port}', f'localhost:{port}']
        server.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=self.hosts,
            allowed_origins=[f'http://{host}' for host in self.hosts],
        )
        self.app = server.streamable_http_app()

    def reject(self, scope):
        headers = Headers(scope=scope)
        hosts = headers.getlist('host')
        if len(hosts) != 1 or hosts[0] not in self.hosts:
            return JSONResponse({'error': 'invalid_host'}, 421)
        if headers.getlist('origin') not in ([], [f'http://{hosts[0]}']):
            return JSONResponse({'error': 'forbidden'}, 403)

        auth = headers.getlist('authorization')
        if len(auth) == 1 and not scope['query_string']:
            scheme, _, value = auth[0].partition(' ')
            if scheme.lower() == 'bearer' and compare_digest(value.encode('latin-1'), self._token):
                return None
        return JSONResponse({'error': 'unauthorized'}, 401, headers={'WWW-Authenticate': 'Bearer'})

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        # Reject ambiguous headers before the SDK processes or logs any values.
        error = self.reject(scope)
        if error is not None:
            error.headers['Cache-Control'] = 'no-store'
            return await error(scope, receive, send)
        clean = [(k, v) for k, v in scope['headers'] if k.lower() not in (b'authorization', b'cookie')]
        await self.app(dict(scope, headers=clean), receive, send)


def serve(server):
    uvicorn.run(LocalMCP(server), host=server.settings.host, port=server.settings.port,
                proxy_headers=False, access_log=False)
