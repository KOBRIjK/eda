"""Lavka catalog, shared cart and read-only orders. Checkout happens manually in Lavka."""

from __future__ import annotations

import os
from typing import Any

from mcp.server.fastmcp import FastMCP

from .auth import build_token_verifier
from .client import LavkaClient
from .config import Config, Location, load_config, save_config
from .endpoints import resolve_base_url
from .errors import (
    LavkaApiError, LavkaAuthError, LavkaCaptchaError, LavkaCatalogError, LavkaConfigError,
    LavkaLocationError, LavkaRedirectError,
)

# Host/port only matter for the HTTP transports; harmless for stdio.
_HOST = os.environ.get("YANDEX_LAVKA_MCP_HOST", "127.0.0.1")
_PORT = int(os.environ.get("YANDEX_LAVKA_MCP_PORT", "8000"))
_verifier = build_token_verifier()

mcp = FastMCP(
    "yandex-lavka",
    host=_HOST,
    port=_PORT,
    stateless_http=True,
    token_verifier=_verifier,
    auth=_verifier.auth_settings() if _verifier else None,
)


def _load() -> Config:
    return load_config()


def _err(exc: Exception) -> dict[str, Any]:
    """Only fixed messages may cross the MCP boundary, even for typed errors."""
    if isinstance(exc, LavkaAuthError):
        message = "Lavka session missing or expired. Refresh the session privately."
    elif isinstance(exc, LavkaLocationError):
        message = "Check the delivery location. Use list_addresses or set_delivery_address."
    elif isinstance(exc, LavkaConfigError):
        message = "Check Lavka configuration. Use the built-in HTTPS origin, routes and allowed headers."
    elif isinstance(exc, LavkaRedirectError):
        message = "Lavka redirect blocked. Check the session and verify the cart before retrying."
    elif isinstance(exc, LavkaCaptchaError):
        message = "Yandex captcha required. Complete manual verification on the connector network."
    elif isinstance(exc, LavkaCatalogError):
        message = "Check category and group IDs with list_categories or omit the subcategory filter."
    elif isinstance(exc, LavkaApiError) and exc.status == 409:
        message = "Lavka cart changed. Read view_cart before updating it again."
    else:
        message = "Lavka request failed. If you changed the cart, check its contents before retrying."
    return {"ok": False, "error": message}


async def _with_client(fn, *, require_location: bool = True):
    config = _load()
    if not config.is_authenticated():
        raise LavkaAuthError("Missing session.")
    if require_location and not config.location.is_set():
        raise LavkaLocationError("Missing location.")
    async with LavkaClient(config) as client:
        return await fn(client)


# -- setup / status --------------------------------------------------------


