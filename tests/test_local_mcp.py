"""Exercise the actual ASGI boundaries without external services or owner data."""
import secrets
from unittest.mock import Mock, patch

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from eda_local_mcp import LocalMCP, serve
from eda_oauth import BearerGate, Settings
from mcp_contract import INPUTS, TOOLS, assert_tools

LIST = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}


def test_every_input_schema_has_a_registered_tool():
    assert set(INPUTS) == {name for tools in TOOLS.values() for name in tools}


@pytest.mark.asyncio
@pytest.mark.parametrize('service', ['pantry', 'meals', 'fatsecret', 'lavka'])
async def test_local_tool_contract(service):
    from fatsecret_connector.server import create_server
    from meals import server as meals
    from pantry import server as pantry
    from yandex_lavka_mcp.server import mcp as lavka

    servers = {'pantry': pantry.mcp, 'meals': meals.mcp, 'lavka': lavka,
               'fatsecret': create_server(client=Mock())}
    tools = await servers[service].list_tools()
    assert_tools(service, [t.model_dump(mode='json', by_alias=True, exclude_none=True) for t in tools])


@pytest.mark.parametrize('bad', ['', 'x' * 31, 'x' * 257, ' ' + 'y' * 40, 'ж' * 40])
def test_local_startup_fails_closed(monkeypatch, bad):
    monkeypatch.setenv('EDA_LOCAL_MCP_TOKEN', bad)
    with patch('eda_local_mcp.uvicorn.run') as start, pytest.raises(SystemExit):
        serve(FastMCP('test'))
    start.assert_not_called()


def test_no_database_password_reuse(monkeypatch):
    value = secrets.token_hex(32)
    monkeypatch.setenv('EDA_LOCAL_MCP_TOKEN', value)
    monkeypatch.setenv('PGPASSWORD', value)
    with pytest.raises(SystemExit):
        LocalMCP(FastMCP('test'))


def test_fatsecret_network_listener_always_uses_the_gate(monkeypatch):
    from fatsecret_connector import __main__ as cli

    monkeypatch.delenv('EDA_MCP_SERVICE', raising=False)
    server = FastMCP('test', host='0.0.0.0')
    with patch.object(cli, 'load_settings'), patch.object(cli, 'create_server', return_value=server), \
            patch('eda_local_mcp.serve') as serve_http, patch.object(server, 'run') as plain:
        cli.main(['--http'])
        serve_http.assert_called_once_with(server)
        plain.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('port', [8000, 8001, 8002, 8003])
async def test_local_transport(monkeypatch, caplog, port):
    value = secrets.token_hex(32)
    monkeypatch.setenv('EDA_LOCAL_MCP_TOKEN', value)
    server = FastMCP('test', host='0.0.0.0', port=port, stateless_http=True, json_response=True)
    app = LocalMCP(server)
    host = f'127.0.0.1:{port}'
    origin = 'http://' + host
    auth = ('Authorization', 'Bearer ' + value)
    async with app.app.router.lifespan_context(app.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin,
                                     headers={'Accept': 'application/json, text/event-stream'}) as client:
            for headers in ([], [('Authorization', 'Bearer ' + secrets.token_hex(32))],
                            [auth, auth], [('Authorization', 'Basic ' + value)]):
                reply = await client.post('/mcp', headers=headers, json=LIST)
                assert reply.status_code == 401 and reply.headers['www-authenticate'] == 'Bearer'
                assert value not in reply.text
            assert (await client.post('/mcp?q=1', headers=[auth], json=LIST)).status_code == 401
            for method in ('GET', 'DELETE', 'OPTIONS'):
                assert (await client.request(method, '/mcp')).status_code == 401
            for headers in ([('Host', 'example.invalid'), ('X-Forwarded-Host', host)],
                            [('Host', host), ('Host', host)], [('Host', '127.0.0.1:9000')],
                            [('Host', f'pantry:{port}')]):
                assert (await client.post('/mcp', headers=[auth, *headers], json=LIST)).status_code == 421
            for origins in (['null'], [''], ['https://outside.invalid'], [origin, origin],
                            [origin + '/'], [f'http://localhost:{port}'], [origin + '.invalid']):
                headers = [auth, *(('Origin', o) for o in origins)]
                assert (await client.post('/mcp', headers=headers, json=LIST)).status_code == 403
            for url in (origin, f'http://localhost:{port}'):
                for headers in ([auth], [auth, ('Origin', url)]):
                    reply = await client.post(url + '/mcp', headers=headers, json=LIST)
                    assert reply.status_code == 200 and 'tools' in reply.json()['result']
                    assert value not in reply.text
    assert value not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(('path', 'port'), [('/mcp', 8004), ('/lavka/mcp', 8005)])
async def test_oauth_only_accepts_its_resource_or_upstream(path, port):
    origin = 'https://eda.example.invalid'
    config = Settings(origin + '/mcp', origin + '/', origin + '/jwks')
    app = BearerGate(None, config, None, path=path, port=port, required=['eda:access'])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        for host in ('eda.example.invalid', f'127.0.0.1:{port}'):
            headers = {'Host': host, 'Origin': origin}
            assert (await client.post(path, headers=headers)).status_code == 401
            assert (await client.get(app.metadata, headers=headers)).status_code == 200
        for host in ('other.invalid', '127.0.0.1:8000'):
            assert (await client.get(app.metadata, headers={'Host': host})).status_code == 421
        headers = [('Origin', origin), ('Origin', 'https://outside.invalid')]
        assert (await client.post(path, headers=headers)).status_code == 403
        assert (await client.get(app.metadata, headers={'Origin': 'null'})).status_code == 403
