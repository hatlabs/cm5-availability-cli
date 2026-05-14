"""Mouser Search API v2 distributor client.

Endpoint: POST https://api.mouser.com/api/v2/search/partnumber
Auth:     ?apiKey=<MOUSER_API_KEY>
Body:     {"SearchByPartRequest": {"mouserPartNumber": "<MPN>", "partSearchOptions": "Exact"}}

Note: the request field is literally named `mouserPartNumber` but accepts manufacturer
part numbers — Mouser's API is a free-text search keyed by the user's input.

`MOUSER_API_APP_NAME` is captured in env for parity with the documented API contract
but is not required by this endpoint; kept registered with the sanitizer regardless.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from cm5_availability_cli.core.distributors.base import (
    DistributorClient,
    derive_status,
    make_error_result,
    make_not_found_result,
    utc_now,
)
from cm5_availability_cli.core.types import DistributorResult
from cm5_availability_cli.utils.sanitize import register_secret, sanitize_error

MOUSER_API_URL = "https://api.mouser.com/api/v2/search/partnumber"
DEFAULT_TIMEOUT = httpx.Timeout(connect=2.0, read=5.0, write=5.0, pool=5.0)

# Matches "258,00 €" or "258.00 EUR" or similar; captures the numeric portion.
_PRICE_NUMERIC_RE = re.compile(r"([0-9]+(?:[.,][0-9]+)?)")


def _parse_price(price_text: str | None) -> Decimal | None:
    """Parse a Mouser-formatted price string into a Decimal.

    Handles Finnish-locale formatting like "258,00 €" and English "258.00".
    Returns None if the string contains no parseable number.
    """
    if not price_text:
        return None
    match = _PRICE_NUMERIC_RE.search(price_text)
    if not match:
        return None
    cleaned = match.group(1).replace(",", ".")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        # Mouser sometimes returns strings; coerce.
        return int(str(value).replace(" ", "").replace(",", ""))
    except (ValueError, TypeError):
        return None


class MouserClient(DistributorClient):
    name = "mouser"

    def __init__(
        self,
        *,
        api_key: str,
        api_app_name: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("MouserClient requires a non-empty api_key")
        self._api_key = api_key
        self._api_app_name = api_app_name
        # Register both env-loaded secrets with the sanitizer so they cannot
        # appear in any future error string. api_app_name is unused by this
        # endpoint but may appear in URLs or headers in other Mouser flows.
        register_secret(api_key)
        register_secret(api_app_name)
        self._client = http_client
        self._owns_client = http_client is None

    def _ensure_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=DEFAULT_TIMEOUT)
        return self._client

    def query(self, mpn: str, *, low_stock_threshold: int = 5) -> DistributorResult:
        body = {
            "SearchByPartRequest": {
                "mouserPartNumber": mpn,
                "partSearchOptions": "Exact",
            }
        }
        try:
            resp = self._ensure_client().post(
                MOUSER_API_URL,
                params={"apiKey": self._api_key},
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPStatusError as exc:
            return make_error_result(
                self.name,
                sanitize_error(f"HTTP {exc.response.status_code}") or "HTTP error",
            )
        except httpx.TimeoutException:
            return make_error_result(self.name, "timeout")
        except httpx.HTTPError as exc:
            return make_error_result(
                self.name,
                sanitize_error(type(exc).__name__) or "network error",
            )
        except ValueError as exc:
            return make_error_result(
                self.name,
                sanitize_error(f"invalid JSON: {type(exc).__name__}") or "decode error",
            )

        return self._parse_response(data, low_stock_threshold=low_stock_threshold)

    def _parse_response(
        self, data: dict, *, low_stock_threshold: int
    ) -> DistributorResult:
        errors = data.get("Errors") or []
        if errors:
            # Mouser surfaces business errors here; common when API key is invalid or
            # the part is unsearchable. Don't leak full payload, just the codes.
            codes = [e.get("Code", "?") for e in errors if isinstance(e, dict)]
            return make_error_result(
                self.name,
                sanitize_error(f"Mouser API errors: {','.join(codes)}") or "API error",
            )

        sr = data.get("SearchResults") or {}
        parts = sr.get("Parts") or []
        if not parts:
            return make_not_found_result(self.name)

        # Take the first part. Mouser orders by relevance; with partSearchOptions=Exact
        # the first hit is the canonical match.
        part = parts[0]
        stock_qty = _parse_int(part.get("AvailabilityInStock"))
        price_breaks = part.get("PriceBreaks") or []
        # Use the lowest-quantity price tier (typically qty 1).
        first_break = min(price_breaks, key=lambda b: b.get("Quantity", 1)) if price_breaks else {}
        price_native = _parse_price(first_break.get("Price"))
        currency = first_break.get("Currency")

        return DistributorResult(
            distributor=self.name,
            status=derive_status(stock_qty, low_stock_threshold),
            stock_qty=stock_qty,
            price_native=price_native,
            currency=currency,
            price_eur=None,  # filled later by aggregator via FXConverter
            lead_time=part.get("LeadTime") or None,
            replenishment_date=None,  # Mouser does not expose structured dates
            product_url=part.get("ProductDetailUrl") or None,
            fetched_at=utc_now(),
            error=None,
        )

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None