@mcp.tool()
def lavka_status() -> dict[str, Any]:
    """Show whether the Lavka session and delivery location are configured.

    Read-only. Call this first to check setup before other tools.
    """
    try:
        config = _load()
        return {
            "authenticated": config.is_authenticated(),
            "location_set": config.location.is_set(),
            "location": config.location.to_dict() if config.location.is_set() else None,
            "base_url": resolve_base_url(config.base_url) if config.base_url else "default",
        }
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def set_location(
    lat: float | None = None,
    lon: float | None = None,
    address_id: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Set the delivery location (required before catalog/cart calls).

    Provide either lat+lon coordinates or a saved address_id. Persists to config.
    """
    try:
        config = _load()
        config.location = Location(lat=lat, lon=lon, address_id=address_id, label=label)
        if not config.location.is_set():
            return {"ok": False, "error": "Provide lat+lon or address_id."}
        save_config(config)
        return {"ok": True, "location": config.location.to_dict()}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


def _apply_address(
    config: Config,
    *,
    lat: float | None,
    lon: float | None,
    city: str | None,
    street: str | None,
    house: str | None,
    label: str | None,
    flat: str | None = None,
    entrance: str | None = None,
    floor: str | None = None,
    comment: str | None = None,
    place_id: str | None = None,
    country: str | None = None,
) -> None:
    """Set the delivery location for the catalog and shared cart."""
    config.location = Location(lat=lat, lon=lon, label=label)
    address: dict[str, Any] = {}
    if city:
        address["city"] = city
    if street:
        address["street"] = street
    if house:
        address["house"] = str(house)
    if flat:
        address["flat"] = str(flat)
    if entrance:
        address["entrance"] = str(entrance)
    if floor:
        address["floor"] = str(floor)
    if comment:
        address["comment"] = comment
    config.context["additionalData"] = address
    config.context["placeId"] = place_id or ""
    config.context["country"] = country or "Россия"
    save_config(config)


@mcp.tool()
async def list_addresses() -> dict[str, Any]:
    """List your saved Lavka delivery addresses (by name). Read-only.

    Use a returned `label` with use_address to switch delivery to that place.
    """
    try:
        addresses = await _with_client(lambda c: c.list_addresses(), require_location=False)
        return {"ok": True, "addresses": addresses}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def use_address(
    name: str, flat: str | None = None, entrance: str | None = None, comment: str | None = None
) -> dict[str, Any]:
    """Switch delivery to one of your saved addresses, matched by name.

    Catalog, cart and prices are location-scoped, so this re-points everything.
    """
    try:
        addresses = await _with_client(lambda c: c.list_addresses(), require_location=False)
        key = name.strip().lower()
        match = next(
            (a for a in addresses if key in (a.get("label") or "").lower()),
            None,
        ) or next(
            (a for a in addresses if key in (a.get("full_address") or "").lower()),
            None,
        )
        if not match:
            return {"ok": False, "error": "No matching saved address. Use list_addresses first."}
        config = _load()
        _apply_address(
            config,
            lat=match.get("lat"),
            lon=match.get("lon"),
            city=match.get("city"),
            street=match.get("street"),
            house=match.get("house"),
            label=match.get("label"),
            flat=flat or match.get("flat"),
            entrance=entrance or match.get("entrance"),
            floor=match.get("floor"),
            comment=comment or match.get("comment"),
            place_id=match.get("place_id"),
            country=match.get("country"),
        )
        return {"ok": True, "location": config.location.to_dict(), "address": config.context["additionalData"]}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def set_delivery_address(
    query: str, flat: str | None = None, entrance: str | None = None, comment: str | None = None
) -> dict[str, Any]:
    """Set delivery to ANY address by free text — works for a new city.

    Resolves the address to coordinates + city/street/house via Lavka's own geo
    search. Example: set_delivery_address("Казань, улица Баумана, 1", flat="12").
    """
    try:
        resolved = await _with_client(lambda c: c.resolve_address(query), require_location=False)
        config = _load()
        _apply_address(
            config,
            lat=resolved.get("lat"),
            lon=resolved.get("lon"),
            city=resolved.get("city"),
            street=resolved.get("street"),
            house=resolved.get("house"),
            label=resolved.get("text"),
            flat=flat,
            entrance=entrance or resolved.get("entrance"),
            comment=comment,
            place_id=resolved.get("place_id"),
            country=resolved.get("country"),
        )
        return {
            "ok": True,
            "resolved": resolved.get("text"),
            "location": config.location.to_dict(),
            "address": config.context["additionalData"],
        }
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# -- catalog ---------------------------------------------------------------


@mcp.tool()
async def search_products(query: str, limit: int = 20) -> dict[str, Any]:
    """Search the Lavka catalog at the current delivery location. Read-only.

    Each result has an `id` (use it with add_to_cart) and a `slug`; get_product
    takes either.
    """
    try:
        results = await _with_client(lambda c: c.search(query, limit=limit))
        return {"ok": True, "query": query, "products": results}
    except Exception as exc:  # noqa: BLE001 - surface as tool result
        return _err(exc)


@mcp.tool()
async def get_product(product: str) -> dict[str, Any]:
    """Get one product: price, size, stock, description, nutrition. Read-only.

    `product` is an `id` or `slug` from a search result, or a Lavka link (a
    lavka.yandex.ru/good/... page or a shared ...?item=<id> link).

    `nutrition` is the КБЖУ block exactly as the product card shows it, numbers
    as Lavka gives them (nothing recomputed), or null when the card has none
    (non-food items):
    - `per_100g`: {kcal, protein, fat, carbs} per 100 g, or null.
    - `per_portion`: the same per the card's other tab, with its `label`
      ("Всё блюдо", "На упаковку", "На 50 г", ...), or null if the card has
      only one tab.
    - `default_basis`: the only tab ("per_100g" / "per_portion") when the card
      has one; null when it has both (Lavka doesn't say which one opens).
    - `portion_grams`: the portion's weight when the card states it (from the
      label, or the item's weight for a whole dish/pack), else null.
    - `warning`: null, or a note that per_portion doesn't follow from per_100g
      for that weight — Lavka's own data is wrong then; don't log it blindly.
    """
    try:
        product_info = await _with_client(lambda c: c.get_product(product))
        return {"ok": True, "product": product_info}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def list_categories(layout_slug: str = "grocery") -> dict[str, Any]:
    """Browse the Lavka catalog menu: category groups with their categories.

    Returns every `group` (id, title) and its `categories` (id, title) — use a
    category id with get_category_products. `layout_slug` picks the storefront:
    "grocery" (default) is the main food catalog; hubs like "pharmacy" (Аптека)
    and "pet_store" (Зоотовары) have their own. Read-only.
    """
    try:
        tree = await _with_client(lambda c: c.get_category_tree(layout_slug=layout_slug))
        return {"ok": True, **tree}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def get_category_group(
    group_id: str, layout_slug: str = "grocery"
) -> dict[str, Any]:
    """List the categories inside one catalog group, by group id.

    Group ids come from list_categories (each group carries an id). Read-only.
    """
    try:
        group = await _with_client(
            lambda c: c.get_category_group(group_id, layout_slug=layout_slug)
        )
        return {"ok": True, **group}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def get_category_products(
    category_id: str,
    subcategory: str | None = None,
    limit: int = 50,
    group_id: str | None = None,
    layout_slug: str = "grocery",
) -> dict[str, Any]:
    """List products in a catalog category. Read-only.

    Get `category_id` from list_categories or get_category_group. Returns the
    category's `subcategories` (id, title, product_count) plus up to `limit`
    products sorted as Lavka shows them — raise the limit to page further using
    `total_products`. Each result's `id` works with add_to_cart and its `slug`
    with get_product.

    Pass `subcategory` (an id or title from the result) to see only that shelf.
    `group_id`/`layout_slug` are only needed for non-grocery storefronts; without
    group_id the parent group is resolved via one extra lookup.
    """
    try:
        result = await _with_client(
            lambda c: c.get_category(
                category_id,
                group_id=group_id,
                subcategory=subcategory,
                limit=limit,
                layout_slug=layout_slug,
            )
        )
        return {"ok": True, **result}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# -- cart ------------------------------------------------------------------


@mcp.tool()
async def view_cart() -> dict[str, Any]:
    """Show the current cart contents and running total. Read-only.

    The cart also reports order-readiness. Watch these:
    - `warning`: a plain-language problem to fix (or null). If set, act on it.
    - each item's `unavailable_on_depot`: true = it's in the cart but CANNOT be
      ordered from the current store (only in «Большая Лавка», or sold out here).
    - `available_for_checkout`: false = the order can't be placed as-is.
    Remove/replace flagged items with update_cart_item(product_id, 0) before
    checkout.
    """
    try:
        cart = await _with_client(lambda c: c.get_cart())
        return {"ok": True, "cart": cart}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def add_to_cart(
    product_id: str, quantity: int = 1, price: float | None = None
) -> dict[str, Any]:
    """Add a product to the cart (increments if already present). No charge.

    `product_id` is the `id` from a search result. Pass `price` from the same
    search result when available (Lavka validates it on cart writes).

    IMPORTANT: search can return items that are only stocked in «Большая Лавка»
    (a different store) — they add fine but can't be ordered from the current
    one. After adding, check the returned cart's `warning` and each item's
    `unavailable_on_depot`; drop any flagged item with update_cart_item(id, 0).
    """
    try:
        cart = await _with_client(lambda c: c.add_to_cart(product_id, quantity, price=price))
        return {"ok": True, "cart": cart}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def update_cart_item(product_id: str, quantity: int) -> dict[str, Any]:
    """Set the exact quantity of a cart item. quantity=0 removes it. No charge."""
    try:
        cart = await _with_client(lambda c: c.set_cart_item(product_id, quantity))
        return {"ok": True, "cart": cart}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def clear_cart() -> dict[str, Any]:
    """Remove everything from the cart. No charge."""
    try:
        cart = await _with_client(lambda c: c.clear_cart())
        return {"ok": True, "cart": cart}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# -- orders ----------------------------------------------------------------


@mcp.tool()
async def active_orders() -> dict[str, Any]:
    """Currently tracked orders with status and ETA. Read-only.

    Covers in-progress orders (Lavka's order-tracking feed); past orders are in
    order_history.
    """
    try:
        orders = await _with_client(lambda c: c.tracked_orders(), require_location=False)
        return {"ok": True, "orders": orders}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def order_history(limit: int = 20, last_order_id: str | None = None) -> dict[str, Any]:
    """Get list of past orders. Read-only.

    Use last_order_id from the last result for pagination (pass it as last_order_id
    to fetch the next page). Returns order id, status, total, items count, date.
    """
    try:
        orders = await _with_client(
            lambda c: c.order_history(limit=limit, last_order_id=last_order_id),
            require_location=False,
        )
        return {"ok": True, "orders": orders}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def get_order(order_id: str) -> dict[str, Any]:
    """Get full details of a specific order: items, totals, address, status. Read-only.

    Pass an order_id from order_history or active_orders.
    """
    try:
        order = await _with_client(
            lambda c: c.get_order(order_id), require_location=False
        )
        return {"ok": True, "order": order}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", ""}


def run() -> None:
    # stdio for local clients; streamable-http for a remote (phone/claude.ai) deploy.
    transport = os.environ.get("YANDEX_LAVKA_MCP_TRANSPORT", "stdio")
    # Network access to the shared cart and private order history requires
    # authentication here or at an explicitly configured gateway.
    exposed = transport != "stdio" and _HOST not in _LOOPBACK_HOSTS
    opted_out = os.environ.get("YANDEX_LAVKA_MCP_ALLOW_INSECURE") == "1"
    if exposed and _verifier is None and not opted_out:
        raise SystemExit(
            "Refusing to start: transport is network-exposed HTTP but no OAuth is "
            "configured (this endpoint changes the shared cart). Set "
            "YANDEX_LAVKA_MCP_OAUTH_ISSUER, or set "
            "YANDEX_LAVKA_MCP_ALLOW_INSECURE=1 if it's fronted by your own auth."
        )
    mcp.run(transport=transport)
