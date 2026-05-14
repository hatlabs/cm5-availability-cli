"""Shared dataclasses for the v1 envelope.

Frozen dataclasses; converted to dicts at the JSON-emission boundary by the
aggregator (Unit 7).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

MpnStatus = Literal["ok", "unmapped", "malformed_mpn"]
DistributorStatus = Literal[
    "in_stock", "low_stock", "out_of_stock", "not_found", "error"
]
SummaryState = Literal["ok", "error", "partial", "skipped", "no_key"]


@dataclass(frozen=True)
class OnHandEntry:
    warehouse: str
    qty: float


@dataclass(frozen=True)
class OpenPO:
    po: str
    qty: float
    outstanding_qty: float
    schedule_date: date | None
    supplier: str | None


@dataclass(frozen=True)
class ItemRecord:
    item_code: str
    manufacturer_part_no: str | None
    mpn_status: MpnStatus
    on_hand: tuple[OnHandEntry, ...]
    open_pos: tuple[OpenPO, ...]


@dataclass(frozen=True)
class DistributorResult:
    distributor: str
    status: DistributorStatus
    stock_qty: int | None
    price_native: Decimal | None
    currency: str | None
    price_eur: Decimal | None
    lead_time: str | None
    replenishment_date: date | None
    product_url: str | None
    fetched_at: datetime
    error: str | None
