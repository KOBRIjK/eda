"""Tests for the HTTP client against a mocked transport."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from yandex_lavka_mcp.client import LavkaClient
from fakes import config as _config
from fakes import mock_homepage as _mock_homepage
from yandex_lavka_mcp.errors import LavkaApiError, LavkaAuthError




@respx.mock
async def test_search_sends_separate_auth_proxy_and_bff_csrf_tokens():
    respx.get("https://lavka.yandex.ru/").mock(
        return_value=httpx.Response(
            200,
            text=r'{"csrfToken":"bff-token","authProxyCsrfToken":"proxy\/token\u003d"}',
        )
    )
    route = respx.post("https://lavka.yandex.ru/api/v1/providers/search/v3/lavka").mock(
        return_value=httpx.Response(200, json={"cacheProducts": []})
    )
    async with LavkaClient(_config()) as client:
        assert await client.search("Adrenaline") == []
    headers = route.calls.last.request.headers
    assert headers["x-csrf-token"] == "proxy/token="
    assert headers["x-csrf-token-bff"] == "bff-token"


@respx.mock
async def test_csrf_retry_refreshes_both_tokens():
    home = respx.get("https://lavka.yandex.ru/").mock(
        side_effect=[
            httpx.Response(200, json={"csrfToken": "bff-old", "authProxyCsrfToken": "proxy-old"}),
            httpx.Response(200, json={"csrfToken": "bff-new", "authProxyCsrfToken": "proxy-new"}),
        ]
    )
    route = respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/retrieve").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json={"items": []})]
    )
    async with LavkaClient(_config()) as client:
        await client.get_cart()
    assert home.call_count == 2
    assert route.call_count == 2
    assert route.calls[0].request.headers["x-csrf-token"] == "proxy-old"
    assert route.calls[0].request.headers["x-csrf-token-bff"] == "bff-old"
    assert route.calls[1].request.headers["x-csrf-token"] == "proxy-new"
    assert route.calls[1].request.headers["x-csrf-token-bff"] == "bff-new"


@respx.mock
async def test_csrf_refresh_drops_missing_proxy_token():
    respx.get("https://lavka.yandex.ru/").mock(
        side_effect=[
            httpx.Response(200, json={"csrfToken": "bff-old", "authProxyCsrfToken": "proxy-old"}),
            httpx.Response(200, json={"csrfToken": "legacy-new"}),
        ]
    )
    async with LavkaClient(_config()) as client:
        await client._ensure_csrf()
        await client._ensure_csrf(force=True)
        assert client._lavka_headers()["X-CSRF-Token"] == "legacy-new"


@respx.mock
async def test_search_trims_and_sends_real_body():
    _mock_homepage()
    route = respx.post("https://lavka.yandex.ru/api/v1/providers/search/v3/lavka").mock(
        return_value=httpx.Response(
            200,
            json={
                "cacheProducts": [
                    {
                        "id": "hash1",
                        "deepLink": "moloko-slug",
                        "title": "Молоко",
                        "currentPrice": 89,
                        "amount": "1 л",
                        "available": True,
                    }
                ]
            },
        )
    )
    async with LavkaClient(_config()) as client:
        products = await client.search("молоко", limit=5)

    assert products == [
        {
            "id": "hash1",
            "slug": "moloko-slug",
            "title": "Молоко",
            "price": 89.0,
            "old_price": None,
            "quantity_label": "1 л",
            "in_stock": True,
        }
    ]
    body = json.loads(route.calls.last.request.content)
    assert body["text"] == "молоко"
    assert body["position"]["location"] == [37.0, 55.0]  # [lon, lat]
    assert body["productsLimit"] == 5
    assert body["depotType"] == "regular"
    # CSRF token pulled from the homepage and sent as a header
    assert route.calls.last.request.headers["x-csrf-token"] == "tok-123"
    assert route.calls.last.request.headers["x-lavka-web-city"] == "213"


@respx.mock
async def test_add_to_cart_reads_version_then_updates():
    _mock_homepage()
    respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/retrieve").mock(
        return_value=httpx.Response(
            200, json={"cartId": "cart-1", "cartVersion": 7, "items": []}
        )
    )
    update = respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/update").mock(
        return_value=httpx.Response(
            200,
            json={
                "cartId": "cart-1",
                "cartVersion": 8,
                "totalItemsPrice": "129",
                "totalPriceValue": "458",
                "items": [{"id": "hash1", "title": "Хлеб", "quantity": "1", "currentPrice": 129}],
            },
        )
    )
    async with LavkaClient(_config()) as client:
        cart = await client.add_to_cart("hash1", 1, price=129)

    assert cart["cart_version"] == 8
    assert cart["total"] == 458.0
    body = json.loads(update.calls.last.request.content)
    assert body["cartId"] == "cart-1"
    assert body["cartVersion"] == 7  # version read from the prior retrieve
    assert body["items"][0]["id"] == "hash1"
    assert body["items"][0]["quantity"] == "1"
    assert body["idempotencyToken"]  # a token was generated


@respx.mock
async def test_list_addresses_trims_array():
    _mock_homepage()
    respx.post(
        "https://lavka.yandex.ru/api/v1/providers/address/v1/get-favorite-addresses"
    ).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "addressId": "a1",
                    "address": {
                        "label": "Home",
                        "city": "Testville",
                        "street": "Test Street",
                        "house": "1",
                        "shortAddress": "Test Street, 1",
                        "location": [37.6, 55.7],  # [lon, lat]
                    },
                }
            ],
        )
    )
    async with LavkaClient(_config()) as client:
        addrs = await client.list_addresses()
    assert addrs[0]["label"] == "Home"
    assert addrs[0]["city"] == "Testville"
    assert addrs[0]["lon"] == 37.6
    assert addrs[0]["lat"] == 55.7


@respx.mock
async def test_resolve_address_suggest_then_geocode():
    _mock_homepage()
    respx.post("https://lavka.yandex.ru/api/v1/providers/geo/v1/suggest").mock(
        return_value=httpx.Response(
            200,
            json=[{"title": "улица Баумана, 1", "full": "Казань, улица Баумана, 1",
                   "position": [49.108, 55.795]}],
        )
    )
    geocode = respx.post("https://lavka.yandex.ru/api/v1/providers/geo/v1/geocode").mock(
        return_value=httpx.Response(
            200,
            json={"city": "Казань", "street": "улица Баумана", "house": "1",
                  "lat": 55.795, "lon": 49.108, "text": "Казань, улица Баумана, 1"},
        )
    )
    async with LavkaClient(_config()) as client:
        resolved = await client.resolve_address("Казань Баумана 1")
    assert resolved["city"] == "Казань"
    assert resolved["street"] == "улица Баумана"
    assert resolved["house"] == "1"
    assert resolved["lat"] == 55.795
    # reverse-geocode was called with the suggested point [lon, lat]
    body = json.loads(geocode.calls.last.request.content)
    assert body["point"] == {"lon": 49.108, "lat": 55.795}


@respx.mock
async def test_add_to_cart_warns_when_item_dropped():
    # Lavka accepts the write but the item isn't in the resulting cart (dropped
    # as unavailable) — add_to_cart must warn instead of implying success.
    _mock_homepage()
    respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/retrieve").mock(
        return_value=httpx.Response(200, json={"cartId": "c1", "cartVersion": 3, "items": []})
    )
    respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/update").mock(
        return_value=httpx.Response(
            200, json={"cartId": "c1", "cartVersion": 4, "totalItemsPrice": "0", "totalPriceValue": "0", "items": []}
        )
    )
    async with LavkaClient(_config()) as client:
        cart = await client.add_to_cart("ghost-id", 1, price=100)
    assert cart["warning"] and "did not end up" in cart["warning"].lower()


@respx.mock
async def test_add_to_cart_retries_on_409_conflict():
    # A concurrent writer bumped the cart, so our write hits 409; the client must
    # re-read the fresh version and retry rather than surfacing an error.
    _mock_homepage()
    respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/retrieve").mock(
        side_effect=[
            httpx.Response(200, json={"cartId": "c1", "cartVersion": 3, "items": []}),
            httpx.Response(200, json={"cartId": "c1", "cartVersion": 5, "items": []}),
        ]
    )
    update = respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/update").mock(
        side_effect=[
            httpx.Response(409, json={}),  # conflict — cart changed under us
            httpx.Response(
                200,
                json={
                    "cartId": "c1",
                    "cartVersion": 6,
                    "totalItemsPrice": "100",
                    "totalPriceValue": "100",
                    "items": [{"id": "p1", "title": "X", "quantity": "1", "currentPrice": 100}],
                },
            ),
        ]
    )
    async with LavkaClient(_config()) as client:
        cart = await client.add_to_cart("p1", 1, price=100)
    assert cart["cart_version"] == 6
    assert update.call_count == 2  # retried after the 409
    # the retry used the freshly-read version (5), not the stale 3
    body2 = json.loads(update.calls[1].request.content)
    assert body2["cartVersion"] == 5


@respx.mock
async def test_auth_error_maps_to_lavka_auth_error():
    _mock_homepage()
    respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/retrieve").mock(
        return_value=httpx.Response(403, text="forbidden")
    )
    async with LavkaClient(_config()) as client:
        with pytest.raises(LavkaAuthError):
            await client.get_cart()


@respx.mock
async def test_captcha_is_an_error_not_empty_data():
    # Yandex anti-bot answers HTTP 200 with a captcha instead of data; it used to
    # reach the model as "nothing found" / "cart is empty".
    _mock_homepage()
    respx.post("https://lavka.yandex.ru/api/v1/providers/search/v3/lavka").mock(
        return_value=httpx.Response(200, json={"type": "captcha", "captcha": {"key": "k"}})
    )
    async with LavkaClient(_config()) as client:
        with pytest.raises(LavkaApiError, match="captcha"):
            await client.search("молоко")


@respx.mock
async def test_stale_csrf_is_refreshed_even_without_retries():
    # A 401 on the last (here: only) attempt must still refresh the CSRF token
    # and resend — it used to crash with NameError instead.
    _mock_homepage()
    route = respx.post("https://lavka.yandex.ru/api/v1/providers/cart/v1/retrieve").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json={"ok": 1})]
    )
    async with LavkaClient(_config()) as client:
        assert await client._call("cart_get", {}, retry=False) == {"ok": 1}
    assert route.call_count == 2


@respx.mock
async def test_get_product_by_share_link_returns_nutrition():
    _mock_homepage()
    route = respx.post("https://lavka.yandex.ru/api/v1/providers/v1/product").mock(
        return_value=httpx.Response(200, json={"product": {
            "id": "c236b75cff42468388777bdbdf523d0f000200020000",
            "deepLink": "ogurcy-korotkoplodnye-hrustyashie-iz-lavki-300-gram",
            "title": "Огур\xadцы хру\xadстя\xadщие <notr>Из Лавки</notr>",
            "amount": "300 г",
            "options": {"ingredients": {"pfcTraits": [
                {"id": "calories", "measures": {"per100g": "15", "perPortion": "4,5"}},
                {"id": "protein", "measures": {"per100g": "0,8", "perPortion": "0,2"}},
                {"id": "fat", "measures": {"per100g": "0,1", "perPortion": "0"}},
                {"id": "carbohydrate", "measures": {"per100g": "2,8", "perPortion": "0,8"}},
            ], "pfcSettings": {"orderPfcBlocks": ["per100g", "per_portion"], "per100gTitle": "На 100 г", "perPortionTitle": "На 300 г"}}},
        }})
    )
    link = "https://lavka.yandex.ru/external?service=grocery&href=?item=c236b75cff42468388777bdbdf523d0f000200020000:st-md"
    async with LavkaClient(_config()) as client:
        product = await client.get_product(link)
    assert json.loads(route.calls.last.request.content)["productId"] == "c236b75cff42468388777bdbdf523d0f000200020000"
    assert product["title"] == "Огурцы хрустящие Из Лавки"
    assert product["nutrition"]["per_100g"] == {"kcal": 15.0, "protein": 0.8, "fat": 0.1, "carbs": 2.8}
    assert product["nutrition"]["default_basis"] is None  # two tabs, no flag


@respx.mock
async def test_tracked_orders_status_and_eta():
    _mock_homepage()
    respx.get("https://lavka.yandex.ru/api/v1/providers/orders-tracking/v1/tracked-orders").mock(
        return_value=httpx.Response(200, json={"orders": [
            {"orderId": "ord-1", "status": "delivering", "etaMinutes": 12}
        ]})
    )
    async with LavkaClient(_config()) as client:
        orders = await client.tracked_orders()
    assert len(orders) == 1
    assert orders[0]["order_id"] == "ord-1"
    assert orders[0]["status"] == "delivering"
    assert orders[0]["eta_minutes"] == 12


def _history_order(order_id: str, **extra) -> dict:
    """Shaped like the live orders/v1/history responses (2026-10-05)."""
    return {
        "deliveryInfo": {"orderId": order_id, "shortOrderId": "123-456", "status": "closed", "isCanceled": False,
                         "isFailed": False, "date": "2026-10-01", "createdAt": "2026-10-01T10:00:00+03:00",
                         "address": "Тверская, 1"},
        "calculation": {"finalCost": "1 423", "deliveryCost": "119", "discount": "120", "currencyCode": "RUB"},
        "productsPrice": "1424",
        "positions": [{"id": "p1", "title": "Огур\xadцы <notr>Из Лавки</notr>", "count": 2, "price": "239", "totalPrice": "478", "type": "product"}],
        **extra,
    }


@respx.mock
async def test_order_history_pages_and_trims():
    _mock_homepage()
    route = respx.get("https://lavka.yandex.ru/api/v1/orders/v1/history/list").mock(
        return_value=httpx.Response(200, json={"data": {"orders": [_history_order("ord-1"), _history_order("ord-2")]}})
    )
    async with LavkaClient(_config()) as client:
        orders = await client.order_history(limit=2, last_order_id="ord-0")
    assert dict(route.calls.last.request.url.params) == {"count": "2", "lastOrderId": "ord-0"}
    assert [o["order_id"] for o in orders] == ["ord-1", "ord-2"]
    assert orders[0] == {
        "order_id": "ord-1", "short_order_id": "123-456", "status": "closed", "is_canceled": False,
        "is_failed": False, "date": "2026-10-01", "created_at": "2026-10-01T10:00:00+03:00",
        "address": "Тверская, 1", "items_count": 1, "total": 1423.0, "products_price": 1424.0,
        "delivery_cost": 119.0, "discount": 120.0,
    }


@respx.mock
async def test_get_order_quotes_the_id_and_shares_the_summary():
    _mock_homepage()
    route = respx.get("https://lavka.yandex.ru/api/v1/orders/v1/history/ord%2F1").mock(
        return_value=httpx.Response(200, json={"data": _history_order("ord/1", productsPriceInitial="1544")})
    )
    async with LavkaClient(_config()) as client:
        order = await client.get_order("ord/1")
    assert route.called  # the id is path-escaped, not spliced in raw
    assert order["total"] == 1423.0 and order["currency"] == "RUB" and order["products_price_initial"] == 1544.0
    assert order["items"] == [{"id": "p1", "title": "Огурцы Из Лавки", "quantity": 2, "price": 239.0, "total": 478.0, "type": "product"}]


def test_base_body_has_no_is_supermarket():
    # Measured live: the flag changed nothing (depotType decides the store).
    from yandex_lavka_mcp.config import Config
    body = LavkaClient(Config(context={"depotType": "supermarket"}))._base_body()
    assert body["depotType"] == "supermarket" and "is_supermarket" not in body
