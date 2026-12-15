"""Opt-in OAuth 2.1 resource server. Never forward requests to the local owner MCPs."""
import os

import anyio
import psycopg
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from psycopg.conninfo import make_conninfo
from starlette.requests import Request

from fatsecret_connector.personal import SCOPE as FATSECRET_SCOPE, personal_access
from fatsecret_connector.server import INSTRUCTIONS, register_personal_tools

from eda_invites import ROLE
from eda_oauth import METADATA, BearerGate, Settings
from eda_users import as_user

SCOPE = 'eda:access'
DATA_SCOPE = 'eda:data'


class Access(BearerGate):
    def __init__(self, app, settings, admit, data_dsn, fatsecret):
        super().__init__(app, settings, admit, path='/mcp',
                         required=[SCOPE, DATA_SCOPE] if data_dsn else [SCOPE],
                         optional=FATSECRET_SCOPE if fatsecret else None)
        self.account = None
        self.data_dsn = data_dsn
        self.link = None

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        if self.account and (scope['path'] == '/account' or scope['path'].startswith('/account/')):
            response = await self.account.handle(Request(scope, receive))
            return await response(scope, receive, send)
        if self.link and scope['path'].startswith('/fatsecret/'):
            response = await anyio.to_thread.run_sync(self.link.handle, Request(scope))
            return await response(scope, receive, send)
        return await super().__call__(scope, receive, send)

    async def dispatch(self, scope, receive, send, profile, allowed):
        with as_user(profile, data_dsn=self.data_dsn), personal_access(allowed):
            await self.app(scope, receive, send)


def access_database():
    return make_conninfo(host='postgres', dbname='eda', user=ROLE, options='-csearch_path=public',
                         password=os.environ['EDA_ACCESS_PASSWORD'], connect_timeout=5)


def register_data_tools(mcp):
    from meals import server as meals
    from pantry import server as pantry

    # Deliberately omit backup_pantry, administrative tools and external connectors.
    reads = (pantry.pantry_status, pantry.list_stock, pantry.stock_history,
             pantry.calculate_stock_nutrition, meals.meals_status, meals.get_meal, meals.list_meals)
    writes = (pantry.receive_stock, pantry.change_stock, pantry.set_stock_nutrition, meals.save_meals)
    for tool in (*reads, *writes):
        mcp.add_tool(tool, annotations=ToolAnnotations(
            readOnlyHint=tool in reads, destructiveHint=tool in writes and tool != pantry.receive_stock,
            idempotentHint=True, openWorldHint=False))


def create_mcp(settings, resolve=None, *, data_dsn=None, fatsecret=False):
    """Build the OAuth resource independently of the optional browser routes."""
    if fatsecret and not data_dsn:
        raise ValueError('Personal FatSecret requires data access')
    if data_dsn is not None and (not data_dsn or resolve is not None):
        raise ValueError('Data access requires the restricted database login')
    if resolve is None:
        dsn = data_dsn or access_database()
        query = ('SELECT eda_admit_data(%s,%s,%s)' if data_dsn else 'SELECT eda_admit(%s,%s,%s)')

        def resolve(issuer, subject, email):
            with psycopg.connect(dsn) as c:
                return c.execute(query, (issuer, subject, email)).fetchone()[0]

    mcp = FastMCP('eda-access', host='0.0.0.0', stateless_http=True, json_response=True,
                  instructions=INSTRUCTIONS if fatsecret else None)
    if data_dsn:
        register_data_tools(mcp)
    if fatsecret:
        register_personal_tools(mcp, settings.resource.removesuffix('/mcp') + '/fatsecret/connect')

    @mcp.tool()
    def account_status() -> dict:
        """Проверить авторизацию и действующее приглашение Eda."""
        return {'authenticated': True, 'access': 'invited'}

    return Access(mcp.streamable_http_app(), settings, resolve, data_dsn, fatsecret)


def create_app(settings, resolve=None, *, data_dsn=None, link=None, account=None):
    if account and not data_dsn:
        raise ValueError('Web account requires data access')
    result = create_mcp(settings, resolve, data_dsn=data_dsn, fatsecret=bool(link))
    if link:
        from website.backend.fatsecret import BrowserLink
        result.link = BrowserLink(result, link)
    if account:
        from website.backend.account import Account
        result.account = Account(result, account)
    return result


if __name__ == '__main__':
    try:
        if os.getenv('EDA_LOCAL_OWNER_MODE') == '1' or len(os.environ['EDA_ACCESS_PASSWORD']) < 32:
            raise ValueError
        config = Settings(os.environ['EDA_OAUTH_RESOURCE'], os.environ['EDA_OAUTH_ISSUER'],
                          os.environ['EDA_OAUTH_JWKS_URL'])
        enabled = os.getenv('EDA_OAUTH_DATA_ENABLED', '0')
        if enabled not in ('0', '1'):
            raise ValueError
        fs_enabled = os.getenv('EDA_OAUTH_FATSECRET_ENABLED', '0')
        if fs_enabled not in ('0', '1'):
            raise ValueError
        account_enabled = os.getenv('EDA_ACCOUNT_ENABLED', '0')
        if account_enabled not in ('0', '1'):
            raise ValueError
        link = None
        if fs_enabled == '1' or account_enabled == '1':
            from website.backend.auth import LinkSettings
            link = LinkSettings(os.environ['EDA_LINK_CLIENT_ID'], os.environ['EDA_LINK_AUTHORIZE_URL'],
                                os.environ['EDA_LINK_TOKEN_URL'])
        app = create_app(config, data_dsn=access_database() if enabled == '1' else None,
                         link=link if fs_enabled == '1' else None,
                         account=link if account_enabled == '1' else None)
    except ModuleNotFoundError as error:
        if error.name == 'website':
            raise SystemExit('Browser features require eda-web. Include compose.web.yaml.') from None
        raise SystemExit('Missing Eda access dependency.') from None
    except Exception:
        raise SystemExit('Invalid or missing Eda access configuration.') from None
    uvicorn.run(app, host='0.0.0.0', port=8004, access_log=False, proxy_headers=False)
