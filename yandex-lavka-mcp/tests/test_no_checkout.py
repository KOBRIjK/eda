"""Orders remain read-only, even for the owner."""

from yandex_lavka_mcp.endpoints import DEFAULT_ENDPOINTS
from yandex_lavka_mcp.server import mcp


async def test_no_checkout_tools():
    assert {tool.name for tool in await mcp.list_tools()} == {
        "lavka_status", "list_addresses", "use_address", "set_delivery_address",
        "set_location", "search_products", "get_product", "list_categories",
        "get_category_group", "get_category_products", "view_cart", "add_to_cart",
        "update_cart_item", "clear_cart", "active_orders", "order_history", "get_order",
    }


def test_no_checkout_endpoints():
    assert set(DEFAULT_ENDPOINTS) == {
        "search", "product", "category_tree", "category_group", "category",
        "cart_get", "cart_update", "favorite_addresses", "geo_suggest", "geo_geocode",
        "tracked_orders", "order_history", "order_detail",
    }
    for endpoint in ("tracked_orders", "order_history", "order_detail"):
        assert DEFAULT_ENDPOINTS[endpoint]["method"] == "GET"
