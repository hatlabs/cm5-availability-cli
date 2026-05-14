"""Digikey Product Information API v4 distributor client.

Auth:        OAuth2 client_credentials (token TTL ~10 min, atomically cached on disk).
Token URL:   https://api.digikey.com/v1/oauth2/token
Search URL:  https://api.digikey.com/products/v4/search/keyword
Locale:      X-DIGIKEY-Locale-{Site,Language,Currency} headers → EUR pricing.

The keyword search consistently returns the canonical match for a Raspberry Pi SC code
as Products[0]; ExactMatches[0] is a more defensive alternative if it's populated.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

import httpx

from cm5_availability_cli.core.distributors.base import (
    DistributorClient,
    derive_status,
    make_error_result,
    make_not_found_result,
    utc_now,
)
from cm5_availability_cli.core.distributors.digikey_token import (
    CachedToken,
    DigikeyTokenCache,
)
from cm5_availability_cli.core.types import DistributorResult
from cm5_availability_cli.utils.sanitize import register_secret, sanitize_error

log = logging.getLogger(__name__)

TOKEN_URL = "https://api.digikey.com/v1/oauth2/token"
SEARCH_URL = "https://api.digikey.com/products/v4/search/keyword"
DEFAULT_TIMEOUT = httpx.Timeout(connect=2.0, read=5.0, write=5.0, pool=5.0)


class DigikeyClient(DistributorClient):
    name = "digikey"

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        token_cache: DigikeyTokenCache | None = None,
        locale_site: str = "FI",
        locale_language: str = "en",
        locale_currency: str = "EUR",
        http_client: httpx.Client | None = None,
    ) -> None:
        if not client_id or not client_secret:
            raise ValueError("DigikeyClient requires non-empty client_id and client_secret")
        self._client_id = client_id
        self._client_secret = client_secret
        register_secret(client_id)
        register_secret(client_secret)
        self._token_cache = token_cache or DigikeyTokenCache()
        self._locale_site = locale_site
        self._locale_language = locale_language
        self._locale_currency = locale_currency
        self._http = http_client
        self._owns_http = http_client is None

    def _ensure_http(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(timeout=DEFAULT_TIMEOUT)
        return self._http

    def _get_token(self, *, force_refresh: bool = False) -> CachedToken | str:
        """Return a valid CachedToken or a sanitized error message string."""
        if not force_refresh:
            cached = self._token_cache.load()
            if cached is not None:
                return cached
        try:
            resp = self._ensure_http().post(
                TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            )
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPStatusError as exc:
            return sanitize_error(f"token endpoint HTTP {exc.response.status_code}") or "token error"
        except httpx.TimeoutException:
            return "token endpoint timeout"
        except httpx.HTTPError as exc:
            return sanitize_error(f"token endpoint {type(exc).__name__}") or "token transport error"
        except ValueError:
            return "token endpoint returned non-JSON"
        try:
            access_token = body["access_token"]
            expires_in = int(body.get("expires_in", 600))
        except (KeyError, TypeError, ValueError):
            return "token response missing required fields"
        return self._token_cache.store(access_token, expires_in)

    def query(self, mpn: str, *, low_stock_threshold: int = 5) -> DistributorResult:
        # Attempt with cached token; on 401, invalidate + refresh + retry once.
        token_or_err = self._get_token()
        if isinstance(token_or_err, str):
            return make_error_result(self.name, token_or_err)
        try:
            return self._search_once(token_or_err.access_token, mpn, low_stock_threshold)
        except _Unauthorized:
            self._token_cache.invalidate()
            token_or_err = self._get_token(force_refresh=True)
            if isinstance(token_or_err, str):
                return make_error_result(self.name, token_or_err)
            try:
                return self._search_once(token_or_err.access_token, mpn, low_stock_threshold)
            except _Unauthorized:
                return make_error_result(self.name, "auth failed after refresh")

    def _search_once(
        self, access_token: str, mpn: str, low_stock_threshold: int
    ) -> DistributorResult:
        """Run one search request. Raises `_Unauthorized` on HTTP 401 so the caller
        can choose to refresh and retry; all other errors become DistributorResult."""
        headers = {
            "Authorization": f"Bearer {access_token}",
            "X-DIGIKEY-Client-Id": self._client_id,
            "X-DIGIKEY-Locale-Site": self._locale_site,
            "X-DIGIKEY-Locale-Language": self._locale_language,
            "X-DIGIKEY-Locale-Currency": self._locale_currency,
            "Content-Type": "application/json",
        }
        try:
            resp = self._ensure_http().post(
                SEARCH_URL,
                headers=headers,
                json={"Keywords": mpn, "Limit": 5},
            )
            if resp.status_code == 401:
                raise _Unauthorized()
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPStatusError as exc:
            return make_error_result(
                self.name,
                sanitize_error(f"search HTTP {exc.response.status_code}") or "search HTTP error",
            )
        except httpx.TimeoutException:
            return make_error_result(self.name, "search timeout")
        except httpx.HTTPError as exc:
            return make_error_result(
                self.name,
                sanitize_error(f"search {type(exc).__name__}") or "search transport error",
            )
        except ValueError:
            return make_error_result(self.name, "search returned non-JSON")
        return self._parse_response(data, low_stock_threshold=low_stock_threshold)

    def _parse_response(
        self, data: dict, *, low_stock_threshold: int
    ) -> DistributorResult:
        # Prefer ExactMatches when populated; fall back to Products[0].
        candidates = data.get("ExactMatches") or data.get("Products") or []
        if not candidates:
            return make_not_found_result(self.name)
        p = candidates[0]
        stock_qty = _parse_int(p.get("QuantityAvailable"))
        price_native = _parse_decimal(p.get("UnitPrice"))
        # Locale-currency header dictates the response currency.
        currency = self._locale_currency
        lead_weeks = p.get("ManufacturerLeadWeeks")
        lead_time = f"{lead_weeks} Weeks" if lead_weeks else None
        return DistributorResult(
            distributor=self.name,
            status=derive_status(stock_qty, low_stock_threshold),
            stock_qty=stock_qty,
            price_native=price_native,
            currency=currency,
            price_eur=None,
            lead_time=lead_time,
            replenishment_date=None,
            product_url=p.get("ProductUrl") or None,
            fetched_at=utc_now(),
            error=None,
        )

    def close(self) -> None:
        if self._owns_http and self._http is not None:
            self._http.close()
            self._http = None


class _Unauthorized(Exception):
    """Private signal: HTTP 401 from the search endpoint. Caller decides on refresh+retry."""


def _parse_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _parse_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (ValueError, TypeError):
        return None
