"""Single Lavka process. Local and authenticated server modes are mutually exclusive."""
import os

import psycopg
import uvicorn

from eda_oauth import BearerGate, Settings
from eda_users import local_owner

PATH = '/lavka/mcp'
SCOPE = 'eda:lavka'
PORT = 8005


def verified_owner(issuer, subject, email):
    # Never claim an invitation here. First sign in through Eda as the local owner.
    with psycopg.connect(os.environ['EDA_DATABASE_URL'], connect_timeout=5) as c:
        c.execute('SET TRANSACTION READ ONLY')
        try:
            owner = local_owner(c, allow_invited=True)
        except PermissionError:
            return None
        match = c.execute("""
            SELECT 1 FROM eda_invitations
            WHERE profile_id=%s AND owner_link AND accepted_at IS NOT NULL AND revoked_at IS NULL
              AND issuer=%s AND subject=%s AND email=%s
        """, (owner, issuer, subject, email)).fetchone()
        return owner if match else None


class OwnerLavka(BearerGate):
    exclusive_audience = True

    def __init__(self, app, settings):
        super().__init__(app, settings, verified_owner, path=PATH, required=[SCOPE])

    async def dispatch(self, scope, receive, send, profile, allowed):
        # Only the verified owner can reach the existing local service. No network
        # forwarding, second checkout state, delegated user or request replay.
        await self.app(scope, receive, send)


def owner_app():
    from yandex_lavka_mcp.server import mcp

    if os.getenv('EDA_LOCAL_OWNER_MODE') != '1' or not os.getenv('EDA_DATABASE_URL'):
        raise ValueError('Local owner storage required')
    config = Settings(os.environ['EDA_OAUTH_RESOURCE'], os.environ['EDA_OAUTH_ISSUER'],
                      os.environ['EDA_OAUTH_JWKS_URL'])
    return OwnerLavka(mcp.streamable_http_app(), config)


def main():
    mode = os.environ.get('EDA_LAVKA_MODE')
    if mode == 'local':
        from yandex_lavka_mcp.server import run

        os.environ['YANDEX_LAVKA_MCP_ALLOW_INSECURE'] = '1'
        run()
        return
    if mode != 'owner':
        raise SystemExit('Expected EDA_LAVKA_MODE=local or owner.')
    try:
        app = owner_app()
    except Exception:
        raise SystemExit('Invalid or missing Lavka owner OAuth configuration.') from None
    uvicorn.run(app, host='0.0.0.0', port=PORT, proxy_headers=False, access_log=False)


if __name__ == '__main__':
    main()
