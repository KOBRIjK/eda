"""Low-level async client for the Lavka internal web API.

Request bodies and response shapes below were captured live from
``lavka.yandex.ru`` (logged-in session, 2026-07-19). Every public method returns
a small trimmed dict — never the raw Lavka payload, which is large.

Key facts baked in:
- Location is ``[lon, lat]`` (note the order).
- Search returns products under ``cacheProducts``; each product's ``id`` is the
  hash used to add it to the cart, and ``deepLink`` is its slug. The
  product-detail call takes either.
- Cart writes need the current ``cartId`` + ``cartVersion`` (read them from the
  cart first) plus a fresh ``idempotencyToken``.
- Order totals live in the cart response (``totalItemsPrice`` /
  ``totalPriceValue``), not in a dedicated checkout endpoint.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import uuid
from typing import Any
from urllib.parse import quote, unquote

import httpx

from .config import Config
from .endpoints import DEFAULT_BASE_URL, LAVKA_HOST, resolve_base_url, resolve_endpoint
from .errors import (
    LavkaApiError, LavkaAuthError, LavkaCaptchaError, LavkaCatalogError, LavkaConfigError,
    LavkaLocationError, LavkaRedirectError,
)

_DEFAULT_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Origin": DEFAULT_BASE_URL,
    "Referer": DEFAULT_BASE_URL + "/",
    "X-Requested-With": "XMLHttpRequest",
}

_MAX_RETRIES = 2
_RETRY_BACKOFF_SECONDS = 0.5
_CART_CONFLICT_RETRIES = 3  # re-read + retry on cartVersion 409 (shared-cart concurrency)

# The Lavka cart is ONE shared server-side resource per account. Serialize this
# process's own cart writes so parallel tool calls don't self-collide on the
# optimistic-concurrency version; cross-process collisions are handled by the
# 409 re-read/retry in _cart_mutate.
_CART_WRITE_LOCK = asyncio.Lock()

# The homepage embeds two tokens: authProxyCsrfToken is sent as X-CSRF-Token,
# while csrfToken belongs in X-CSRF-Token-Bff. Older pages had only csrfToken.
# Match JSON string escapes as well (e.g. an escaped slash in a token).
_CSRF_RE = re.compile(r'"csrfToken"\s*:\s*("(?:[^"\\]|\\.)*")')
_AUTH_PROXY_CSRF_RE = re.compile(r'"authProxyCsrfToken"\s*:\s*("(?:[^"\\]|\\.)*")')


def _omit_session_urls(record: logging.LogRecord) -> bool:
    # HTTPX INFO includes both the order detail path and the history cursor.
    return DEFAULT_BASE_URL not in record.getMessage()


logging.getLogger("httpx").addFilter(_omit_session_urls)
# Transport debug traces can contain response headers, including Set-Cookie.
_httpcore_log = logging.getLogger("httpcore")
_httpcore_log.setLevel(max(_httpcore_log.level, logging.WARNING))


async def _check_origin(request: httpx.Request) -> None:
    url = request.url
    if (
        url.scheme != "https"
        or url.host != LAVKA_HOST
        or url.port not in (None, 443)
        or url.userinfo
        or request.headers.get("host") != LAVKA_HOST
    ):
        raise LavkaConfigError("Unexpected Lavka request destination.")


async def _reject_redirect(response: httpx.Response) -> None:
    # Applies to both the CSRF bootstrap/refresh and every API call, before parsing.
    if 300 <= response.status_code < 400:
        raise LavkaRedirectError("Lavka redirect blocked.", status=response.status_code)


def _pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _dig(data: Any, *keys: str) -> Any:
    """Recursively dive into nested dicts by keys; returns None on any miss."""
    cur = data
    for k in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _clean_text(text: Any) -> str:
    """Lavka marks up titles for the browser: soft hyphens, <notr>…</notr>, &laquo;."""
    return html.unescape(re.sub(r"</?notr>", "", str(text or "").replace("\xad", "")))


def _to_amount(value: Any) -> float | None:
    """Normalize a Lavka price value (str/int/float/None) to a float."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(" ", "").replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


_PFC_FIELDS = {"calories": "kcal", "protein": "protein", "fat": "fat", "carbohydrate": "carbs"}
_WEIGHT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(кг|г)\b", re.IGNORECASE)


def _grams(text: Any) -> float | None:
    """A weight written as "50 г" / "1,2 кг", in grams; None for anything else."""
    m = _WEIGHT_RE.search(str(text or ""))
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    return value * 1000 if m.group(2).lower() == "кг" else value


