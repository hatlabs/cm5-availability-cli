"""Tests for the ERPNext data source."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import date
from pathlib import Path
from typing import Iterator
from unittest import mock

import pytest

from cm5_availability_cli.core import erpnext_source as src
from cm5_availability_cli.core.erpnext_source import (
    DEFAULT_MPN_PATTERN,
    ERPNextSourceError,
    _assemble_item_records,
    _parse_date,
    classify_mpn,
    fetch_items,
)


# ---------------------------------------------------------------------------
# classify_mpn — table-driven
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        (None, "unmapped"),
        ("", "unmapped"),
        ("   ", "unmapped"),
        ("SC1604", "ok"),
        ("SC1592", "ok"),
        ("CM5116000", "ok"),
        ("CM5108064", "ok"),
        ("SC 1604", "malformed_mpn"),       # internal whitespace
        ("sc1604", "malformed_mpn"),        # lowercase
        ("CM5116000-Plus", "malformed_mpn"),  # suffix
        ("RPI-CM5", "malformed_mpn"),       # different scheme
        ("SC", "malformed_mpn"),            # no digits
        ("CM516000", "malformed_mpn"),      # CM5 form needs exactly 6 digits
    ],
)
def test_classify_mpn(value, expected):
    assert classify_mpn(value) == expected


def test_classify_mpn_custom_pattern():
    custom = re.compile(r"^XYZ\d+$")
    assert classify_mpn("XYZ123", custom) == "ok"
    assert classify_mpn("SC1604", custom) == "malformed_mpn"


# ---------------------------------------------------------------------------
# _assemble_item_records — pure function tests (no subprocess)
# ---------------------------------------------------------------------------

def test_assemble_happy_path():
    items = [
        {"item_code": "SOM-CM5108064", "default_manufacturer_part_no": "SC1604"},
        {"item_code": "SOM-CM5104032", "default_manufacturer_part_no": None},
    ]
    bins = [
        {"item_code": "SOM-CM5108064", "warehouse": "Stores - HL", "actual_qty": 3},
    ]
    pos = [
        {
            "item_code": "SOM-CM5108064",
            "qty": 15,
            "received_qty": 0,
            "parent": "PUR-ORD-2026-00029",
            "parent_supplier": "Dustin Finland Oy",
            "parent_schedule_date": "2026-06-22",
        }
    ]
    out = _assemble_item_records(items, bins, pos, DEFAULT_MPN_PATTERN)
    assert len(out) == 2
    by_code = {r.item_code: r for r in out}
    assert by_code["SOM-CM5108064"].mpn_status == "ok"
    assert by_code["SOM-CM5108064"].manufacturer_part_no == "SC1604"
    assert len(by_code["SOM-CM5108064"].on_hand) == 1
    assert by_code["SOM-CM5108064"].on_hand[0].qty == 3
    assert len(by_code["SOM-CM5108064"].open_pos) == 1
    assert by_code["SOM-CM5108064"].open_pos[0].outstanding_qty == 15
    assert by_code["SOM-CM5108064"].open_pos[0].schedule_date == date(2026, 6, 22)
    assert by_code["SOM-CM5108064"].open_pos[0].supplier == "Dustin Finland Oy"
    # The unmapped item still appears, just with empty arrays.
    assert by_code["SOM-CM5104032"].mpn_status == "unmapped"
    assert by_code["SOM-CM5104032"].on_hand == ()
    assert by_code["SOM-CM5104032"].open_pos == ()


def test_assemble_multiple_warehouses_per_item():
    items = [{"item_code": "SOM-CM5108064", "default_manufacturer_part_no": "SC1604"}]
    bins = [
        {"item_code": "SOM-CM5108064", "warehouse": "Stores - HL", "actual_qty": 3},
        {"item_code": "SOM-CM5108064", "warehouse": "AnBox - HL", "actual_qty": 0},
    ]
    out = _assemble_item_records(items, bins, [], DEFAULT_MPN_PATTERN)
    on_hand_warehouses = {e.warehouse for e in out[0].on_hand}
    assert on_hand_warehouses == {"Stores - HL", "AnBox - HL"}
    # Zero-qty Bin row is retained — it encodes "warehouse exists, currently empty".
    qtys = {e.warehouse: e.qty for e in out[0].on_hand}
    assert qtys["AnBox - HL"] == 0


def test_assemble_drops_orphan_bin():
    """A Bin row for an item not in the item-list result must be silently dropped."""
    items = [{"item_code": "SOM-CM5108064", "default_manufacturer_part_no": "SC1604"}]
    bins = [
        {"item_code": "SOM-CM5108064", "warehouse": "Stores - HL", "actual_qty": 3},
        {"item_code": "SOM-CM5-PHANTOM", "warehouse": "Stores - HL", "actual_qty": 99},
    ]
    out = _assemble_item_records(items, bins, [], DEFAULT_MPN_PATTERN)
    assert len(out) == 1
    assert len(out[0].on_hand) == 1
    assert all(e.warehouse == "Stores - HL" for e in out[0].on_hand)


def test_assemble_drops_fully_received_po():
    items = [{"item_code": "SOM-CM5108064", "default_manufacturer_part_no": "SC1604"}]
    pos = [
        {"item_code": "SOM-CM5108064", "qty": 5, "received_qty": 5, "parent": "PO1"},
    ]
    out = _assemble_item_records(items, [], pos, DEFAULT_MPN_PATTERN)
    assert out[0].open_pos == ()


def test_assemble_keeps_partially_received_po():
    items = [{"item_code": "SOM-CM5108064", "default_manufacturer_part_no": "SC1604"}]
    pos = [
        {"item_code": "SOM-CM5108064", "qty": 15, "received_qty": 7, "parent": "PO1"},
    ]
    out = _assemble_item_records(items, [], pos, DEFAULT_MPN_PATTERN)
    assert len(out[0].open_pos) == 1
    assert out[0].open_pos[0].outstanding_qty == 8


def test_assemble_no_bins_no_pos_yields_empty_tuples():
    items = [{"item_code": "SOM-CM5108064", "default_manufacturer_part_no": "SC1604"}]
    out = _assemble_item_records(items, [], [], DEFAULT_MPN_PATTERN)
    assert out[0].on_hand == ()
    assert out[0].open_pos == ()


def test_assemble_malformed_mpn():
    items = [{"item_code": "SOM-CM5108064", "default_manufacturer_part_no": "sc1604"}]
    out = _assemble_item_records(items, [], [], DEFAULT_MPN_PATTERN)
    assert out[0].mpn_status == "malformed_mpn"
    assert out[0].manufacturer_part_no == "sc1604"


# ---------------------------------------------------------------------------
# _parse_date
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-06-22", date(2026, 6, 22)),
        ("2026-06-22T00:00:00", date(2026, 6, 22)),  # only first 10 chars used
        ("", None),
        (None, None),
        ("not-a-date", None),
    ],
)
def test_parse_date(value, expected):
    assert _parse_date(value) == expected


# ---------------------------------------------------------------------------
# fetch_items — subprocess integration with mocks
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide a fake erpnext-cli binary that exists on disk so resolve_erpnext_cli_path()
    finds it. The subprocess call itself is mocked elsewhere."""
    fake = tmp_path / "erpnext-cli"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setattr(src, "resolve_erpnext_cli_path", lambda: fake)
    return fake


