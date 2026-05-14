"""EUR conversion via the Frankfurter public API.

No authentication, no rate limiting in practice. Lazy fetch on first call; cache
for the lifetime of the FXConverter instance. On any failure, switch to a
"return None for everything" mode and log a single sanitized warning.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Mapping

import httpx

log = logging.getLogger(__name__)

FRANKFURTER_URL = "https://api.frankfurter.dev/v1/latest"
FRANKFURTER_BASE = "EUR"
FRANKFURTER_SUPPORTED = ("USD", "GBP")
DEFAULT_TIMEOUT = 5.0


class FXConverter:
    """Convert (amount, currency) -> EUR Decimal.

    Returns None if conversion is impossible (unknown currency, fetch failure,
    or the amount is None). EUR passes through.
    """

    def __init__(self, *, http_client: httpx.Client | None = None) -> None:
        self._client = http_client
        self._owns_client = http_client is None
        self._rates: Mapping[str, Decimal] | None = None
        self._fetch_failed: bool = False

    def _ensure_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=DEFAULT_TIMEOUT)
        return self._client

    def _fetch_rates(self) -> Mapping[str, Decimal] | None:
        try:
            client = self._ensure_client()
            params = {
                "from": FRANKFURTER_BASE,
                "to": ",".join(FRANKFURTER_SUPPORTED),
            }
            resp = client.get(FRANKFURTER_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
            raw_rates = data.get("rates", {})
            return {k: Decimal(str(v)) for k, v in raw_rates.items()}
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            # Sanitized warning: include the exception class but not the URL or response.
            log.warning("FX fetch failed (%s); price_eur will be null for non-EUR rows", type(exc).__name__)
            return None

    def to_eur(self, amount: Decimal | None, currency: str | None) -> Decimal | None:
        if amount is None or currency is None:
            return None
        currency = currency.upper()
        if currency == FRANKFURTER_BASE:
            return amount  # passthrough
        if self._fetch_failed:
            return None
        if self._rates is None:
            self._rates = self._fetch_rates()
            if self._rates is None:
                self._fetch_failed = True
                return None
        rate = self._rates.get(currency)
        if rate is None or rate == 0:
            return None
        # rate is "1 EUR = X units of <currency>", so EUR = amount / rate.
        return (amount / rate).quantize(Decimal("0.0001"))

    def fetch_status(self) -> str:
        """Report whether the converter has working rates.

        Returns one of: "ok" (rates fetched), "error" (fetch failed),
        "unused" (no non-EUR conversion attempted yet).
        """
        if self._fetch_failed:
            return "error"
        if self._rates is None:
            return "unused"
        return "ok"

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> "FXConverter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
