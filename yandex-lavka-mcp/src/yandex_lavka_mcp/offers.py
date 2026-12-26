"""Read a Lavka catalog snapshot for the shopping list, without any I/O."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .client import _clean_text

PRICE_TTL = timedelta(hours=24)
_NET = re.compile(r"([0-9]+(?:[.,][0-9]+)?)\s*(кг|г|мл|л)", re.IGNORECASE)
_PRICE = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+)(?:[.,][0-9]+)?")


class PackageLink(BaseModel):
    """A mapping supplied by Eda for one profile, never by the catalog response."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    lavka_id: str = Field(min_length=1)
    food_id: UUID
    product_id: str | None = Field(default=None, min_length=1)
    package_id: str = Field(min_length=1)
    quantity: Decimal = Field(gt=0, allow_inf_nan=False)
    unit: Literal["g", "ml"]
    confirmed: StrictBool = False


def _net(label: Any) -> tuple[Decimal | None, str | None]:
    # A range, a multipack or a serving in the title is not a known net quantity.
    match = _NET.fullmatch(label.strip()) if isinstance(label, str) else None
    if not match:
        return None, None
    unit = match[2].lower()
    # Shift the decimal point exactly, without rounding to the ambient precision.
    scale = "e3" if unit in ("кг", "л") else ""
    value = Decimal(match[1].replace(",", ".") + scale)
    if not value:
        return None, None
    return value, "g" if unit in ("г", "кг") else "ml"


def _price(value: Any) -> str | None:
    # Never go through the float conversion used for display in the MCP.
    text = str(value).strip()
    if not _PRICE.fullmatch(text):
        return None
    amount = Decimal("".join(text.split()).replace(",", "."))
    return format(amount, "f") if amount > 0 else None


def _currency(*sources: dict[str, Any]) -> str | None:
    codes = {
        str(data[key]).strip().upper()
        for data in sources
        for key in ("currencyCode", "currency")
        if data.get(key) is not None
    }
    if len(codes) != 1:
        return None
    code = codes.pop()
    return code if re.fullmatch("[A-Z]{3}", code) else None


def _pricing(item: dict[str, Any], response: dict[str, Any]) -> dict[str, str | None]:
    # The denominator of a weight rate must never supply the package size.
    if item.get("currentPrice") is None and item.get("pricePerUnit") is not None:
        rate = item["pricePerUnit"] if isinstance(item["pricePerUnit"], dict) else {}
        basis, unit = _net(rate.get("amount"))
        per_grams = format(basis, "f") if unit == "g" else None
        return {
            "price": _price(rate.get("price")),
            "currency": _currency(response, item, rate),
            "price_basis": "weight" if per_grams else None,
            "per_grams": per_grams,
            "formula": "price * weight_g / per_grams" if per_grams else None,
        }
    return {
        "price": _price(item.get("currentPrice")),
        "currency": _currency(response, item),
        "price_basis": "package",
        "per_grams": None,
        "formula": None,
    }


def _observation(observed_at: datetime | None, as_of: datetime) -> tuple[str | None, str | None]:
    if as_of.utcoffset() is None:
        raise ValueError("as_of must include a time zone")
    if observed_at is None or observed_at.utcoffset() is None:
        return None, "unknown_time"
    observed_at = observed_at.astimezone(UTC)
    age = as_of.astimezone(UTC) - observed_at
    if age < timedelta(0):
        return observed_at.isoformat(), "future_price"
    if age >= PRICE_TTL:
        return observed_at.isoformat(), "stale_price"
    return observed_at.isoformat(), None


def _items(response: dict[str, Any]) -> tuple[str, list]:
    if isinstance(response.get("cacheProducts"), list):
        return "lavka.search", response["cacheProducts"]
    if isinstance(response.get("product"), dict):
        return "lavka.product", [response["product"]]
    if isinstance(response.get("products"), list):
        return "lavka.category", response["products"]
    raise ValueError("Expected a Lavka catalog response")


def catalog_offers(
    response: dict[str, Any],
    links: Iterable[PackageLink],
    *,
    observed_at: datetime | None,
    as_of: datetime,
) -> list[dict[str, Any]]:
    """Evaluate one location's raw snapshot at shopping-list calculation time.

    Keep the catalog order and all rejected rows. Only confirmed_pack_price
    participates in a total. A new calculation must check the original time again.
    """
    source, items = _items(response)
    timestamp, time_issue = _observation(observed_at, as_of)
    by_id: dict[str, list[PackageLink]] = defaultdict(list)
    for link in links:
        by_id[link.lavka_id].append(link)

    results = []
    for item in items:
        item = item if isinstance(item, dict) else {}
        lavka_id = item.get("id") if isinstance(item.get("id"), str) else None
        quantity, unit = _net(item.get("amount"))
        candidates = by_id.get(lavka_id, []) if lavka_id else []
        matches = [
            link for link in candidates
            if link.confirmed and (link.quantity, link.unit) == (quantity, unit)
        ]
        link = matches[0] if len(matches) == 1 else None
        pricing = _pricing(item, response)
        available = item.get("available") if isinstance(item.get("available"), bool) else None
        if item.get("isUnavailableOnDepot") is True:
            available = False

        issues = []
        if not link:
            issues.append("needs_review" if candidates else "unmatched")
        if quantity is None:
            issues.append("unknown_package")
        if available is not True:
            issues.append("unavailable" if available is False else "unknown_availability")
        if pricing["price"] is None:
            issues.append("unknown_price")
        if pricing["currency"] is None:
            issues.append("unknown_currency")
        if time_issue:
            issues.append(time_issue)
        if pricing["price_basis"] != "package":
            issues.append("weight_only" if pricing["per_grams"] else "unknown_price_basis")

        results.append({
            "lavka_id": lavka_id,
            "title": _clean_text(item.get("title")),
            "source": source,
            "food_id": str(link.food_id) if link else None,
            "product_id": link.product_id if link else None,
            "package_id": link.package_id if link else None,
            "candidates": [] if link else [
                c.model_dump(mode="json", exclude={"lavka_id", "confirmed"}) for c in candidates
            ],
            "quantity": format(quantity, "f") if quantity else None,
            "unit": unit,
            "available": available,
            **pricing,
            "observed_at": timestamp,
            "status": "review" if not link else ("excluded" if issues else "ready"),
            "issues": issues,
            "confirmed_pack_price": None if issues else pricing["price"],
        })
    return results
