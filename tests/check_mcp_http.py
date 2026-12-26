"""Run via docker compose exec -T SERVICE python - inside one MCP at a time."""
import asyncio
import os

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from eda_local_mcp import local_token

SERVICES = {
    'pantry': (8002, {'receive_stock'}, 'pantry_status'),
    'meals': (8003, {'save_meals', 'get_recipe', 'list_recipes', 'save_recipe',
                     'preview_recipe', 'save_recipe_portion', 'get_nutrition_goals', 'set_nutrition_goals'}, 'meals_status'),
    'fatsecret': (8001, {'get_diary', 'get_weights', 'update_weight'}, None),
    'lavka': (8000, {'view_cart', 'add_to_cart', 'active_orders', 'order_history', 'get_order'}, 'lavka_status'),
}
LIST = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}


async def check():
    service = os.environ['EDA_MCP_SERVICE']
    port, required, status = SERVICES[service]
    owner = service == 'lavka' and os.environ['EDA_LAVKA_MODE'] == 'owner'
    url = 'http://127.0.0.1:8005/lavka/mcp' if owner else f'http://127.0.0.1:{port}/mcp'
    async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
        response = await client.post(url, json=LIST)
        if response.status_code != 401 or 'www-authenticate' not in response.headers:
            raise RuntimeError('Missing authentication challenge')
        if owner:
            print('MCP HTTP lavka: owner login required')
            return
        client.headers['Authorization'] = 'Bearer ' + local_token()
        async with streamable_http_client(url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {t.name for t in (await session.list_tools()).tools}
                if not required <= names:
                    raise RuntimeError('Missing MCP tools')
                if service == 'lavka' and names & {
                    'checkout_preview', 'confirm_order', 'set_payment_method', 'cancel_order',
                }:
                    raise RuntimeError('Unexpected Lavka tools')
                if status and (await session.call_tool(status, {})).isError:
                    raise RuntimeError('MCP status failed')
                print(f'MCP HTTP {service}: OK, {len(names)} tools')


async def main():
    async with asyncio.timeout(30):
        await check()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        raise SystemExit('MCP HTTP smoke check failed.') from None
