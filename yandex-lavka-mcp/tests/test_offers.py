"""L1 → B1 on synthetic search, category and product responses only."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from yandex_lavka_mcp.offers import PackageLink, catalog_offers

NOW = datetime(2026, 12, 26, 15, tzinfo=timezone(timedelta(hours=3)))
FOOD = "f1b8c919-208b-4802-8b09-3b4d5544d672"
SMALL = PackageLink(
    lavka_id="001", food_id=FOOD, product_id="my-curd", package_id="small",
    quantity=180, unit="g", confirmed=True,
)
ITEM = {
    "id": "001", "title": "Творог", "amount": "180 г",
    "currentPrice": "95,90", "currencyCode": "RUB", "available": True,
}


def offer(*, links=(SMALL,), observed_at=NOW, **changes):
    response = {"product": {**ITEM, **changes}}
    return catalog_offers(response, links, observed_at=observed_at, as_of=NOW)[0]


def test_two_packs_keep_their_own_price_and_identity():
    large = PackageLink(
        lavka_id="002", food_id=FOOD, product_id="my-curd", package_id="large",
        quantity=350, unit="g", confirmed=True,
    )
    response = {"cacheProducts": [
        ITEM, {**ITEM, "id": "002", "amount": "0,35 кг", "currentPrice": 175, "oldPrice": 200},
    ]}
    before = deepcopy(response)
    rows = catalog_offers(response, [large, SMALL], observed_at=NOW, as_of=NOW)
    assert response == before
    assert [(r["lavka_id"], r["package_id"], r["quantity"], r["unit"], r["confirmed_pack_price"])
            for r in rows] == [
        ("001", "small", "180", "g", "95.90"),
        ("002", "large", "350", "g", "175"),
    ]
    for row in rows:
        assert (row["food_id"], row["product_id"]) == (FOOD, "my-curd")
        assert (row["source"], row["currency"]) == ("lavka.search", "RUB")
        assert row["observed_at"] == "2026-12-26T12:00:00+00:00"
        assert row["available"] is True
        assert row["status"] == "ready" and row["issues"] == []
        assert row["candidates"] == []
    assert json.loads(json.dumps(rows)) == rows


def test_category_uses_explicit_currency_and_distinguishes_volume_from_mass():
    bottle = PackageLink(
        lavka_id="milk", food_id=FOOD, package_id="bottle",
        quantity=900, unit="ml", confirmed=True,
    )
    milk = {"id": "milk", "amount": "0,9 л", "currentPrice": "1 099,50", "available": True}
    response = {"currency": "RUB", "products": [milk, {**milk, "amount": "900 г"}]}
    volume, mass = catalog_offers(response, [bottle], observed_at=NOW, as_of=NOW)
    assert volume["source"] == "lavka.category" and volume["product_id"] is None
    assert (volume["quantity"], volume["unit"], volume["confirmed_pack_price"]) == ("900", "ml", "1099.50")
    assert mass["unit"] == "g" and mass["status"] == "review"
    assert mass["package_id"] is None and mass["confirmed_pack_price"] is None


def test_two_sizes_under_one_vendor_id_are_resolved_by_size():
    large = SMALL.model_copy(update={"package_id": "large", "quantity": Decimal(350)})
    response = {"cacheProducts": [ITEM, {**ITEM, "amount": "350 г", "currentPrice": 170}]}
    rows = catalog_offers(response, [SMALL, large], observed_at=NOW, as_of=NOW)
    assert [(r["package_id"], r["confirmed_pack_price"]) for r in rows] == [
        ("small", "95.90"), ("large", "170"),
    ]


@pytest.mark.parametrize(("age", "issue"), [
    (timedelta(0), None),
    (timedelta(hours=24, microseconds=-1), None),
    (timedelta(hours=24), "stale_price"),
    (timedelta(hours=24, microseconds=1), "stale_price"),
    (timedelta(microseconds=-1), "future_price"),
])
def test_elapsed_time_uses_absolute_instants_and_excludes_the_24_hour_boundary(age, issue):
    row = offer(observed_at=NOW.astimezone(UTC) - age)
    assert row["source"] == "lavka.product"
    assert row["issues"] == ([issue] if issue else [])
    assert row["confirmed_pack_price"] == (None if issue else "95.90")


@pytest.mark.parametrize("observed_at", [None, NOW.replace(tzinfo=None)])
def test_missing_or_naive_time_is_never_assumed_fresh(observed_at):
    row = offer(observed_at=observed_at)
    assert row["observed_at"] is None and row["issues"] == ["unknown_time"]
    assert row["confirmed_pack_price"] is None


@pytest.mark.parametrize(("changes", "issue"), [
    ({"available": False}, "unavailable"),
    ({"isUnavailableOnDepot": True}, "unavailable"),
    ({"available": None}, "unknown_availability"),
    ({"available": "true"}, "unknown_availability"),
    ({"currencyCode": None}, "unknown_currency"),
    ({"currencyCode": "₽"}, "unknown_currency"),
    ({"currency": "USD"}, "unknown_currency"),
    ({"currentPrice": None, "oldPrice": 75}, "unknown_price"),
    ({"currentPrice": True}, "unknown_price"),
    ({"currentPrice": -1}, "unknown_price"),
    ({"currentPrice": "NaN"}, "unknown_price"),
    ({"currentPrice": "1 2"}, "unknown_price"),
])
def test_incomplete_or_unavailable_offer_retains_link_but_cannot_be_totalled(changes, issue):
    row = offer(**changes)
    assert row["food_id"] == FOOD
    assert row["status"] == "excluded" and row["issues"] == [issue]
    assert row["confirmed_pack_price"] is None


def test_same_title_and_catalog_claims_do_not_prove_a_link():
    row = offer(id="other", food_id=FOOD, product_id="my-curd", package_id="small", confirmed=True)
    assert row["issues"] == ["unmatched"]
    assert row["food_id"] is row["product_id"] is row["package_id"] is None
    assert row["candidates"] == [] and row["confirmed_pack_price"] is None


def test_candidate_conflict_and_changed_pack_are_for_review():
    candidate = PackageLink(**SMALL.model_dump(exclude={"confirmed"}))
    conflict = SMALL.model_copy(update={"package_id": "other"})
    for row in (offer(links=[candidate]), offer(links=[SMALL, conflict]), offer(amount="200 г")):
        assert row["status"] == "review" and row["issues"] == ["needs_review"]
        assert row["candidates"][0]["package_id"] == "small"
        assert row["food_id"] is row["product_id"] is row["package_id"] is None
        assert row["price"] == "95.90" and row["confirmed_pack_price"] is None


@pytest.mark.parametrize("label", [None, "0 г", "180", "≈180 г", "180–200 г", "2 × 180 г", "1 шт."])
def test_never_infer_net_from_title_nutrition_or_link(label):
    row = offer(amount=label, title="Творог 180 г", portion_grams=180)
    assert row["quantity"] is row["unit"] is None
    assert "unknown_package" in row["issues"] and row["confirmed_pack_price"] is None


@pytest.mark.parametrize(("basis", "grams"), [("1 кг", "1000"), ("100 г", "100")])
def test_weight_rate_is_not_a_pack_even_when_a_link_exists(basis, grams):
    rate = {"price": "249,99", "amount": basis, "currency": "RUB"}
    row = offer(currentPrice=None, amount=None, pricePerUnit=rate)
    assert row["quantity"] is row["unit"] is row["confirmed_pack_price"] is None
    assert "weight_only" in row["issues"] and row["per_grams"] == grams
    assert row["price"] == "249.99" and row["formula"] == "price * weight_g / per_grams"
    assert row["price_basis"] == "weight"
    known_pack = offer(currentPrice=None, pricePerUnit=rate)
    assert known_pack["issues"] == ["weight_only"] and known_pack["confirmed_pack_price"] is None


def test_unknown_rate_basis_and_bad_rows_never_hide_other_offers():
    response = {"products": [
        None, {"id": "001", "pricePerUnit": {"price": 25, "amount": "100 мл"}}, ITEM,
    ]}
    bad, rate, valid = catalog_offers(response, [SMALL], observed_at=NOW, as_of=NOW)
    assert bad["lavka_id"] is bad["confirmed_pack_price"] is None
    assert rate["per_grams"] is rate["formula"] is rate["confirmed_pack_price"] is None
    assert "unknown_price_basis" in rate["issues"] and rate["available"] is None
    assert valid["confirmed_pack_price"] == "95.90"


def test_empty_catalog_and_invalid_inputs_are_distinct():
    assert catalog_offers({"products": []}, [], observed_at=NOW, as_of=NOW) == []
    with pytest.raises(ValueError, match="catalog"):
        catalog_offers({"items": [ITEM]}, [SMALL], observed_at=NOW, as_of=NOW)
    with pytest.raises(ValueError, match="time zone"):
        catalog_offers({"product": ITEM}, [SMALL], observed_at=NOW, as_of=NOW.replace(tzinfo=None))
