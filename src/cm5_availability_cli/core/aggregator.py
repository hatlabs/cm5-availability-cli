"""Aggregator — orchestrates ERPNext + distributor + FX into the v1 envelope.

Concurrency:
  ThreadPoolExecutor with max_workers = number of (item × distributor) pairs.
  No queueing; all queries run in parallel. Timeouts live at the httpx layer
  inside each distributor client. An aggregator-level monotonic deadline
  (DEFAULT_DEADLINE_SECONDS) bounds the total wall time as a defensive ceiling.

Summary derivation:
  Per-distributor: ok / error / partial based on per-item DistributorResult.status.
  Per-fx: ok / error based on FXConverter.fetch_status().
  Per-erpnext: ok if rows were constructed; no error state in v1 (ERPNext failure
  is fatal, surfaced via exit code 3 rather than a summary state).
"""

from __future__ import annotations

import logging
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Iterable

from cm5_availability_cli.core.distributors.base import (
    CANONICAL_DISTRIBUTORS,
    DistributorClient,
    make_error_result,
)
from cm5_availability_cli.core.fx import FXConverter
from cm5_availability_cli.core.types import (
    DistributorResult,
    ItemRecord,
    OnHandEntry,
    OpenPO,
    SummaryState,
)

log = logging.getLogger(__name__)

DEFAULT_DEADLINE_SECONDS = 25.0
SCHEMA_VERSION = "1"


def run_aggregator(
    *,
    items: list[ItemRecord],
    clients: list[DistributorClient],
    fx: FXConverter,
    low_stock_threshold: int = 5,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
) -> dict:
    """Run all (item × client) queries concurrently and assemble the v1 envelope.

    `items` is authoritative — items with mpn_status != 'ok' are emitted with an
    empty distributors map and no client calls are made on their behalf.
    Per-client failures isolate (per origin R20).
    """
    started_monotonic = time.monotonic()
    deadline_monotonic = started_monotonic + deadline_seconds

    queryable_items = [it for it in items if it.mpn_status == "ok"]
    work_list: list[tuple[ItemRecord, DistributorClient]] = [
        (item, client) for item in queryable_items for client in clients
    ]

    results_by_pair: dict[tuple[str, str], DistributorResult] = {}

    if work_list:
        max_workers = max(1, len(work_list))
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="cm5-dist") as pool:
            future_map: dict[Future, tuple[ItemRecord, DistributorClient]] = {}
            for item, client in work_list:
                fut = pool.submit(
                    _safe_query, client, item.manufacturer_part_no or "", low_stock_threshold
                )
                future_map[fut] = (item, client)

            remaining = max(0.1, deadline_monotonic - time.monotonic())
            done, pending = wait(future_map.keys(), timeout=remaining)

            for fut in done:
                item, client = future_map[fut]
                exc = fut.exception()
                if exc is not None:
                    res = make_error_result(client.name, f"unexpected: {type(exc).__name__}")
                else:
                    res = fut.result()
                results_by_pair[(item.item_code, client.name)] = res

            # Anything left over hit the aggregator deadline. Mark as error;
            # the underlying httpx call will eventually time out on its own.
            for fut in pending:
                item, client = future_map[fut]
                results_by_pair[(item.item_code, client.name)] = make_error_result(
                    client.name, "aggregator deadline exceeded"
                )

    # Apply FX to every successful row.
    for key, res in list(results_by_pair.items()):
        if res.price_native is not None and res.currency:
            results_by_pair[key] = dataclass_replace(
                res, price_eur=fx.to_eur(res.price_native, res.currency)
            )

    # Build the per-item envelope.
    items_out: list[dict] = []
    for item in items:
        per_dist: dict[str, dict] = {}
        if item.mpn_status == "ok":
            for client in clients:
                res = results_by_pair.get((item.item_code, client.name))
                if res is None:
                    res = make_error_result(client.name, "aggregator missed scheduling")
                per_dist[client.name] = _result_to_dict(res)
        items_out.append({
            "item_code": item.item_code,
            "manufacturer_part_no": item.manufacturer_part_no,
            "mpn_status": item.mpn_status,
            "erpnext": {
                "on_hand": [_on_hand_to_dict(e) for e in item.on_hand],
                "open_pos": [_open_po_to_dict(p) for p in item.open_pos],
            },
            "distributors": per_dist,
        })

    summary = _derive_summary(clients, results_by_pair, fx)

    return {
        "run_id": str(uuid.uuid4()),
        "schema_version": SCHEMA_VERSION,
        "fetched_at": _utc_iso(datetime.now(UTC)),
        "summary": summary,
        "items": items_out,
    }


