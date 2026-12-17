"""Session boundaries. Every request is intercepted and all data is synthetic."""

import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import respx

from fakes import config, mock_homepage
from yandex_lavka_mcp import server
from yandex_lavka_mcp.client import LavkaClient
from yandex_lavka_mcp.endpoints import DEFAULT_BASE_URL as ORIGIN, DEFAULT_ENDPOINTS
from yandex_lavka_mcp.errors import LavkaApiError, LavkaConfigError, LavkaRedirectError

TRACKING = ORIGIN + DEFAULT_ENDPOINTS["tracked_orders"]["path"]
MARKER = "private-fixture-marker"


@pytest.mark.parametrize("at_home", [True, False])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@respx.mock
async def test_redirect_is_terminal_before_body_or_next_request(at_home, status):
    if not at_home:
        mock_homepage()
    route = respx.get(ORIGIN + "/" if at_home else TRACKING).mock(
        return_value=httpx.Response(status, headers={"Location": "https://other.invalid/" + MARKER},
                                    json={"orders": []})
    )
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaRedirectError) as raised:
            await client.tracked_orders()
    assert route.call_count == 1
    assert len(respx.calls) == (1 if at_home else 2)
    assert MARKER not in str(raised.value)


@pytest.mark.parametrize("status", [307, 308])
@respx.mock
async def test_cart_write_is_never_replayed_after_redirect(status):
    mock_homepage()
    respx.post(ORIGIN + DEFAULT_ENDPOINTS["cart_get"]["path"]).mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    write = respx.post(ORIGIN + DEFAULT_ENDPOINTS["cart_update"]["path"]).mock(
        return_value=httpx.Response(status, headers={"Location": "https://other.invalid/"})
    )
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaRedirectError):
            await client.add_to_cart("fixture", 1, price=1)
    assert write.call_count == 1 and len(respx.calls) == 3


@respx.mock
async def test_csrf_refresh_redirect_stops_cart_request(monkeypatch):
    monkeypatch.setattr(server, "_load", config)
    home = respx.get(ORIGIN + "/").mock(side_effect=[
        httpx.Response(200, text=""),
        httpx.Response(302, headers={"Location": "/login?" + MARKER}),
    ])
    cart = respx.post(ORIGIN + DEFAULT_ENDPOINTS["cart_get"]["path"]).mock(
        return_value=httpx.Response(401)
    )
    result = await server.view_cart()
    assert not result["ok"] and "redirect" in result["error"]
    assert MARKER not in str(result)
    assert cart.call_count == 1 and home.call_count == 2


@pytest.mark.parametrize("origin", [
    "http://lavka.yandex.ru", ORIGIN + ".invalid", ORIGIN + ":8443",
    ORIGIN + "@" + MARKER + ".invalid", ORIGIN + "/subpath", ORIGIN + "?" + MARKER,
])
@respx.mock
async def test_custom_origin_rejected_without_disclosure(origin, monkeypatch):
    cfg = config()
    cfg.base_url = origin
    monkeypatch.setattr(server, "_load", lambda: cfg)
    for result in (server.lavka_status(), await server.active_orders()):
        assert not result["ok"] and origin not in str(result)
    assert not respx.calls


@pytest.mark.parametrize("url,headers", [
    ("https://sub.lavka.yandex.ru/", {}),
    ("http://lavka.yandex.ru/", {}),
    (ORIGIN + ":8443/", {}),
    (ORIGIN, {"Host": "other.invalid"}),
])
@respx.mock
async def test_request_guard_checks_final_destination(url, headers):
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaConfigError):
            await client._client.get(url, headers=headers)
    assert not respx.calls


@pytest.mark.parametrize("order_id", ["", ".", ".."])
@respx.mock
async def test_order_id_cannot_change_route(order_id):
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaApiError):
            await client.get_order(order_id)
    assert not respx.calls


@pytest.mark.parametrize("override", [
    {"path": "https://other.invalid/"}, {"path": "//other.invalid/"},
    {"path": "/different"}, {"method": "POST"}, {"other": "setting"},
])
@respx.mock
async def test_cannot_retarget_read_only_route(override):
    cfg = config()
    cfg.endpoints = {"tracked_orders": override}
    async with LavkaClient(cfg) as client:
        with pytest.raises(LavkaConfigError):
            await client.tracked_orders()
    assert not respx.calls


@pytest.mark.parametrize("header", ["hOSt", "Cookie", "X-Forwarded-Host", "Authorization"])
@respx.mock
async def test_no_session_or_routing_header_override(header):
    cfg = config()
    cfg.headers = {header: MARKER}
    with pytest.raises(LavkaConfigError):
        async with LavkaClient(cfg) as client:
            await client.tracked_orders()
    assert not respx.calls


