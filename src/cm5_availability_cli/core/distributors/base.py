"""Distributor client base class.

Three distributor clients implement a uniform contract returning DistributorResult.
The aggregator iterates over a list of clients and treats per-client failures as
isolated (per origin R20).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from decimal import Decimal

from cm5_availability_cli.core.types import DistributorResult, DistributorStatus

log = logging.getLogger(__name__)


def derive_status(stock_qty: int | None, low_stock_threshold: int) -> DistributorStatus:
    """Compute the per-row status enum from the stock quantity.

    Threshold semantics: `low_stock` is assigned when 0 < stock <= threshold.
    Threshold of 0 means `low_stock` is never assigned (only `in_stock` /
    `out_of_stock` are possible for found products).
    """
    if stock_qty is None:
        return "not_found"
    if stock_qty <= 0:
        return "out_of_stock"
    if stock_qty <= low_stock_threshold:
        return "low_stock"
    return "in_stock"


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp suitable for fetched_at."""
    return datetime.now(UTC)


def make_error_result(
    distributor: str,
    error_message: str,
) -> DistributorResult:
    """Build a DistributorResult representing an API/transport failure."""
    return DistributorResult(
        distributor=distributor,
        status="error",
        stock_qty=None,
        price_native=None,
        currency=None,
        price_eur=None,
        lead_time=None,
        replenishment_date=None,
        product_url=None,
        fetched_at=utc_now(),
        error=error_message[:500],
    )


def make_not_found_result(distributor: str) -> DistributorResult:
    return DistributorResult(
        distributor=distributor,
        status="not_found",
        stock_qty=None,
        price_native=None,
        currency=None,
        price_eur=None,
        lead_time=None,
        replenishment_date=None,
        product_url=None,
        fetched_at=utc_now(),
        error=None,
    )


class DistributorClient(ABC):
    """Abstract base. Concrete clients own their HTTP, auth, and parsing."""

    name: str  # e.g. "farnell", "digikey", "mouser"

    @abstractmethod
    def query(self, mpn: str, *, low_stock_threshold: int = 5) -> DistributorResult:
        """Query the distributor for a single MPN. Per-call errors are caught and
        surfaced via DistributorResult.error / status='error' — they must not propagate
        as exceptions across this boundary."""
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - default no-op
        pass


# Re-export Decimal so client modules don't have to import it separately.
__all__ = [
    "DistributorClient",
    "Decimal",
    "derive_status",
    "make_error_result",
    "make_not_found_result",
    "utc_now",
]
