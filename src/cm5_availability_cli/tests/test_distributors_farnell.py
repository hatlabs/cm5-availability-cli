"""Tests for the Farnell Element14 distributor client."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
import respx

from cm5_availability_cli.core.distributors.farnell import (
    FARNELL_API_URL,
    FarnellClient,
    _extract_unit_price,
    _format_lead_time,
)
from cm5_availability_cli.utils.sanitize import clear_secrets, sanitize_error


@pytest.fixture(autouse=True)
def _reset_sanitizer():
    clear_secrets()
    yield
    clear_secrets()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _product(
    *,
    sku: str = "4575893",
    mpn: str = "CM5116000",
    vendor: str = "RASPBERRY-PI",
    inv: int = 75,
    price: float | None = 320.73,
    lead_days: int | None = 168,
    url: str = "https://fi.farnell.com/raspberry-pi/cm5116000/-/dp/4575893",
) -> dict:
    p: dict = {
        "sku": sku,
        "translatedManufacturerPartNumber": mpn,
        "vendorName": vendor,
        "inv": inv,
        "leastLeadTime": lead_days,
        "productURL": url,
    }
    if price is not None:
        p["prices"] = [{"from": 1, "to": 9999, "cost": price}]
    return p


def _envelope(products: list[dict]) -> dict:
    return {"keywordSearchReturn": {"numberOfResults": len(products), "products": products}}


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tiers,expected",
    [
        ([{"from": 1, "to": 9, "cost": 320.73}], Decimal("320.73")),
        ([{"from": 10, "to": 99, "cost": 300}, {"from": 1, "to": 9, "cost": 320.73}], Decimal("320.73")),
        ([], None),
        (None, None),
        ([{"from": 1, "to": 9, "cost": None}], None),
        ([{"from": 1, "to": 9}], None),
    ],
)
def test_extract_unit_price(tiers, expected):
    assert _extract_unit_price(tiers) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        (168, "168 Days"),
        ("168", "168 Days"),
        (0, None),
        (None, None),
        ("", None),
        ("Unknown", "Unknown"),
    ],
)
def test_format_lead_time(raw, expected):
    assert _format_lead_time(raw) == expected


# ---------------------------------------------------------------------------
# FarnellClient.query — happy path
# ---------------------------------------------------------------------------


def test_constructor_rejects_empty_key():
    with pytest.raises(ValueError):
        FarnellClient(api_key="")


def test_happy_path_returns_in_stock():
    with respx.mock() as rmock:
        route = rmock.get(FARNELL_API_URL).respond(
            200, json=_envelope([_product()])
        )
        client = FarnellClient(api_key="FKEY")
        result = client.query("CM5116000")
        assert route.called
        sent = rmock.calls[0].request
        # The apiKey is passed as a query param, not a header.
        assert "apiKey=FKEY" in str(sent.url)
        # And the keyword-search prefix is used.
        assert "any%3ACM5116000" in str(sent.url) or "any:CM5116000" in str(sent.url)
    assert result.status == "in_stock"
    assert result.stock_qty == 75
    assert result.price_native == Decimal("320.73")
    assert result.currency == "EUR"
    assert result.lead_time == "168 Days"
    assert result.product_url == "https://fi.farnell.com/raspberry-pi/cm5116000/-/dp/4575893"
    assert result.error is None


def test_filters_to_raspberry_pi_branded_results():
    """If Element14 returns a non-RaspberryPi product first, we must skip it."""
    bogus = _product(
        vendor="TE Connectivity", mpn="CM5116-000", sku="9999", inv=0, price=12.34
    )
    rpi = _product(vendor="RASPBERRY-PI", inv=75, price=320.73)
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([bogus, rpi]))
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "in_stock"
    assert result.stock_qty == 75
    assert result.price_native == Decimal("320.73")


def test_no_rpi_results_yields_not_found():
    bogus = _product(vendor="TE Connectivity", mpn="CM5116-000")
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([bogus]))
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "not_found"


def test_empty_products_yields_not_found():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([]))
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "not_found"
    assert result.error is None


def test_out_of_stock_status():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([_product(inv=0)]))
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "out_of_stock"
    assert result.stock_qty == 0


def test_low_stock_threshold_boundary():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([_product(inv=3)]))
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000", low_stock_threshold=5)
    assert result.status == "low_stock"


def test_developer_inactive_403_surfaces_message():
    """The current Farnell key returns 403 'Developer Inactive' until activation lands.
    The error must be surfaced cleanly as status=error with the message."""
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(
            403, json={"error": {"code": 403, "message": "Developer Inactive"}}
        )
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "error"
    assert "Developer Inactive" in (result.error or "")
    assert "HTTP 403" in (result.error or "")


def test_rate_limit_403():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(
            403, json={"error": {"code": 403, "message": "Account Over Queries Per Second Limit"}}
        )
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "error"
    assert "Per Second" in (result.error or "")


def test_400_bad_request():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(
            400, json={"error": {"code": 400, "message": "Bad Request"}}
        )
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "error"
    assert "Bad Request" in (result.error or "")


def test_top_level_error_in_200_body():
    """Element14 sometimes returns an error envelope with HTTP 200; treat as error."""
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(
            200, json={"error": {"code": 999, "message": "weird"}}
        )
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "error"
    assert "weird" in (result.error or "")


def test_timeout_yields_status_error():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).mock(side_effect=httpx.TimeoutException("slow"))
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "error"
    assert "timeout" in (result.error or "").lower()


def test_malformed_json():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, text="<html>not json</html>")
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.status == "error"


def test_api_key_registered_with_sanitizer():
    FarnellClient(api_key="FARNELL-SECRET")
    leaked = "url: ?apiKey=FARNELL-SECRET"
    assert sanitize_error(leaked) == "url: ?apiKey=<redacted>"


def test_app_name_registered_with_sanitizer():
    FarnellClient(api_key="K", api_app_name="my-app-name")
    leaked = "ref: appName=my-app-name"
    assert sanitize_error(leaked) == "ref: appName=<redacted>"


def test_replenishment_date_always_none():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([_product()]))
        client = FarnellClient(api_key="K")
        result = client.query("CM5116000")
    assert result.replenishment_date is None


def test_currency_is_eur_for_fi_store():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([_product()]))
        client = FarnellClient(api_key="K")  # default store farnell.fi.en
        result = client.query("CM5116000")
    assert result.currency == "EUR"


def test_currency_override_passed_through():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([_product()]))
        client = FarnellClient(api_key="K", store_id="farnell.uk", currency="GBP")
        result = client.query("CM5116000")
    assert result.currency == "GBP"


def test_store_id_is_sent_as_query_param():
    with respx.mock() as rmock:
        rmock.get(FARNELL_API_URL).respond(200, json=_envelope([]))
        client = FarnellClient(api_key="K", store_id="farnell.uk")
        client.query("CM5116000")
        sent_url = str(rmock.calls[0].request.url)
        assert "farnell.uk" in sent_url
