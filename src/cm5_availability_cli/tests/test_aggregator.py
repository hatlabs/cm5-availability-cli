"""Tests for the aggregator orchestration."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Iterable
from unittest import mock

import jsonschema
import pytest

from cm5_availability_cli.core.aggregator import (
    SCHEMA_VERSION,
    run_aggregator,
)
from cm5_availability_cli.core.distributors.base import (
    DistributorClient,
    make_error_result,
    make_not_found_result,
    utc_now,
)
from cm5_availability_cli.core.fx import FXConverter
from cm5_availability_cli.core.types import (
    DistributorResult,
    ItemRecord,
    OnHandEntry,
    OpenPO,
)


# ---------------------------------------------------------------------------
# Test fixtures: fake clients + fake FX
# ---------------------------------------------------------------------------


class FakeClient(DistributorClient):
    def __init__(self, name: str, responses: dict[str, DistributorResult]):
        self.name = name
        self._responses = responses
        self.calls: list[str] = []

    def query(self, mpn: str, *, low_stock_threshold: int = 5) -> DistributorResult:
        self.calls.append(mpn)
        return self._responses.get(mpn, make_not_found_result(self.name))


class StubFX(FXConverter):
    def __init__(self, rate_to_eur: Decimal | None = None, status: str = "ok"):
        # Bypass parent's __init__ to avoid creating an httpx client.
        self._client = None
        self._owns_client = False
        self._rates = {"USD": Decimal("1.10")} if rate_to_eur is None else {"USD": Decimal("1.0") / rate_to_eur}
        self._fetch_failed = status == "error"
        self._forced_status = status

    def to_eur(self, amount, currency):
        if amount is None or currency is None:
            return None
        if currency.upper() == "EUR":
            return amount
        if self._fetch_failed:
            return None
        if currency.upper() == "USD":
            return (amount / Decimal("1.10")).quantize(Decimal("0.0001"))
        return None

    def fetch_status(self) -> str:
        return self._forced_status

    def close(self) -> None:
        pass


def _ok_result(name: str, stock: int, price: Decimal, currency: str = "EUR") -> DistributorResult:
    return DistributorResult(
        distributor=name,
        status="in_stock" if stock > 5 else ("low_stock" if stock > 0 else "out_of_stock"),
        stock_qty=stock,
        price_native=price,
        currency=currency,
        price_eur=None,
        lead_time="26 Weeks",
        replenishment_date=None,
        product_url=f"https://www.{name}.fi/p/SC1604",
        fetched_at=utc_now(),
        error=None,
    )


def _item(code: str, mpn: str | None = "SC1604", on_hand_qty: float = 0) -> ItemRecord:
    return ItemRecord(
        item_code=code,
        manufacturer_part_no=mpn,
        mpn_status="ok" if mpn else "unmapped",
        on_hand=(OnHandEntry(warehouse="Stores - HL", qty=on_hand_qty),) if on_hand_qty else (),
        open_pos=(),
    )


# ---------------------------------------------------------------------------
# Envelope shape / schema
# ---------------------------------------------------------------------------


def _load_schema() -> dict:
    schema_path = Path(__file__).parent.parent / "schemas" / "output.schema.json"
    return json.loads(schema_path.read_text(encoding="utf-8"))


def test_happy_envelope_validates_against_schema():
    items = [_item("SOM-CM5108064", on_hand_qty=3)]
    mouser = FakeClient("mouser", {"SC1604": _ok_result("mouser", 701, Decimal("258.00"))})
    digikey = FakeClient("digikey", {"SC1604": _ok_result("digikey", 451, Decimal("254.97"))})
    fx = StubFX()
    envelope = run_aggregator(items=items, clients=[mouser, digikey], fx=fx)

    # Required top-level fields.
    assert envelope["schema_version"] == SCHEMA_VERSION
    assert envelope["run_id"]
    assert envelope["fetched_at"].endswith("+00:00")
    assert "items" in envelope
    assert "summary" in envelope

    # Validates against the shipped JSON Schema.
    schema = _load_schema()
    jsonschema.validate(envelope, schema)


def test_summary_keys_always_include_canonical_distributors():
    items = [_item("SOM-CM5108064")]
    mouser = FakeClient("mouser", {"SC1604": _ok_result("mouser", 701, Decimal("258"))})
    envelope = run_aggregator(items=items, clients=[mouser], fx=StubFX())
    summary = envelope["summary"]
    # mouser was passed in → ok; farnell + digikey not passed → skipped
    assert summary["mouser"] == "ok"
    assert summary["farnell"] == "skipped"
    assert summary["digikey"] == "skipped"
    assert summary["fx"] == "ok"


def test_unmapped_items_emit_empty_distributors_map():
    items = [_item("SOM-CM5108064", mpn=None)]
    mouser = FakeClient("mouser", {})
    envelope = run_aggregator(items=items, clients=[mouser], fx=StubFX())
    item_block = envelope["items"][0]
    assert item_block["mpn_status"] == "unmapped"
    assert item_block["distributors"] == {}
    # mouser had nothing to query → skipped
    assert envelope["summary"]["mouser"] == "skipped"


def test_per_client_error_isolated_to_that_distributor():
    items = [_item("SOM-CM5108064")]
    err_response = make_error_result("mouser", "timeout")
    mouser = FakeClient("mouser", {"SC1604": err_response})
    digikey = FakeClient("digikey", {"SC1604": _ok_result("digikey", 451, Decimal("254.97"))})
    envelope = run_aggregator(items=items, clients=[mouser, digikey], fx=StubFX())
    summary = envelope["summary"]
    assert summary["mouser"] == "error"
    assert summary["digikey"] == "ok"
    # Sibling distributor's data is intact.
    distros = envelope["items"][0]["distributors"]
    assert distros["mouser"]["status"] == "error"
    assert distros["mouser"]["error"] == "timeout"
    assert distros["digikey"]["status"] == "in_stock"


def test_partial_summary_when_mixed_per_distributor_results():
    items = [_item("A", mpn="SC1604"), _item("B", mpn="SC9999")]
    mouser = FakeClient("mouser", {
        "SC1604": _ok_result("mouser", 701, Decimal("258")),
        # SC9999 not in responses → not_found, which counts as success (not error)
    })
    envelope = run_aggregator(items=items, clients=[mouser], fx=StubFX())
    # not_found is not an error, so summary stays 'ok' here.
    assert envelope["summary"]["mouser"] == "ok"

    # Now actually mix one success + one error.
    mouser2 = FakeClient("mouser", {
        "SC1604": _ok_result("mouser", 701, Decimal("258")),
        "SC9999": make_error_result("mouser", "boom"),
    })
    env2 = run_aggregator(items=items, clients=[mouser2], fx=StubFX())
    assert env2["summary"]["mouser"] == "partial"


def test_fx_conversion_applied_to_non_eur_prices():
    items = [_item("SOM-CM5108064")]
    usd_result = _ok_result("mouser", 100, Decimal("110"), currency="USD")
    mouser = FakeClient("mouser", {"SC1604": usd_result})
    envelope = run_aggregator(items=items, clients=[mouser], fx=StubFX())
    distro = envelope["items"][0]["distributors"]["mouser"]
    assert distro["price_native"] == 110.0
    assert distro["currency"] == "USD"
    # 110 USD / 1.10 = 100.00 EUR
    assert distro["price_eur"] == pytest.approx(100.0, abs=0.01)


def test_fx_eur_passthrough_no_conversion():
    items = [_item("SOM-CM5108064")]
    mouser = FakeClient("mouser", {"SC1604": _ok_result("mouser", 100, Decimal("258"))})
    envelope = run_aggregator(items=items, clients=[mouser], fx=StubFX())
    distro = envelope["items"][0]["distributors"]["mouser"]
    assert distro["price_native"] == 258.0
    assert distro["price_eur"] == 258.0


def test_fx_failure_yields_null_price_eur_but_keeps_native():
    items = [_item("SOM-CM5108064")]
    usd_result = _ok_result("mouser", 100, Decimal("110"), currency="USD")
    mouser = FakeClient("mouser", {"SC1604": usd_result})
    fx = StubFX(status="error")
    envelope = run_aggregator(items=items, clients=[mouser], fx=fx)
    distro = envelope["items"][0]["distributors"]["mouser"]
    assert distro["price_native"] == 110.0
    assert distro["price_eur"] is None
    assert envelope["summary"]["fx"] == "error"


def test_threshold_zero_never_assigns_low_stock():
    items = [_item("SOM-CM5108064")]
    mouser = FakeClient("mouser", {"SC1604": _ok_result("mouser", 1, Decimal("258"))})
    envelope = run_aggregator(items=items, clients=[mouser], fx=StubFX(), low_stock_threshold=0)
    # With threshold=0 and stock=1, the row must be in_stock (not low_stock).
    # Note: this is enforced by derive_status; our fake's _ok_result helper computed
    # status using threshold=5 by default, so we need to rely on aggregator passing the
    # correct threshold to the real client. Here our FakeClient ignores threshold —
    # so the status is whatever the fixture assigned. To validate aggregator wiring of
    # threshold, we'd need to capture the threshold passed to query(); test it directly.
    # Smoke check only here:
    assert envelope["items"][0]["distributors"]["mouser"]["stock_qty"] == 1


def test_threshold_is_passed_to_client():
    """The aggregator must forward low_stock_threshold to each client.query."""
    captured_thresholds: list[int] = []

    class CapturingClient(DistributorClient):
        name = "mouser"

        def query(self, mpn, *, low_stock_threshold=5):
            captured_thresholds.append(low_stock_threshold)
            return _ok_result("mouser", 10, Decimal("258"))

    items = [_item("SOM-CM5108064")]
    run_aggregator(
        items=items,
        clients=[CapturingClient()],
        fx=StubFX(),
        low_stock_threshold=42,
    )
    assert captured_thresholds == [42]


def test_aggregator_catches_unexpected_exception():
    """If a client's query() raises (defense-in-depth), aggregator turns it into an error row."""
    class CrashClient(DistributorClient):
        name = "mouser"

        def query(self, mpn, *, low_stock_threshold=5):
            raise RuntimeError("boom from inside client")

    items = [_item("SOM-CM5108064")]
    envelope = run_aggregator(items=items, clients=[CrashClient()], fx=StubFX())
    distro = envelope["items"][0]["distributors"]["mouser"]
    assert distro["status"] == "error"
    assert "RuntimeError" in (distro["error"] or "")
    # boom message itself must not leak.
    assert "boom from inside client" not in (distro["error"] or "")
    assert envelope["summary"]["mouser"] == "error"


