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
from typing import ClassVar

from cm5_availability_cli.core.types import DistributorResult, DistributorStatus
from cm5_availability_cli.utils.sanitize import sanitize_error

log = logging.getLogger(__name__)

# Canonical distributor names emitted in every summary block. Kept here as a
# single source of truth — both the aggregator and the CLI iterate over this.
CANONICAL_DISTRIBUTORS: tuple[str, ...] = ("farnell", "digikey", "mouser")

# Cap for the `error` field on DistributorResult. Bound the size of distributor-
# controlled text that will eventually land in Phase 2 history files.
ERROR_FIELD_MAX_LEN = 500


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
    """Build a DistributorResult representing an API/transport failure.

    Sanitization runs **before** truncation so a leaked-then-truncated secret
    cannot survive in the tail of the cap. See ce:review SEC-004.
    """
    sanitized = sanitize_error(error_message) or "error"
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
        error=sanitized[:ERROR_FIELD_MAX_LEN],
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

    # Per-subclass identifier — one of CANONICAL_DISTRIBUTORS.
    name: ClassVar[str]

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
    "CANONICAL_DISTRIBUTORS",
    "ERROR_FIELD_MAX_LEN",
    "DistributorClient",
    "Decimal",
    "derive_status",
    "make_error_result",
    "make_not_found_result",
    "utc_now",
]
