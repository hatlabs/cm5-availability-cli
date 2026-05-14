"""Tests for the Digikey distributor client."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from cm5_availability_cli.core.distributors.digikey import (
    SEARCH_URL,
    TOKEN_URL,
    DigikeyClient,
)
from cm5_availability_cli.core.distributors.digikey_token import DigikeyTokenCache
from cm5_availability_cli.utils.sanitize import clear_secrets, sanitize_error


@pytest.fixture(autouse=True)
def _reset_sanitizer():
    clear_secrets()
    yield
    clear_secrets()


@pytest.fixture
def tmp_token_cache(tmp_path: Path) -> DigikeyTokenCache:
    return DigikeyTokenCache(tmp_path / "token.json")


_HAPPY_SEARCH_RESPONSE = {
    "Products": [
        {
            "ManufacturerProductNumber": "SC1604",
            "UnitPrice": 254.97,
            "ProductUrl": "https://www.digikey.fi/en/products/detail/raspberry-pi/SC1604/25805577",
            "QuantityAvailable": 451,
            "ManufacturerLeadWeeks": "26",
        }
    ],
    "ExactMatches": [],
}


def test_constructor_rejects_empty_credentials():
    with pytest.raises(ValueError):
        DigikeyClient(client_id="", client_secret="x")
    with pytest.raises(ValueError):
        DigikeyClient(client_id="x", client_secret="")


def test_happy_path_fetches_token_then_searches(tmp_token_cache):
    with respx.mock() as rmock:
        token_route = rmock.post(TOKEN_URL).respond(200, json={"access_token": "ACC", "expires_in": 600})
        search_route = rmock.post(SEARCH_URL).respond(200, json=_HAPPY_SEARCH_RESPONSE)
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        result = client.query("SC1604", low_stock_threshold=5)
    assert token_route.called
    assert search_route.called
    assert result.status == "in_stock"
    assert result.stock_qty == 451
    assert result.price_native == Decimal("254.97")
    assert result.currency == "EUR"
    assert result.lead_time == "26 Weeks"
    assert result.replenishment_date is None
    assert result.product_url.endswith("/SC1604/25805577")
    assert result.error is None


def test_uses_cached_token_when_fresh(tmp_token_cache, tmp_path):
    # Pre-seed a fresh cached token.
    tmp_token_cache.store("PRESEEDED", expires_in_seconds=600)
    with respx.mock(assert_all_called=False) as rmock:
        token_route = rmock.post(TOKEN_URL).respond(200, json={"access_token": "NEW", "expires_in": 600})
        search_route = rmock.post(SEARCH_URL).respond(200, json=_HAPPY_SEARCH_RESPONSE)
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        client.query("SC1604")
        # Token endpoint must NOT have been called when cache hits.
        assert not token_route.called
        assert search_route.called
        # The Authorization header must use the pre-seeded token.
        sent = rmock.calls[0].request
        assert sent.headers["Authorization"] == "Bearer PRESEEDED"


def test_401_triggers_token_refresh_and_one_retry(tmp_token_cache):
    tmp_token_cache.store("STALE", expires_in_seconds=600)
    with respx.mock() as rmock:
        search_route = rmock.post(SEARCH_URL).mock(
            side_effect=[
                httpx.Response(401, json={"error": "unauthorized"}),
                httpx.Response(200, json=_HAPPY_SEARCH_RESPONSE),
            ]
        )
        token_route = rmock.post(TOKEN_URL).respond(200, json={"access_token": "FRESH", "expires_in": 600})
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        result = client.query("SC1604")
        assert search_route.call_count == 2
        assert token_route.call_count == 1  # exactly one refresh
        assert result.status == "in_stock"
        # The retry used the fresh token.
        last_request = rmock.calls[-1].request
        assert last_request.headers["Authorization"] == "Bearer FRESH"


def test_double_401_fails_with_auth_error(tmp_token_cache):
    tmp_token_cache.store("STALE", expires_in_seconds=600)
    with respx.mock(assert_all_called=False) as rmock:
        rmock.post(SEARCH_URL).mock(
            side_effect=[
                httpx.Response(401, json={}),
                httpx.Response(401, json={}),
            ]
        )
        rmock.post(TOKEN_URL).respond(200, json={"access_token": "FRESH", "expires_in": 600})
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        result = client.query("SC1604")
    assert result.status == "error"
    assert "auth failed" in (result.error or "")


def test_token_endpoint_4xx_yields_error_without_search_attempt(tmp_token_cache):
    with respx.mock(assert_all_called=False) as rmock:
        search_route = rmock.post(SEARCH_URL).respond(200, json=_HAPPY_SEARCH_RESPONSE)
        rmock.post(TOKEN_URL).respond(400, json={"error": "invalid_client"})
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        result = client.query("SC1604")
        assert not search_route.called
    assert result.status == "error"
    assert "token" in (result.error or "")


def test_search_5xx_yields_error_no_retry(tmp_token_cache):
    tmp_token_cache.store("TOK", expires_in_seconds=600)
    with respx.mock() as rmock:
        route = rmock.post(SEARCH_URL).respond(503, text="upstream down")
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        result = client.query("SC1604")
    assert route.call_count == 1
    assert result.status == "error"
    assert "503" in (result.error or "")


def test_not_found_when_no_products(tmp_token_cache):
    tmp_token_cache.store("TOK", expires_in_seconds=600)
    with respx.mock() as rmock:
        rmock.post(SEARCH_URL).respond(200, json={"Products": [], "ExactMatches": []})
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        result = client.query("DOES-NOT-EXIST")
    assert result.status == "not_found"
    assert result.error is None


def test_prefers_exact_matches_when_populated(tmp_token_cache):
    tmp_token_cache.store("TOK", expires_in_seconds=600)
    response = {
        "ExactMatches": [
            {
                "ManufacturerProductNumber": "SC1604",
                "UnitPrice": 254.97,
                "ProductUrl": "https://www.digikey.fi/exact",
                "QuantityAvailable": 451,
                "ManufacturerLeadWeeks": "26",
            }
        ],
        "Products": [
            {  # different product — must NOT be chosen
                "ManufacturerProductNumber": "DIFFERENT",
                "UnitPrice": 1.23,
                "ProductUrl": "https://www.digikey.fi/wrong",
                "QuantityAvailable": 0,
            }
        ],
    }
    with respx.mock() as rmock:
        rmock.post(SEARCH_URL).respond(200, json=response)
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        result = client.query("SC1604")
    assert result.stock_qty == 451
    assert result.product_url == "https://www.digikey.fi/exact"


def test_locale_currency_header_is_used(tmp_token_cache):
    tmp_token_cache.store("TOK", expires_in_seconds=600)
    with respx.mock() as rmock:
        rmock.post(SEARCH_URL).respond(200, json=_HAPPY_SEARCH_RESPONSE)
        client = DigikeyClient(
            client_id="CID",
            client_secret="CS",
            locale_currency="USD",
            token_cache=tmp_token_cache,
        )
        result = client.query("SC1604")
        request = rmock.calls[0].request
        assert request.headers["X-DIGIKEY-Locale-Currency"] == "USD"
        assert result.currency == "USD"


def test_client_id_and_secret_registered_with_sanitizer(tmp_token_cache):
    DigikeyClient(client_id="CID-SECRET", client_secret="CS-SECRET", token_cache=tmp_token_cache)
    leaked = "log: client_id=CID-SECRET client_secret=CS-SECRET"
    assert sanitize_error(leaked) == "log: client_id=<redacted> client_secret=<redacted>"


def test_token_response_missing_fields_yields_error(tmp_token_cache):
    with respx.mock() as rmock:
        rmock.post(TOKEN_URL).respond(200, json={"weird": "shape"})
        client = DigikeyClient(client_id="CID", client_secret="CS", token_cache=tmp_token_cache)
        result = client.query("SC1604")
    assert result.status == "error"
    assert "missing" in (result.error or "")