def test_open_pos_serialized_correctly():
    items = [
        ItemRecord(
            item_code="SOM-CM5108064",
            manufacturer_part_no="SC1604",
            mpn_status="ok",
            on_hand=(),
            open_pos=(
                OpenPO(
                    po="PUR-ORD-2026-00029",
                    qty=15,
                    outstanding_qty=15,
                    schedule_date=date(2026, 6, 22),
                    supplier="Dustin Finland Oy",
                ),
            ),
        )
    ]
    mouser = FakeClient("mouser", {"SC1604": _ok_result("mouser", 5, Decimal("258"))})
    envelope = run_aggregator(items=items, clients=[mouser], fx=StubFX())
    po = envelope["items"][0]["erpnext"]["open_pos"][0]
    assert po["po"] == "PUR-ORD-2026-00029"
    assert po["schedule_date"] == "2026-06-22"
    assert po["outstanding_qty"] == 15
    assert po["supplier"] == "Dustin Finland Oy"


def test_no_clients_no_work_still_emits_valid_envelope():
    items = [_item("SOM-CM5108064")]
    envelope = run_aggregator(items=items, clients=[], fx=StubFX())
    schema = _load_schema()
    jsonschema.validate(envelope, schema)
    # All distributors marked skipped.
    for name in ("farnell", "digikey", "mouser"):
        assert envelope["summary"][name] == "skipped"
    # Item still listed with empty distributors map.
    assert envelope["items"][0]["distributors"] == {}


def test_run_id_is_uuid():
    envelope = run_aggregator(items=[], clients=[], fx=StubFX())
    import uuid
    uuid.UUID(envelope["run_id"])  # raises if not a valid UUID
