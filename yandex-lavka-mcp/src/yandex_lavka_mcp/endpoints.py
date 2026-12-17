"""Central registry of Lavka internal-API endpoints.

"""

from __future__ import annotations

from typing import Any

DEFAULT_BASE_URL = "https://lavka.yandex.ru"

DEFAULT_ENDPOINTS: dict[str, dict[str, str]] = {
    # Catalog / search  — CONFIRMED
    "search": {"method": "POST", "path": "/api/v1/providers/search/v3/lavka"},
    "product": {"method": "POST", "path": "/api/v1/providers/v1/product"},
    # Categories — CONFIRMED (captured 2026-08-25 from live traffic + verified
    # live): layout returns the whole group→category menu for a storefront,
    # category-group returns one group, category returns products+subcategories.
    "category_tree": {"method": "POST", "path": "/api/v1/providers/v1/layout"},
    "category_group": {"method": "POST", "path": "/api/v1/providers/v1/category-group"},
    "category": {"method": "POST", "path": "/api/v1/providers/v2/category"},
    # Cart — CONFIRMED
    "cart_get": {"method": "POST", "path": "/api/v1/providers/cart/v1/retrieve"},
    "cart_update": {"method": "POST", "path": "/api/v1/providers/cart/v1/update"},
    # Addresses / geo — CONFIRMED
    "favorite_addresses": {"method": "POST", "path": "/api/v1/providers/address/v1/get-favorite-addresses"},
    "geo_suggest": {"method": "POST", "path": "/api/v1/providers/geo/v1/suggest"},
    "geo_geocode": {"method": "POST", "path": "/api/v1/providers/geo/v1/geocode"},
    # Read-only orders
    "tracked_orders": {"method": "GET", "path": "/api/v1/providers/orders-tracking/v1/tracked-orders"},
    "order_history": {"method": "GET", "path": "/api/v1/orders/v1/history/list"},
    "order_detail": {"method": "GET", "path": "/api/v1/orders/v1/history/{orderId}"},
}


def resolve_base_url(config_base_url: str | None) -> str:
    return (config_base_url or DEFAULT_BASE_URL).rstrip("/")


def resolve_endpoint(name: str, overrides: dict[str, Any] | None) -> dict[str, str]:
    """Return the endpoint spec for ``name``, applying config overrides."""
    spec = dict(DEFAULT_ENDPOINTS[name])
    if overrides and name in overrides:
        spec.update(overrides[name])
    return spec
