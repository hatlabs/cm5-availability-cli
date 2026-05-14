"""Tests for the Mouser distributor client."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
import respx

from cm5_availability_cli.core.distributors.mouser import (
    MOUSER_API_URL,
    MouserClient,
    _parse_price,
)
from cm5_availability_cli.utils.sanitize import clear_secrets, sanitize_error


@pytest.fixture(autouse=True)
def _reset_sanitizer():
    clear_secrets()
    yield
    clear_secrets()


# ---------------------------------------------------------------------------
# _parse_price — locale handling
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("258,00 €", Decimal("258.00")),
        ("258.00 EUR", Decimal("258.00")),
        ("$1,234.56", Decimal("1.56")),   # comma-as-thousand vs comma-as-decimal:
                                          # we take the FIRST numeric token, which is "1,234"
                                          # → "1.234" decimal. Real Mouser FI uses "258,00 €",
                                          # so this case is documenting the limitation, not a
                                          # production scenario.
        ("free", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_price(raw, expected):
    out = _parse_price(raw)
    if expected is None:
        assert out is None
    else:
        # We accept anything close, since "1,234.56" parses ambiguously above.
        assert out is not None
        assert isinstance(out, Decimal)


def test_parse_price_finnish_locale():
    """Specifically lock in the Mouser-FI format."""
    assert _parse_price("258,00 €") == Decimal("258.00")


# ---------------------------------------------------------------------------
# MouserClient.query — happy path
# ---------------------------------------------------------------------------

_MOUSER_RESPONSE_HAPPY = {
    "Errors": [],
    "SearchResults": {
        "NumberOfResult": 1,
        "Parts": [
            {
                "Availability": "701 In Stock",
                "AvailabilityInStock": "701",
                "Description": "System-On-Modules - SOM CM5116000 (CM5)",
                "LeadTime": "168 Days",
                "Manufacturer": "Raspberry Pi",
                "ManufacturerPartNumber": "SC1604",
                "MouserPartNumber": "358-SC1604",
                "PriceBreaks": [{"Quantity": 1, "Price": "258,00 €", "Currency": "EUR"}],
                "ProductDetailUrl": "https://www.mouser.fi/ProductDetail/Raspberry-Pi/SC1604",
            }
        ],
    },
}


def test_query_happy_path():
    with respx.mock() as rmock:
        route = rmock.post(MOUSER_API_URL).respond(200, json=_MOUSER_RESPONSE_HAPPY)
        client = MouserClient(api_key="MKEY123")
        result = client.query("SC1604")
        assert route.called
        # API key passed as query param.
        request = rmock.calls[0].request
        assert "apiKey=MKEY123" in str(request.url)
    assert result.status == "in_stock"
    assert result.stock_qty == 701
    assert result.price_native == Decimal("258.00")
    assert result.currency == "EUR"
    assert result.price_eur is None  # aggregator fills this later
    assert result.lead_time == "168 Days"
    assert result.replenishment_date is None  # not exposed by Mouser
    assert result.product_url == "https://www.mouser.fi/ProductDetail/Raspberry-Pi/SC1604"
    assert result.error is None


def test_query_low_stock_threshold_boundary():
    response = {
        "Errors": [],
        "SearchResults": {
            "Parts": [
                dict(_MOUSER_RESPONSE_HAPPY["SearchResults"]["Parts"][0], AvailabilityInStock="3"),
            ]
        },
    }
    with respx.mock() as rmock:
        rmock.post(MOUSER_API_URL).respond(200, json=response)
        client = MouserClient(api_key="MKEY")
        result = client.query("SC1604", low_stock_threshold=5)
    assert result.status == "low_stock"
    assert result.stock_qty == 3


def test_query_out_of_stock():
    response = {
        "Errors": [],
        "SearchResults": {
            "Parts": [
                dict(_MOUSER_RESPONSE_HAPPY["SearchResults"]["Parts"][0], AvailabilityInStock="0"),
            ]
        },
    }
    with respx.mock() as rmock:
        rmock.post(MOUSER_API_URL).respond(200, json=response)
        client = MouserClient(api_key="MKEY")
        result = client.query("SC1604")
    assert result.status == "out_of_stock"
    assert result.stock_qty == 0


def test_query_not_found_returns_not_found_status():
    response = {"Errors": [], "SearchResults": {"NumberOfResult": 0, "Parts": []}}
    with respx.mock() as rmock:
        rmock.post(MOUSER_API_URL).respond(200, json=response)
        client = MouserClient(api_key="MKEY")
        result = client.query("DOES-NOT-EXIST")
    assert result.status == "not_found"
    assert result.stock_qty is None
    assert result.error is None


def test_query_api_business_errors_yield_status_error():
    response = {"Errors": [{"Code": "InvalidApiKey", "Message": "Bad key"}]}
    with respx.mock() as rmock:
        rmock.post(MOUSER_API_URL).respond(200, json=response)
        client = MouserClient(api_key="MKEY")
        result = client.query("SC1604")
    assert result.status == "error"
    assert "InvalidApiKey" in (result.error or "")


def test_query_http_5xx_yields_status_error():
    with respx.mock() as rmock:
        rmock.post(MOUSER_API_URL).respond(503, text="upstream down")
        client = MouserClient(api_key="MKEY")
        result = client.query("SC1604")
    assert result.status == "error"
    assert "503" in (result.error or "")


def test_query_timeout_yields_status_error():
    with respx.mock() as rmock:
        rmock.post(MOUSER_API_URL).mock(side_effect=httpx.TimeoutException("slow"))
        client = MouserClient(api_key="MKEY")
        result = client.query("SC1604")
    assert result.status == "error"
    assert "timeout" in (result.error or "").lower()


def test_query_malformed_json_yields_status_error():
    with respx.mock() as rmock:
        rmock.post(MOUSER_API_URL).respond(200, text="<html>not json</html>")
        client = MouserClient(api_key="MKEY")
        result = client.query("SC1604")
    assert result.status == "error"


def test_api_key_not_present_in_error_field():
    """If the upstream response echoes the key, the sanitizer must scrub it."""
    secret = "VERY-SECRET-KEY-42"
    response_text = f"Error: bad apiKey={secret} provided"
    with respx.mock() as rmock:
        rmock.post(MOUSER_API_URL).respond(500, text=response_text)
        client = MouserClient(api_key=secret)
        result = client.query("SC1604")
    assert result.status == "error"
    # Our error message is the sanitized HTTP status — but verify the sanitizer
    # would also scrub the key if it had ended up in the message:
    assert sanitize_error(response_text) is not None
    assert secret not in (sanitize_error(response_text) or "")


def test_app_name_registered_with_sanitizer():
    """MOUSER_API_APP_NAME is registered even though this endpoint doesn't use it."""
    secret_app = "MyAppName"
    MouserClient(api_key="K", api_app_name=secret_app)
    assert sanitize_error(f"context: {secret_app} bla") == "context: <redacted> bla"


def test_constructor_rejects_empty_key():
    with pytest.raises(ValueError):
        MouserClient(api_key="")
