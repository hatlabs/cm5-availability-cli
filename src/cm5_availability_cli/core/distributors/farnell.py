"""Farnell Element14 Product Search API v1.4 distributor client.

Endpoint:    GET https://api.element14.com/catalog/products
Auth:        ?apiKey=<FARNELL_API_KEY> query parameter
Storefront:  storeInfo.id=farnell.fi.en  (EUR pricing, FI locale)

Response shape (Element14 v1.4, responseGroup=Large + Prices + Inventory):

  {
    "keywordSearchReturn": {
      "numberOfResults": <int>,
      "products": [
        {
          "sku": "<Farnell SKU>",
          "translatedManufacturerPartNumber": "<MPN>",
          "vendorName": "<manufacturer>",
          "inv": <stock qty int>,
          "leastLeadTime": "<lead time string, days>",
          "productURL": "<url>",
          "prices": [{"from": 1, "to": 9999, "cost": <decimal>}, ...],
          "priceCurrency": "EUR" or response-level currency
          ...
        }
      ]
    }
  }

Notes:
- Farnell's `translatedManufacturerPartNumber` for the Raspberry Pi CM5 is the
  CM5 product code (e.g. `CM5116000`), not the SC code. The Element14 keyword
  search (`term=any:VALUE`) accepts either form.
- `leastLeadTime` is the manufacturer lead time in days (returned as a string).
- Farnell does not expose a structured replenishment date; `replenishment_date`
  is always None.
- The currency is determined by the storefront. `farnell.fi.en` returns EUR.
"""

from __future__ import annotations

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

FARNELL_API_URL = "https://api.element14.com/catalog/products"
DEFAULT_STORE = "farnell.fi.en"
DEFAULT_TIMEOUT = httpx.Timeout(connect=2.0, read=5.0, write=5.0, pool=5.0)


class FarnellClient(DistributorClient):
    name = "farnell"

    def __init__(
        self,
        *,
        api_key: str,
        api_app_name: str | None = None,
        store_id: str = DEFAULT_STORE,
        currency: str = "EUR",
        http_client: httpx.Client | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("FarnellClient requires a non-empty api_key")
        self._api_key = api_key
        self._api_app_name = api_app_name
        self._store_id = store_id
        self._currency = currency
        register_secret(api_key)
        register_secret(api_app_name)
        self._client = http_client
        self._owns_client = http_client is None

    def _ensure_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=DEFAULT_TIMEOUT)
        return self._client

    def query(self, mpn: str, *, low_stock_threshold: int = 5) -> DistributorResult:
        params = {
            "term": f"any:{mpn}",
            "storeInfo.id": self._store_id,
            "resultsSettings.numberOfResults": 5,
            "resultsSettings.responseGroup": "Large,Prices,Inventory",
            "versionNumber": "1.4",
            "callInfo.responseDataFormat": "json",
            "apiKey": self._api_key,
        }
        if self._api_app_name:
            params["callInfo.appName"] = self._api_app_name
        try:
            resp = self._ensure_client().get(FARNELL_API_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPStatusError as exc:
            # The 403 'Developer Inactive' lives here; surface its message but
            # never the raw body (which can echo auth params on some 4xx classes).
            return self._http_error_to_result(exc)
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

        # Element14 sometimes returns a top-level "error" object even with 200.
        if isinstance(data, dict) and data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            return make_error_result(
                self.name, sanitize_error(f"API error: {msg}") or "API error"
            )

        return self._parse_response(data, mpn=mpn, low_stock_threshold=low_stock_threshold)

    def _http_error_to_result(self, exc: httpx.HTTPStatusError) -> DistributorResult:
        status_code = exc.response.status_code
        # Try to pull the Element14 structured error message; fall back to the status.
        message: str | None = None
        try:
            body = exc.response.json()
            err = (body or {}).get("error") if isinstance(body, dict) else None
            if isinstance(err, dict):
                message = err.get("message")
        except (ValueError, KeyError, TypeError):
            pass
        label = f"HTTP {status_code}"
        if message:
            label += f": {message}"
        return make_error_result(self.name, sanitize_error(label) or f"HTTP {status_code}")

    def _parse_response(
        self, data: dict, *, mpn: str, low_stock_threshold: int
    ) -> DistributorResult:
        result_root = (
            data.get("keywordSearchReturn")
            or data.get("manufacturerPartNumberSearchReturn")
            or {}
        )
        products = result_root.get("products") or []
        if not products:
            return make_not_found_result(self.name)

        product = self._pick_best_product(products, mpn)
        if product is None:
            return make_not_found_result(self.name)

        stock_qty = _parse_int(product.get("inv"))
        price_native = _extract_unit_price(product.get("prices"))
        lead_time = _format_lead_time(product.get("leastLeadTime"))
        product_url = product.get("productURL") or None
        # Element14 doesn't always include currency in the response body; we trust
        # the storefront mapping (farnell.fi.en -> EUR) configured at construction.
        currency = self._currency

        return DistributorResult(
            distributor=self.name,
            status=derive_status(stock_qty, low_stock_threshold),
            stock_qty=stock_qty,
            price_native=price_native,
            currency=currency,
            price_eur=None,
            lead_time=lead_time,
            replenishment_date=None,
            product_url=product_url,
            fetched_at=utc_now(),
            error=None,
        )

    def _pick_best_product(self, products: list[dict], mpn: str) -> dict | None:
        """Prefer Raspberry Pi-branded products that match the searched MPN.

        Element14 search results can include unrelated parts whose names happen to
        contain the SC/CM5 string. We filter to:
          (1) vendorName contains 'RASPBERRY' (case-insensitive), AND
          (2) translatedManufacturerPartNumber matches the searched MPN, or the
              SKU contains the MPN. If no candidate matches, fall back to the
              first Raspberry Pi product; if none, return None.
        """
        mpn_upper = mpn.upper()
        rpi_candidates = [
            p for p in products if "RASPBERRY" in (p.get("vendorName") or "").upper()
        ]
        if not rpi_candidates:
            return None
        for p in rpi_candidates:
            tr_mpn = (p.get("translatedManufacturerPartNumber") or "").upper()
            sku = (p.get("sku") or "").upper()
            if tr_mpn == mpn_upper or mpn_upper in tr_mpn or mpn_upper in sku:
                return p
        return rpi_candidates[0]

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None


def _parse_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _extract_unit_price(prices: Any) -> Decimal | None:
    """From Element14's `prices` tier array, return the lowest-tier (qty 1) price."""
    if not isinstance(prices, list) or not prices:
        return None
    # Tiers usually look like {"from": 1, "to": 9, "cost": <decimal>}.
    # Sort by `from` ascending and take the first.
    try:
        sorted_tiers = sorted(prices, key=lambda t: int(t.get("from", 1)))
    except (ValueError, TypeError):
        sorted_tiers = list(prices)
    raw = sorted_tiers[0].get("cost") if isinstance(sorted_tiers[0], dict) else None
    if raw is None:
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _format_lead_time(value: Any) -> str | None:
    """Format Element14's numeric `leastLeadTime` (days) as a human-readable string.

    Match the convention used by Mouser ('168 Days') and Digikey ('26 Weeks').
    Returns None when no useful value is present.
    """
    if value is None or value == "" or value == 0:
        return None
    days = _parse_int(value)
    if days is None:
        # If it's already a string we don't recognise, pass it through.
        return str(value)
    return f"{days} Days"