def _product_ref(ref: str) -> str:
    """A product id, slug or Lavka link -> what the product API takes (id or slug)."""
    text = unquote(ref.strip())
    # Share links: .../external?service=grocery&href=?item=<id>:st-md...
    m = re.search(r"[?&]item=([0-9A-Za-z]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"/good/([^/?#]+)", text)
    return m.group(1) if m else text


def _new_idempotency_token() -> str:
    return uuid.uuid4().hex


class LavkaClient:
    """Async client. Use as an async context manager."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._base_url = resolve_base_url(config.base_url)
        self._client: httpx.AsyncClient | None = None
        self._csrf_token: str | None = None
        self._auth_proxy_csrf_token: str | None = None

    async def __aenter__(self) -> "LavkaClient":
        headers = httpx.Headers(_DEFAULT_HEADERS)
        for name, value in self._config.headers.items():
            if name.lower() not in {"accept", "accept-language", "user-agent"}:
                raise LavkaConfigError("Unsupported custom Lavka header.")
            headers[name] = value
        cookies = httpx.Cookies()
        for name, value in self._config.cookies.items():
            cookies.set(name, value, domain=LAVKA_HOST, path="/")
        for cookie in cookies.jar:
            cookie.secure = True
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            cookies=cookies,
            timeout=httpx.Timeout(20.0),
            trust_env=False,
            follow_redirects=False,
            event_hooks={"request": [_check_origin], "response": [_reject_redirect]},
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- context / request plumbing ---------------------------------------

    def _position(self) -> dict[str, Any]:
        loc = self._config.location
        if loc.lat is not None and loc.lon is not None:
            return {"location": [loc.lon, loc.lat]}  # [lon, lat]
        return {}

    def _ctx(self, key: str, default: Any = None) -> Any:
        return self._config.context.get(key, default)

    def _base_body(self) -> dict[str, Any]:
        """Fields Lavka wants on nearly every call."""
        body: dict[str, Any] = {
            "depotType": self._ctx("depotType", "regular"),
            "currencySign": self._ctx("currencySign", "₽"),
        }
        pos = self._position()
        if pos:
            body["position"] = pos
        ad = self._ctx("additionalData")
        if ad:
            body["additionalData"] = ad
        return body

    def _lavka_headers(self) -> dict[str, str]:
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "X-Lavka-Web-Locale": str(self._ctx("locale", "ru-RU")),
            "X-Lavka-Web-City": str(self._ctx("webCity", "213")),
            "X-Captcha-Service": "lavka",
            "X-Captcha-Language": "ru",
        }
        if self._auth_proxy_csrf_token:
            headers["X-CSRF-Token"] = self._auth_proxy_csrf_token
        elif self._csrf_token:
            # Compatibility with older pages that expose only one token.
            headers["X-CSRF-Token"] = self._csrf_token
        if self._csrf_token:
            headers["X-CSRF-Token-Bff"] = self._csrf_token
        return headers

    async def _ensure_csrf(self, *, force: bool = False) -> None:
        """Fetch the anti-CSRF token from the Lavka homepage HTML if we lack one."""
        if (self._csrf_token or self._auth_proxy_csrf_token) and not force:
            return
        assert self._client is not None
        try:
            resp = await self._client.get("/")
        except httpx.HTTPError:
            raise LavkaApiError("Lavka session request failed.") from None
        if resp.status_code in (401, 403):
            raise LavkaAuthError(
                f"Lavka session is not authorized (HTTP {resp.status_code}). "
                "Re-capture your Yandex cookies."
            )
        if not resp.is_success:
            raise LavkaApiError("Lavka session request failed.", status=resp.status_code)
        match = _CSRF_RE.search(resp.text)
        proxy_match = _AUTH_PROXY_CSRF_RE.search(resp.text)
        self._csrf_token = json.loads(match.group(1)) if match else None
        self._auth_proxy_csrf_token = (
            json.loads(proxy_match.group(1)) if proxy_match else None
        )

    async def _call(
        self,
        name: str,
        payload: dict[str, Any] | None = None,
        *,
        retry: bool = True,
        params: dict[str, Any] | None = None,
        path_params: dict[str, Any] | None = None,
    ) -> Any:
        if self._client is None:
            raise LavkaConfigError("Client used outside of an async context.")
        spec = resolve_endpoint(name, self._config.endpoints)
        method = spec["method"].upper()
        # Resolve path placeholders and query params once, before the retry
        # loop, so retries reuse the same values.
        path = spec["path"]
        if path_params:
            if any(str(value).strip() in {"", ".", ".."} for value in path_params.values()):
                raise LavkaApiError("Invalid Lavka path parameter.")
            path = path.format(
                **{k: quote(str(v), safe="") for k, v in path_params.items()}
            )
        kwargs: dict[str, Any] = {}
        if payload is not None and method != "GET":
            kwargs["json"] = payload
        if params is not None:
            kwargs["params"] = params

        max_retries = _MAX_RETRIES if retry else 0
        await self._ensure_csrf()
        csrf_refreshed = False
        attempt = 0
        while True:
            try:
                resp = await self._client.request(
                    method, path, headers=self._lavka_headers(), **kwargs
                )
            except httpx.HTTPError:
                if attempt < max_retries:
                    attempt += 1
                    await asyncio.sleep(_RETRY_BACKOFF_SECONDS * attempt)
                    continue
                raise LavkaApiError("Lavka network request failed.") from None

            if resp.status_code in (401, 403):
                # A stale CSRF token also shows up as 401 — refresh once and retry
                # before concluding the session itself is dead. Doesn't use up a
                # retry, and is safe even for non-retry calls: the request was
                # rejected, so it never took effect.
                if not csrf_refreshed:
                    csrf_refreshed = True
                    await self._ensure_csrf(force=True)
                    continue
                raise LavkaAuthError(
                    f"Lavka session is not authorized (HTTP {resp.status_code}). "
                    "Re-capture your Yandex cookies."
                )
            if resp.status_code >= 500 and attempt < max_retries:
                attempt += 1
                await asyncio.sleep(_RETRY_BACKOFF_SECONDS * attempt)
                continue
            if resp.status_code >= 400:
                # Keep the upstream body server-side; don't echo it to the caller.
                raise LavkaApiError(
                    f"Lavka API error on {name}: HTTP {resp.status_code}",
                    status=resp.status_code,
                )
            try:
                data = resp.json()
            except ValueError:
                raise LavkaApiError("Invalid Lavka response.") from None
            # Yandex anti-bot answers 200 with a captcha instead of data. It is
            # decided by the caller's IP (same cookies work from another network).
            if isinstance(data, dict) and data.get("type") == "captcha":
                raise LavkaCaptchaError("Yandex captcha requires manual verification.")
            return data

    # -- trimming ----------------------------------------------------------

    @staticmethod
    def _trim_product(item: dict[str, Any]) -> dict[str, Any]:
        return {
            # `id` (a hash) is what add_to_cart needs; get_product takes it or the
            # `slug` (deepLink, the product page's path).
            "id": _pick(item, "id", "product_id"),
            "slug": _pick(item, "deepLink", "slug", "productId"),
            "title": _clean_text(_pick(item, "title", "name")),
            "price": _to_amount(_pick(item, "currentPrice", "price", "pricePerItem")),
            "old_price": _to_amount(_pick(item, "oldPrice", "old_price")),
            "quantity_label": _pick(item, "amount", "quantity", "weight", default=""),
            "in_stock": _pick(item, "available", "in_stock", "inStock", default=True),
        }

    @staticmethod
    def _trim_category(info: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": _pick(info, "id"),
            "title": _clean_text(info.get("title")),
            "slug": _pick(info, "deepLink"),
            "available": bool(_pick(info, "available", default=True)),
        }

    @staticmethod
    def _trim_cart_item(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": _pick(item, "id", "product_id"),
            "title": _clean_text(_pick(item, "title", "name")),
            "quantity": _pick(item, "quantity", "count", "qty", default=1),
            "price": _to_amount(_pick(item, "currentPrice", "price")),
            "quantity_label": _pick(item, "amount", "weight", default=""),
            # True = in the cart but NOT orderable from the current depot (it's
            # only stocked in "Большая Лавка"/supermarket, or sold out here).
            "unavailable_on_depot": bool(_pick(item, "isUnavailableOnDepot", default=False)),
        }

    def _normalize_cart(self, raw: Any) -> dict[str, Any]:
        data = raw.get("cart") if isinstance(raw, dict) and "cart" in raw else raw
        data = data if isinstance(data, dict) else {}
        items = data.get("items") if isinstance(data.get("items"), list) else []
        items = [i for i in items if isinstance(i, dict)]
        if not items:
            return {
                "cart_id": _pick(data, "cartId"),
                "cart_version": _pick(data, "cartVersion"),
                "items": [],
                "item_count": 0,
                "subtotal": 0.0,
                "discount": 0.0,
                "delivery_fee": 0.0,
                "total": 0.0,
                "eta": None,
                "available_for_checkout": None,
                "checkout_blocked_reason": None,
                "unavailable_items": [],
                "warning": None,
            }
        # Real breakdown from explicit cart fields (not inferred):
        #   total = subtotal - discount + delivery
        subtotal = _to_amount(_pick(data, "totalItemsPrice", "totalItemsPriceValue"))
        total = _to_amount(_pick(data, "totalPriceValue", "totalPrice"))
        discount = _to_amount(_pick(data, "totalDiscountValue")) or 0.0
        order_conditions = data.get("orderConditions") if isinstance(data.get("orderConditions"), dict) else {}
        delivery = _to_amount(_pick(order_conditions, "deliveryCost", "fullDeliveryCost"))
        if delivery is None and subtotal is not None and total is not None:
            # Fallback if the explicit field is missing.
            delivery = max(0.0, round(total - subtotal + discount, 2))
        trimmed = [self._trim_cart_item(it) for it in items]
        unavailable = [i["title"] for i in trimmed if i.get("unavailable_on_depot")]
        available_for_checkout = _pick(data, "availableForCheckout")
        blocked_reason = _pick(data, "checkoutUnavailableReason")
        # A plain-language warning the model reads and acts on (not just a flag).
        warning = None
        if unavailable:
            warning = (
                "These items are in the cart but CANNOT be ordered from the current "
                "store — they exist only in «Большая Лавка» (the big store) or are "
                f"sold out here: {', '.join(unavailable)}. Remove or replace them "
                "(update_cart_item(..., 0)) before checkout, or the order will fail."
            )
        elif available_for_checkout is False:
            warning = (
                "The cart cannot be checked out right now"
                + (f" (reason: {blocked_reason})" if blocked_reason else "")
                + ". Fix the flagged items before ordering."
            )
        return {
            "cart_id": _pick(data, "cartId"),
            "cart_version": _pick(data, "cartVersion"),
            "items": trimmed,
            "item_count": _pick(data, "totalItemsCount", default=len(items)),
            "subtotal": subtotal,
            "discount": discount,
            "delivery_fee": delivery,
            "total": total,
            "eta": _pick(order_conditions, "eta"),
            # Ordering-readiness: available_for_checkout False => don't try to order.
            "available_for_checkout": available_for_checkout,
            "checkout_blocked_reason": blocked_reason,
            "unavailable_items": unavailable,
            "warning": warning,
        }

    # -- catalog -----------------------------------------------------------

    async def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        body = {
            **self._base_body(),
            "text": query,
            "productsLimit": limit,
            "subcategoriesLimit": 0,
            "useRetail": self._ctx("useRetail", True),
            "source": "manual_input",
        }
        raw = await self._call("search", body)
        products = raw.get("cacheProducts") if isinstance(raw, dict) else None
        products = products if isinstance(products, list) else []
        return [self._trim_product(p) for p in products if isinstance(p, dict)][:limit]

    @staticmethod
    def _nutrition(product: dict[str, Any]) -> dict[str, Any] | None:
        """КБЖУ as the product card shows it: numbers passed through, never recomputed.

        The portion tab exists only when some value has a portion figure (as on
        the web card). Lavka sends no "selected tab" flag: its website opens the
        first of pfcSettings.orderPfcBlocks and the app often opens the other one,
        so with two tabs the default is unknown (None). `warning` flags a portion
        that doesn't follow from per_100g; the numbers themselves stay as sent.
        """
        pfc = _dig(product, "options", "ingredients") or {}
        traits = [t for t in pfc.get("pfcTraits") or [] if isinstance(t, dict) and t.get("id") in _PFC_FIELDS]
        settings = pfc.get("pfcSettings") or {}

        def block(measure: str) -> dict[str, Any] | None:
            values: dict[str, Any] = dict.fromkeys(_PFC_FIELDS.values())
            for t in traits:
                values[_PFC_FIELDS[t["id"]]] = _to_amount(_dig(t, "measures", measure))
            return values if any(v is not None for v in values.values()) else None

        tabs = {"per100g": block("per100g"), "per_portion": block("perPortion")}
        if not any(tabs.values()):
            return None  # not food, or no data on the card
        portion_grams = None
        if tabs["per_portion"]:
            label = settings.get("perPortionTitle")
            tabs["per_portion"]["label"] = label
            # "На 50 г" names its weight; "Всё блюдо" / "На упаковку" is the whole item.
            portion_grams = _grams(label)
            if portion_grams is None and re.search(r"упаковк|блюдо", str(label or ""), re.IGNORECASE):
                portion_grams = _grams(product.get("amount"))
        present = [b for b in tabs if tabs[b]]
        default = None if len(present) > 1 else ("per_100g" if present[0] == "per100g" else "per_portion")
        warning = None
        per_100g, per_portion = tabs["per100g"], tabs["per_portion"]
        if per_100g and per_portion and portion_grams:
            # Lavka's portion is per_100g × grams / 100 truncated to 0.1; allow that
            # plus per_100g's own rounding. Seen beyond it: 30 g values under "На 300 г".
            tolerance = 0.1 + 0.05 * portion_grams / 100 + 1e-9
            if any(
                abs(per_100g[k] * portion_grams / 100 - per_portion[k]) > tolerance
                for k in _PFC_FIELDS.values()
                if per_100g[k] is not None and per_portion[k] is not None
            ):
                warning = (
                    f"Lavka's data disagrees with itself: per_portion ({per_portion['label']}) is not "
                    f"per_100g scaled to {portion_grams:g} g, so one of them is wrong in Lavka's "
                    "catalog (its card shows the same). Don't log per_portion as is: ask the user, "
                    "or use per_100g with the weight actually eaten."
                )
        return {
            "per_100g": per_100g,
            "per_portion": per_portion,
            "default_basis": default,
            "portion_grams": portion_grams,
            "warning": warning,
        }

    async def get_product(self, ref: str) -> dict[str, Any]:
        body = {
            **self._base_body(),
            "productId": _product_ref(ref),
            "needCatalogPaths": True,
            "isEcomboReward": False,
            "rewardPriceTemplate": "",
            "enableUnavailable": True,
        }
        raw = await self._call("product", body)
        product = raw.get("product") if isinstance(raw, dict) else None
        product = product if isinstance(product, dict) else {}
        detail = self._trim_product(product)
        detail["description"] = _pick(product, "description", "longTitle", default="")
        detail["brand"] = _pick(product, "brand", default="")
        detail["nutrition"] = self._nutrition(product)
        return detail

    # -- categories ---------------------------------------------------------

    async def get_category_tree(self, *, layout_slug: str = "grocery") -> dict[str, Any]:
        """The full category menu of a storefront: groups with their categories.

        ``layout_slug`` picks the storefront: "grocery" is the main food catalog;
        hubs like "pharmacy" (Аптека) and "pet_store" (Зоотовары) have their own.
        Group ids feed get_category_group; category ids feed get_category.
        """
        body = {**self._base_body(), "layoutSlug": layout_slug}
        raw = await self._call("category_tree", body)
        raw = raw if isinstance(raw, dict) else {}
        groups = []
        for section in raw.get("sections") or []:
            if not isinstance(section, dict):
                continue
            group_info = _dig(section, "categoryGroup", "categoryGroupInfo")
            group_info = group_info if isinstance(group_info, dict) else {}
            categories = [
                self._trim_category(c["categoryInfo"])
                for c in section.get("categories") or []
                if isinstance(c, dict) and isinstance(c.get("categoryInfo"), dict)
            ]
            groups.append(
                {
                    "id": group_info.get("id"),
                    "title": _clean_text(group_info.get("title")),
                    "slug": group_info.get("deepLink"),
                    "categories": categories,
                }
            )
        return {
            "layout_slug": layout_slug,
            "groups": groups,
            "group_count": len(groups),
            "category_count": sum(len(g["categories"]) for g in groups),
        }

    async def _find_group_for_category(
        self, category_id: str, *, layout_slug: str
    ) -> tuple[str | None, str | None]:
        """Locate which group contains ``category_id`` by walking the tree."""
        tree = await self.get_category_tree(layout_slug=layout_slug)
        titles: list[str] = []
        for group in tree["groups"]:
            titles.append(f"{group['title']} ({group['id']})")
            for cat in group["categories"]:
                if cat.get("id") == category_id or cat.get("slug") == category_id:
                    return group["id"], group["title"]
        raise LavkaCatalogError(
            f"Category {category_id!r} not found in the {layout_slug!r} catalog. "
            f"Known groups: {titles}"
        )

    async def get_category_group(
        self, group_id: str, *, layout_slug: str = "grocery"
    ) -> dict[str, Any]:
        """The categories inside one catalog group, by its group id."""
        body = {**self._base_body(), "layoutSlug": layout_slug, "groupId": group_id}
        raw = await self._call("category_group", body)
        raw = raw if isinstance(raw, dict) else {}
        # The response's `products` array holds tile metadata: one entry typed
        # "category_group" (the group itself) and its categories typed "category".
        group: dict[str, Any] = {"id": group_id, "title": ""}
        categories: list[dict[str, Any]] = []
        for entry in raw.get("products") or []:
            if not isinstance(entry, dict):
                continue
            etype = entry.get("type")
            if etype == "category_group":
                group = {"id": entry.get("id"), "title": _clean_text(entry.get("title"))}
            elif etype == "category":
                categories.append(self._trim_category(entry))
        return {"layout_slug": layout_slug, "group": group, "categories": categories}

    async def get_category(
        self,
        category_id: str,
        *,
        group_id: str | None = None,
        subcategory: str | None = None,
        limit: int = 50,
        layout_slug: str = "grocery",
    ) -> dict[str, Any]:
        """Products in a category + its subcategory tree.

        Lavka serves whole categories here (not subcategories directly), so all
        products of the category come back at once — pass ``subcategory`` (an id
        or title from the result) to narrow them. Without ``group_id`` the parent
        group is resolved via an extra tree lookup.
        """
        gid = group_id
        group_title: str | None = None
        if not gid:
            gid, group_title = await self._find_group_for_category(
                category_id, layout_slug=layout_slug
            )
            if not gid:
                raise LavkaCatalogError(
                    f"No parent group found for category {category_id!r}; pass "
                    "group_id explicitly."
                )
        body = {
            **self._base_body(),
            "modes": ["grocery"],
            "categoryId": category_id,
            "categorySlugPath": {"layoutSlug": layout_slug, "groupId": gid},
        }
        raw = await self._call("category", body)
        raw = raw if isinstance(raw, dict) else {}

        cg = raw.get("categoryGroup") if isinstance(raw.get("categoryGroup"), dict) else {}
        category_meta: dict[str, Any] = {}
        subcategories: dict[str, dict[str, Any]] = {}
        top_good_ids: list[str] = []

        def walk(nodes: Any, current_sub: str | None) -> None:
            for node in nodes if isinstance(nodes, list) else []:
                if not isinstance(node, dict):
                    continue
                value = node.get("value") if isinstance(node.get("value"), dict) else {}
                vtype = value.get("type")
                vid = value.get("id")
                if vtype == "category":
                    if not category_meta:
                        category_meta.update(self._trim_category(value))
                    walk(node.get("items"), current_sub)
                elif vtype == "subcategory":
                    subcategories[vid] = {"id": vid, "title": _clean_text(value.get("title")), "product_ids": []}
                    walk(node.get("items"), vid)
                elif vtype == "good" and vid:
                    top_good_ids.append(vid)
                    if current_sub:
                        subcategories[current_sub]["product_ids"].append(vid)

        walk(raw.get("categories"), None)

        products_raw = [p for p in raw.get("products") or [] if isinstance(p, dict)]
        by_id = {_pick(p, "id"): p for p in products_raw}

        chosen_ids: list[str] | None = None
        if subcategory:
            key = str(subcategory).strip().lower()
            match = next(
                (
                    s
                    for s in subcategories.values()
                    if s["id"] == subcategory or s["title"].strip().lower() == key
                ),
                None,
            ) or next(
                (s for s in subcategories.values() if key in s["title"].strip().lower()),
                None,
            )
            if not match:
                names = [s["title"] for s in subcategories.values()]
                raise LavkaCatalogError(
                    f"Subcategory {subcategory!r} not found in this category. "
                    f"Available: {names}"
                )
            chosen_ids = match["product_ids"]

        if chosen_ids is None:
            # The layout tree references only the first page of goods per node,
            # so append anything the flat list has beyond it (keeps order).
            tree_ids = list(dict.fromkeys(top_good_ids))
            rest = [pid for pid in by_id if pid not in set(tree_ids)]
            pool = tree_ids + rest
        else:
            pool = chosen_ids
        seen: set[Any] = set()
        ordered: list[dict[str, Any]] = []
        total = 0
        for pid in pool:
            if pid in seen:
                continue
            seen.add(pid)
            p = by_id.get(pid)
            if p is None:
                continue
            total += 1
            if len(ordered) < max(0, limit):
                ordered.append(self._trim_product(p))

        subs_out = [
            {"id": s["id"], "title": s["title"], "product_count": len(s["product_ids"])}
            for s in subcategories.values()
        ]
        return {
            "layout_slug": layout_slug,
            "category": category_meta or {"id": category_id},
            "group": {"id": gid, "title": group_title or _pick(cg, "title", default="")},
            "subcategories": subs_out,
            "products": ordered,
            "total_products": total,
        }

    # -- cart --------------------------------------------------------------

    async def _get_cart_raw(self) -> dict[str, Any]:
        raw = await self._call("cart_get", self._base_body())
        data = raw.get("cart") if isinstance(raw, dict) and "cart" in raw else raw
        return data if isinstance(data, dict) else {}

    async def get_cart(self) -> dict[str, Any]:
        return self._normalize_cart(await self._get_cart_raw())

    def _cart_write_body(self, items: list[dict[str, Any]], cart: dict[str, Any]) -> dict[str, Any]:
        return {
            "items": items,
            "deliveryTimeInfo": self._ctx("deliveryTimeInfo"),
            "deliveryType": self._ctx("deliveryType"),
            "position": self._position(),
            "additionalData": self._ctx("additionalData") or {},
            "cartId": cart.get("cartId"),
            "cartVersion": cart.get("cartVersion"),
            "idempotencyToken": _new_idempotency_token(),
            "isUserOrderEdit": False,
            "depotType": self._ctx("depotType", "regular"),
        }

    @staticmethod
    def _item_id(it: dict[str, Any]) -> Any:
        return _pick(it, "id", "product_id")

    @classmethod
    def _current_qty(cls, cart: dict[str, Any], product_id: str) -> int:
        for it in cart.get("items") or []:
            if isinstance(it, dict) and cls._item_id(it) == product_id:
                try:
                    return int(float(it.get("quantity") or it.get("count") or 0))
                except (TypeError, ValueError):
                    return 0
        return 0

    @classmethod
    def _price_of(cls, cart: dict[str, Any], product_id: str) -> Any:
        """Lavka validates a numeric `price` on every cart write, including
        removals — reuse the price already in the cart for this item."""
        for it in cart.get("items") or []:
            if isinstance(it, dict) and cls._item_id(it) == product_id:
                return _pick(it, "price", "currentPrice")
        return None

    def _cart_item_body(self, product_id: str, quantity: int, price: Any) -> dict[str, Any]:
        return {
            "id": product_id,
            "quantity": str(quantity),
            "pricePerCount": "1",
            "quantityType": "unit",
            "price": ("" if price is None else str(price)),
            "title": "",
            "currency": "RUB",
        }

    async def _cart_mutate(self, build_items) -> dict[str, Any]:
        """Read-modify-write a cart update, robust to the cart being a single
        shared server-side resource under optimistic concurrency.

        The cart is guarded by `cartVersion`; a concurrent writer (parallel tool
        calls, a second session, or the Lavka app) makes our write 409. We
        serialize our own writes with a process lock, and on a 409 re-read the
        fresh cart and rebuild the update — so concurrent adds queue up instead
        of erroring. ``build_items(cart_raw)`` returns the item bodies to send,
        recomputed from the just-read cart each attempt (None/[] = nothing to do).
        """
        async with _CART_WRITE_LOCK:
            for attempt in range(_CART_CONFLICT_RETRIES + 1):
                cart = await self._get_cart_raw()
                items = build_items(cart)
                if not items:
                    return self._normalize_cart(cart)
                try:
                    raw = await self._call("cart_update", self._cart_write_body(items, cart))
                    return self._normalize_cart(raw)
                except LavkaApiError as exc:
                    if exc.status == 409 and attempt < _CART_CONFLICT_RETRIES:
                        await asyncio.sleep(_RETRY_BACKOFF_SECONDS * (attempt + 1))
                        continue
                    raise
        raise LavkaApiError("cart update failed after conflict retries", status=409)

    async def add_to_cart(
        self, product_id: str, quantity: int = 1, *, price: float | None = None
    ) -> dict[str, Any]:
        # cart_update sets an ABSOLUTE quantity, so add = current + delta.
        def build(cart: dict[str, Any]) -> list[dict[str, Any]]:
            target = self._current_qty(cart, product_id) + quantity
            p = price if price is not None else self._price_of(cart, product_id)
            return [self._cart_item_body(product_id, target, p)]

        result = await self._cart_mutate(build)
        # Verify the item actually landed. Lavka silently drops items that turn
        # out to be unavailable at the current store — the caller must know.
        if not any(i.get("id") == product_id for i in result.get("items") or []):
            note = (
                "This item did NOT end up in the cart — Lavka dropped it (sold out "
                "at the current store, or only in «Большая Лавка»). Re-add to retry, "
                "or pick an in-stock alternative; do not assume it was added."
            )
            result["warning"] = f"{result['warning']} {note}".strip() if result.get("warning") else note
        return result

    async def set_cart_item(self, product_id: str, quantity: int) -> dict[str, Any]:
        def build(cart: dict[str, Any]) -> list[dict[str, Any]]:
            return [self._cart_item_body(product_id, quantity, self._price_of(cart, product_id))]

        return await self._cart_mutate(build)

    async def clear_cart(self) -> dict[str, Any]:
        def build(cart: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                self._cart_item_body(self._item_id(it), 0, _pick(it, "price", "currentPrice"))
                for it in (cart.get("items") or [])
                if isinstance(it, dict) and self._item_id(it)
            ]

        return await self._cart_mutate(build)

    # -- addresses / geo ---------------------------------------------------

    async def list_addresses(self) -> list[dict[str, Any]]:
        """The user's saved Lavka delivery addresses."""
        raw = await self._call("favorite_addresses", {})
        arr = raw if isinstance(raw, list) else (
            list(raw.values()) if isinstance(raw, dict) else []
        )
        out = []
        for a in arr:
            if not isinstance(a, dict):
                continue
            ad = a.get("address") or {}
            loc = ad.get("location") or []
            lon, lat = (loc[0], loc[1]) if isinstance(loc, list) and len(loc) >= 2 else (None, None)
            out.append(
                {
                    "address_id": a.get("addressId"),
                    "label": _pick(ad, "label", "shortAddress", "fullAddress"),
                    "city": ad.get("city"),
                    "street": ad.get("street"),
                    "house": ad.get("house"),
                    "short_address": ad.get("shortAddress"),
                    "full_address": ad.get("fullAddress"),
                    "place_id": ad.get("placeId"),
                    "country": ad.get("country"),
                    "flat": ad.get("flat"),
                    "entrance": ad.get("entrance"),
                    "floor": ad.get("floor"),
                    "comment": ad.get("comment"),
                    "lat": lat,
                    "lon": lon,
                }
            )
        return out

    async def resolve_address(self, query: str) -> dict[str, Any]:
        """Resolve free-text address → coords + structured city/street/house.

        Works for any city: geo-suggest picks the best match, reverse-geocode
        fills in the structured fields.
        """
        sbody: dict[str, Any] = {"query": query, "action": "user_input", "lang": "ru"}
        pos = self._position()
        if pos.get("location"):
            lon, lat = pos["location"][0], pos["location"][1]
            sbody["location"] = {"lat": lat, "lon": lon}
        sres = await self._call("geo_suggest", sbody)
        suggestions = sres if isinstance(sres, list) else next(
            (v for v in (sres.values() if isinstance(sres, dict) else []) if isinstance(v, list)),
            [],
        )
        first = next(
            (s for s in suggestions if isinstance(s, dict) and isinstance(s.get("position"), list)),
            None,
        )
        if not first:
            raise LavkaLocationError("No matching address.")
        lon, lat = first["position"][0], first["position"][1]
        gres = await self._call(
            "geo_geocode",
            {"point": {"lon": lon, "lat": lat}, "lang": "ru", "suppressError": True, "action": "pin_drop"},
        )
        g = gres if isinstance(gres, dict) else {}
        return {
            "lat": _to_amount(_pick(g, "lat")) or lat,
            "lon": _to_amount(_pick(g, "lon")) or lon,
            "city": g.get("city"),
            "street": g.get("street"),
            "house": g.get("house"),
            "entrance": g.get("entrance"),
            "place_id": _pick(g, "uri") or _pick(first, "uri"),
            "country": g.get("country"),
            "text": _pick(g, "text") or _pick(first, "full", "label", "title"),
        }

    async def tracked_orders(self) -> list[dict[str, Any]]:
        raw = await self._call("tracked_orders")
        orders = raw.get("orders") if isinstance(raw, dict) else raw
        orders = orders if isinstance(orders, list) else []
        trimmed = []
        for o in orders:
            if not isinstance(o, dict):
                continue
            trimmed.append(
                {
                    "order_id": _pick(o, "orderId", "order_id", "id", "shortOrderId"),
                    "status": _pick(o, "status", "state"),
                    "eta_minutes": _pick(o, "eta", "etaMinutes"),
                    "title": _pick(o, "title", "statusTitle"),
                    "total": _to_amount(_pick(o, "totalPriceValue", "total", "totalPrice")),
                    "items_count": _pick(o, "itemsCount", "totalItemsCount"),
                    "created_at": _pick(o, "createdAt", "created_at", "date"),
                }
            )
        return trimmed

    @staticmethod
    def _trim_order(order: dict[str, Any]) -> dict[str, Any]:
        """The summary fields shared by the history list and one order's detail."""
        info = _dig(order, "deliveryInfo") or order
        calc = _dig(order, "calculation") or {}
        return {
            "order_id": _pick(info, "orderId", "id"),
            "short_order_id": _pick(info, "shortOrderId"),
            "status": _pick(info, "status"),
            "is_canceled": bool(_pick(info, "isCanceled", default=False)),
            "is_failed": bool(_pick(info, "isFailed", default=False)),
            "date": _pick(info, "date"),
            "created_at": _pick(info, "createdAt"),
            "address": _pick(info, "address"),
            "items_count": len(_dig(order, "positions") or []),
            "total": _to_amount(_dig(calc, "finalCost")),
            "products_price": _to_amount(order.get("productsPrice")),
            "delivery_cost": _to_amount(_dig(calc, "deliveryCost")),
            "discount": _to_amount(_dig(calc, "discount")),
        }

    async def order_history(self, limit: int = 20, last_order_id: str | None = None) -> list[dict[str, Any]]:
        """Past orders, newest first; pass the last one's id to get the next page."""
        params: dict[str, Any] = {"count": limit}
        if last_order_id:
            params["lastOrderId"] = last_order_id
        data = await self._call("order_history", params=params)
        return [self._trim_order(o) for o in _dig(data, "data", "orders") or [] if isinstance(o, dict)]

    async def get_order(self, order_id: str) -> dict[str, Any]:
        """One order in full: the summary plus its items."""
        raw = await self._call("order_detail", path_params={"orderId": order_id})
        data = _dig(raw, "data") or raw
        data = data if isinstance(data, dict) else {}
        items = [
            {
                "id": _pick(p, "id"),
                "title": _clean_text(_pick(p, "title", "name")),
                "quantity": _pick(p, "count", "quantity", default=1),
                "price": _to_amount(_pick(p, "price")),
                "total": _to_amount(_pick(p, "totalPrice")),
                "type": _pick(p, "type"),
            }
            for p in _dig(data, "positions") or []
            if isinstance(p, dict)
        ]
        return {
            **self._trim_order(data),
            "items": items,
            "products_price_initial": _to_amount(data.get("productsPriceInitial")),
            "currency": _dig(data, "calculation", "currencyCode"),
        }