def _make_completed(stdout: str, *, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_fetch_items_runs_three_subprocess_calls_with_shell_false(fake_binary, monkeypatch):
    payloads: Iterator[str] = iter([
        json.dumps([{"item_code": "SOM-CM5108064", "default_manufacturer_part_no": "SC1604"}]),
        json.dumps([{"item_code": "SOM-CM5108064", "warehouse": "Stores - HL", "actual_qty": 3}]),
        json.dumps([]),
    ])
    captured: list[dict] = []

    def fake_run(args, **kw):
        captured.append({"args": args, "shell": kw.get("shell"), "check": kw.get("check")})
        return _make_completed(next(payloads))

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = fetch_items()
    assert len(captured) == 3
    # shell=False on every call (critical for injection safety).
    assert all(c["shell"] is False for c in captured)
    assert all(c["check"] is True for c in captured)
    # The argv must be a list, never a string.
    assert all(isinstance(c["args"], list) for c in captured)
    # First call queries Item; second queries Bin; third does document children PO.
    # argv layout: [binary, --json, document, list|children, <DocType>, ...]
    assert captured[0]["args"][2] == "document"
    assert captured[0]["args"][3] == "list"
    assert captured[0]["args"][4] == "Item"
    assert captured[1]["args"][4] == "Bin"
    assert captured[2]["args"][3] == "children"
    assert captured[2]["args"][4] == "Purchase Order"
    # has_variants=0 must be in the Item filter (template item exclusion).
    items_filter = json.loads(captured[0]["args"][6])
    assert items_filter["has_variants"] == 0
    assert items_filter["item_code"] == ["like", "SOM-CM5%"]
    # Bin filter uses warehouses argument.
    bins_filter = json.loads(captured[1]["args"][6])
    assert bins_filter["warehouse"] == ["in", ["Stores - HL"]]
    assert len(out) == 1
    assert out[0].on_hand[0].qty == 3


def test_fetch_items_warehouses_override(fake_binary, monkeypatch):
    payloads = iter([json.dumps([]) for _ in range(3)])
    captured: list[list[str]] = []

    def fake_run(args, **kw):
        captured.append(args)
        return _make_completed(next(payloads))

    monkeypatch.setattr(subprocess, "run", fake_run)
    fetch_items(warehouses=["Stores - HL", "AnBox - HL"])
    bins_filter = json.loads(captured[1][6])
    assert bins_filter["warehouse"] == ["in", ["Stores - HL", "AnBox - HL"]]


def test_fetch_items_empty_warehouses_defaults(fake_binary, monkeypatch):
    payloads = iter([json.dumps([]) for _ in range(3)])
    captured: list[list[str]] = []

    def fake_run(args, **kw):
        captured.append(args)
        return _make_completed(next(payloads))

    monkeypatch.setattr(subprocess, "run", fake_run)
    fetch_items(warehouses=[])
    bins_filter = json.loads(captured[1][6])
    assert bins_filter["warehouse"] == ["in", ["Stores - HL"]]


def test_fetch_items_subprocess_nonzero_raises_sanitized(fake_binary, monkeypatch):
    """Stderr containing a URL with auth params must be sanitized in the raised message."""
    def fake_run(args, **kw):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args,
            output="",
            stderr="HTTP 401 at https://erpnext.hatlabs.fi/api/?api_key=SECRETKEYabc",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ERPNextSourceError) as exc_info:
        fetch_items()
    msg = str(exc_info.value)
    assert "SECRETKEYabc" not in msg
    assert "<redacted>" in msg


def test_fetch_items_non_json_output_raises(fake_binary, monkeypatch):
    def fake_run(args, **kw):
        return _make_completed("not json at all")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ERPNextSourceError) as exc_info:
        fetch_items()
    assert "non-JSON" in str(exc_info.value)


def test_resolve_erpnext_cli_missing_raises():
    """When the binary exists nowhere, we raise an actionable error."""
    with mock.patch.object(src, "Path") as fake_path, mock.patch.object(src, "shutil") as fake_shutil:
        fake_path.return_value.parent.__truediv__ = mock.Mock(
            return_value=mock.Mock(is_file=lambda: False)
        )
        fake_shutil.which.return_value = None
        # Easier: patch directly on the underlying calls.
    # Simpler approach — just monkey patch:
    with mock.patch("cm5_availability_cli.core.erpnext_source.shutil.which", return_value=None), \
         mock.patch("cm5_availability_cli.core.erpnext_source.Path") as PathMock:
        instance = PathMock.return_value
        instance.parent = Path("/nonexistent")
        with pytest.raises(ERPNextSourceError) as exc_info:
            src.resolve_erpnext_cli_path()
        assert "not found" in str(exc_info.value).lower()
        assert "./run setup" in str(exc_info.value)