def _safe_query(client: DistributorClient, mpn: str, threshold: int) -> DistributorResult:
    """Wrap query() so unexpected exceptions become DistributorResult.error rather
    than crashing the aggregator. Distributor clients should already catch their own
    transport errors; this is a defense-in-depth net."""
    try:
        return client.query(mpn, low_stock_threshold=threshold)
    except Exception as exc:  # noqa: BLE001
        log.exception("Unexpected exception in %s.query", client.name)
        return make_error_result(client.name, f"unexpected: {type(exc).__name__}")


def _derive_summary(
    clients: list[DistributorClient],
    results: dict[tuple[str, str], DistributorResult],
    fx: FXConverter,
) -> dict[str, SummaryState]:
    summary: dict[str, SummaryState] = {}
    for client in clients:
        per_client_results = [r for (_, dname), r in results.items() if dname == client.name]
        if not per_client_results:
            summary[client.name] = "skipped"
            continue
        ok_count = sum(1 for r in per_client_results if r.status != "error")
        err_count = sum(1 for r in per_client_results if r.status == "error")
        if err_count == 0:
            summary[client.name] = "ok"
        elif ok_count == 0:
            summary[client.name] = "error"
        else:
            summary[client.name] = "partial"

    # Always emit the canonical distributor keys, even if a client wasn't passed in.
    for name in CANONICAL_DISTRIBUTORS:
        if name not in summary:
            summary[name] = "skipped"

    # FX status reflects whether the converter actually fetched (or failed to).
    # 'unused' means no non-EUR conversion was attempted — treat as ok.
    fx_status = fx.fetch_status()
    fx_summary: SummaryState = "ok" if fx_status in ("ok", "unused") else "error"
    summary["fx"] = fx_summary
    # If we reach this point, ERPNext source succeeded (fatal failures abort
    # earlier with exit code 3). Always emit erpnext: ok in v1; Phase 2 may
    # introduce a --no-erpnext mode that downgrades this to 'skipped'.
    summary["erpnext"] = "ok"
    return summary


def with_no_key_summary(summary: dict, missing: Iterable[str]) -> dict:
    """Mark missing-credential distributors as 'no_key' in an existing summary."""
    out = dict(summary)
    for name in missing:
        out[name] = "no_key"
    return out


# ---------------------------------------------------------------------------
# Plain conversion helpers — no dataclasses.asdict because Decimal/datetime need care.
# ---------------------------------------------------------------------------


def _result_to_dict(r: DistributorResult) -> dict:
    return {
        "status": r.status,
        "stock_qty": r.stock_qty,
        "price_native": _decimal_to_jsonable(r.price_native),
        "currency": r.currency,
        "price_eur": _decimal_to_jsonable(r.price_eur),
        "lead_time": r.lead_time,
        "replenishment_date": r.replenishment_date.isoformat() if r.replenishment_date else None,
        "product_url": r.product_url,
        "fetched_at": _utc_iso(r.fetched_at),
        "error": r.error,
    }


def _on_hand_to_dict(e: OnHandEntry) -> dict:
    return {"warehouse": e.warehouse, "qty": e.qty}


def _open_po_to_dict(p: OpenPO) -> dict:
    return {
        "po": p.po,
        "qty": p.qty,
        "outstanding_qty": p.outstanding_qty,
        "schedule_date": p.schedule_date.isoformat() if p.schedule_date else None,
        "supplier": p.supplier,
    }


def _decimal_to_jsonable(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def _utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