@respx.mock
async def test_valid_session_and_history_are_private_in_logs(caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.INFO, logger="httpx")
    cfg = config()
    cfg.cookies["fixture"] = MARKER
    cfg.location.label = MARKER
    cfg.headers = {"Accept-Language": "ru"}
    cfg.base_url = ORIGIN + "/"
    cfg.endpoints = {"order_history": {"method": "GET"}}
    home = mock_homepage()
    history = respx.get(ORIGIN + DEFAULT_ENDPOINTS["order_history"]["path"]).mock(
        return_value=httpx.Response(200, json={"data": {"orders": []}})
    )
    detail = respx.get(ORIGIN + DEFAULT_ENDPOINTS["order_detail"]["path"].format(orderId=MARKER)).mock(
        return_value=httpx.Response(200, json={"data": {"deliveryInfo": {"orderId": MARKER}}})
    )
    async with LavkaClient(cfg) as client:
        assert await client.order_history(last_order_id=MARKER) == []
        assert (await client.get_order(MARKER))["order_id"] == MARKER
        assert client._client is not None
        for url in ("http://lavka.yandex.ru/", "https://other.invalid/"):
            assert "cookie" not in client._client.build_request("GET", url).headers
    assert home.call_count == history.call_count == detail.call_count == 1
    assert MARKER in home.calls.last.request.headers["cookie"]
    assert "x-csrf-token" in detail.calls.last.request.headers
    assert history.calls.last.request.url.params["lastOrderId"] == MARKER
    assert MARKER not in repr(cfg)
    assert MARKER not in repr(cfg.location)
    logging.getLogger("httpcore.http11").debug("response headers %s", MARKER)
    logging.getLogger("httpx").info("Unrelated request")
    assert "Unrelated request" in caplog.text
    assert MARKER not in caplog.text


@respx.mock
async def test_network_failure_is_redacted(monkeypatch, caplog):
    monkeypatch.setattr(server, "_load", config)
    respx.get(ORIGIN + "/").mock(side_effect=httpx.ConnectError(MARKER))
    result = await server.active_orders()
    assert not result["ok"] and MARKER not in str(result)
    assert MARKER not in caplog.text


@respx.mock
async def test_order_api_failure_hides_id_and_response(monkeypatch, caplog):
    monkeypatch.setattr(server, "_load", config)
    caplog.set_level(logging.INFO, logger="httpx")
    mock_homepage()
    path = DEFAULT_ENDPOINTS["order_detail"]["path"].format(orderId=MARKER)
    respx.get(ORIGIN + path).mock(return_value=httpx.Response(404, text="private-response"))
    result = await server.get_order(MARKER)
    assert not result["ok"]
    for private in (MARKER, "private-response"):
        assert private not in str(result) + caplog.text


@respx.mock
async def test_unknown_category_keeps_recovery_hint_without_user_input(monkeypatch):
    monkeypatch.setattr(server, "_load", config)
    mock_homepage()
    respx.post(ORIGIN + DEFAULT_ENDPOINTS["category_tree"]["path"]).mock(
        return_value=httpx.Response(200, json={})
    )
    result = await server.get_category_products(MARKER)
    assert not result["ok"] and "list_categories" in result["error"]
    assert MARKER not in str(result)


async def test_tool_failures_never_reflect_exception_or_address(monkeypatch):
    monkeypatch.setattr(server, "_load", Mock(side_effect=RuntimeError(MARKER)))
    for result in (server.lavka_status(), await server.view_cart()):
        assert not result["ok"] and MARKER not in str(result)
    monkeypatch.setattr(server, "_load", config)
    monkeypatch.setattr(server, "save_config", Mock(side_effect=LavkaApiError(MARKER)))
    monkeypatch.setattr(server, "_with_client", AsyncMock(return_value=[{"label": MARKER}]))
    for result in (server.set_location(lat=1, lon=2), await server.use_address(MARKER),
                   await server.use_address("other")):
        assert not result["ok"] and MARKER not in str(result)
    monkeypatch.setattr(server, "_with_client", AsyncMock(return_value={"text": MARKER}))
    result = await server.set_delivery_address(MARKER)
    assert not result["ok"] and MARKER not in str(result)


@respx.mock
async def test_smoke_output_hides_query_cart_and_failures(monkeypatch, capsys):
    script = Path(__file__).resolve().parents[1] / "scripts" / "smoke.py"
    if not script.is_file():
        script = Path("/sources/lavka/scripts/smoke.py")
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr("yandex_lavka_mcp.config.load_config", config)
    monkeypatch.setattr(LavkaClient, "search", AsyncMock(return_value=[{"title": MARKER}]))
    monkeypatch.setattr(LavkaClient, "get_cart", AsyncMock(return_value={"items": [MARKER]}))
    main = runpy.run_path(str(script))["main"]
    assert await main(MARKER) == 0
    monkeypatch.setattr(LavkaClient, "get_cart", AsyncMock(side_effect=RuntimeError(MARKER)))
    assert await main(MARKER) == 1
    out, err = capsys.readouterr()
    assert MARKER not in out + err
