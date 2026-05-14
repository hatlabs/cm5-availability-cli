"""Tests for FXConverter."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
import respx

from cm5_availability_cli.core.fx import FRANKFURTER_URL, FXConverter


@pytest.fixture
def mock_frankfurter():
    with respx.mock(assert_all_called=False) as rmock:
        rmock.get(FRANKFURTER_URL).respond(
            200,
            json={
                "amount": 1.0,
                "base": "EUR",
                "date": "2026-05-14",
                "rates": {"USD": 1.10, "GBP": 0.85},
            },
        )
        yield rmock


def test_eur_passthrough_does_not_fetch():
    """EUR -> EUR must not trigger a network call."""
    with respx.mock() as rmock:
        # No routes registered; any HTTP call would fail with respx.
        fx = FXConverter()
        assert fx.to_eur(Decimal("100"), "EUR") == Decimal("100")
        assert fx.fetch_status() == "unused"
        assert rmock.calls.call_count == 0


def test_usd_to_eur(mock_frankfurter):
    fx = FXConverter()
    result = fx.to_eur(Decimal("110"), "USD")
    # 110 USD / 1.10 = 100.0000 EUR
    assert result == Decimal("100.0000")
    assert fx.fetch_status() == "ok"


def test_gbp_to_eur(mock_frankfurter):
    fx = FXConverter()
    result = fx.to_eur(Decimal("85"), "GBP")
    # 85 GBP / 0.85 = 100.0000 EUR
    assert result == Decimal("100.0000")


def test_case_insensitive_currency(mock_frankfurter):
    fx = FXConverter()
    assert fx.to_eur(Decimal("110"), "usd") == Decimal("100.0000")
    assert fx.to_eur(Decimal("100"), "eur") == Decimal("100")


def test_cache_hit_does_not_refetch(mock_frankfurter):
    fx = FXConverter()
    fx.to_eur(Decimal("110"), "USD")
    fx.to_eur(Decimal("220"), "USD")
    fx.to_eur(Decimal("85"), "GBP")
    # Only one network call regardless of how many conversions happened.
    assert mock_frankfurter.calls.call_count == 1


def test_unknown_currency_returns_none(mock_frankfurter):
    fx = FXConverter()
    result = fx.to_eur(Decimal("100"), "JPY")
    assert result is None


def test_amount_none_returns_none():
    fx = FXConverter()
    assert fx.to_eur(None, "USD") is None


def test_currency_none_returns_none():
    fx = FXConverter()
    assert fx.to_eur(Decimal("100"), None) is None


def test_fetch_failure_returns_none_and_stays_failed():
    """Network failure: all conversions return None; status reports error."""
    with respx.mock() as rmock:
        rmock.get(FRANKFURTER_URL).mock(side_effect=httpx.ConnectError("network down"))
        fx = FXConverter()
        assert fx.to_eur(Decimal("110"), "USD") is None
        assert fx.fetch_status() == "error"
        # Second call must NOT re-attempt fetch.
        assert fx.to_eur(Decimal("85"), "GBP") is None
        assert rmock.calls.call_count == 1
        # EUR passthrough still works even when fetch failed.
        assert fx.to_eur(Decimal("100"), "EUR") == Decimal("100")


def test_5xx_treated_as_failure():
    with respx.mock() as rmock:
        rmock.get(FRANKFURTER_URL).respond(503, text="service unavailable")
        fx = FXConverter()
        assert fx.to_eur(Decimal("100"), "USD") is None
        assert fx.fetch_status() == "error"


def test_malformed_json_treated_as_failure():
    with respx.mock() as rmock:
        rmock.get(FRANKFURTER_URL).respond(200, text="not json")
        fx = FXConverter()
        assert fx.to_eur(Decimal("100"), "USD") is None
        assert fx.fetch_status() == "error"


def test_context_manager_closes_client():
    with FXConverter() as fx:
        # EUR passthrough doesn't require a fetch
        fx.to_eur(Decimal("1"), "EUR")
    # No assertion needed — verify no exception on exit.


def test_warning_does_not_leak_url(caplog):
    """The fetch-failure warning must not expose the Frankfurter URL or response body."""
    with respx.mock() as rmock:
        rmock.get(FRANKFURTER_URL).respond(500, text="some error from upstream")
        fx = FXConverter()
        with caplog.at_level("WARNING"):
            fx.to_eur(Decimal("100"), "USD")
        log_text = " ".join(r.message for r in caplog.records)
        assert "frankfurter" not in log_text.lower()
        assert "some error from upstream" not in log_text
        assert "HTTPStatusError" in log_text or "HTTPError" in log_text
