"""ERPNext data source via subprocess `erpnext-cli`.

Why subprocess instead of importing erpnext-cli as a library? Stable CLI
boundary that survives internal refactors of erpnext-cli, and matches the
"agent-native composability" convention of the ops workspace. Trade-off: pays
Python startup cost per call (~150-400 ms × 3 calls).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Iterable

from cm5_availability_cli.core.types import (
    ItemRecord,
    MpnStatus,
    OnHandEntry,
    OpenPO,
)

# Default valid-MPN regex. Anchored, conservative. Updateable as a single
# constant if Unit 1 API recon proves a different canonical form is required.
DEFAULT_MPN_PATTERN = re.compile(r"^(SC\d+|CM5\d{6})$")

DEFAULT_ITEM_CODE_PATTERN = "SOM-CM5%"
DEFAULT_WAREHOUSE = "Stores - HL"


class ERPNextSourceError(RuntimeError):
    """Raised when the underlying erpnext-cli subprocess cannot produce a result.

    The message has already been sanitized of any auth-bearing URL fragments.
    """


def resolve_erpnext_cli_path() -> Path:
    """Locate the erpnext-cli binary.

    Strategy:
    1. Same venv as the running Python interpreter (most reliable —
       works regardless of caller's $PATH).
    2. $PATH fallback via shutil.which.
    Raises ERPNextSourceError with an actionable message if neither resolves.
    """
    same_venv = Path(sys.executable).parent / "erpnext-cli"
    if same_venv.is_file():
        return same_venv
    on_path = shutil.which("erpnext-cli")
    if on_path:
        return Path(on_path)
    raise ERPNextSourceError(
        "erpnext-cli not found in the current venv or on PATH. "
        "Run `./run setup` (or `./run install-erpnext`) in the ops workspace."
    )


def classify_mpn(value: str | None, pattern: re.Pattern[str] = DEFAULT_MPN_PATTERN) -> MpnStatus:
    """Classify the ERPNext `default_manufacturer_part_no` field into the mpn_status enum."""
    if value is None or value.strip() == "":
        return "unmapped"
    if not pattern.match(value):
        return "malformed_mpn"
    return "ok"


def _run_cli(args: list[str]) -> list[dict]:
    """Invoke erpnext-cli with the given subargs and return its decoded JSON list.

    The first two arguments must be `["--json", <subcommand>]`; the caller
    supplies the rest. shell=False is enforced via list-arg invocation.
    """
    binary = resolve_erpnext_cli_path()
    try:
        proc = subprocess.run(
            [str(binary), *args],
            check=True,
            capture_output=True,
            text=True,
            shell=False,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        # Sanitize: erpnext-cli stderr can include the API URL with auth query
        # params on some failure modes. Strip query strings just in case.
        sanitized = re.sub(r"\?[^\s]+", "?<redacted>", stderr)
        raise ERPNextSourceError(
            f"erpnext-cli exited {exc.returncode}: {sanitized[:300]}"
        ) from None
    except FileNotFoundError:
        raise ERPNextSourceError(
            "erpnext-cli binary present but unable to launch (permissions or symlink issue)."
        ) from None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ERPNextSourceError(
            f"erpnext-cli returned non-JSON output: {exc}"
        ) from None


def _filter_dict_to_json(d: dict) -> str:
    """Serialize a filter dict using stable separators so caller's tests can match."""
    return json.dumps(d, separators=(",", ":"))


def fetch_items(
    *,
    item_code_pattern: str = DEFAULT_ITEM_CODE_PATTERN,
    warehouses: Iterable[str] = (DEFAULT_WAREHOUSE,),
    mpn_pattern: re.Pattern[str] = DEFAULT_MPN_PATTERN,
) -> list[ItemRecord]:
    """Fetch CM5 items, on-hand stock, and open POs from ERPNext.

    Three subprocess calls. The item list is authoritative — bins or PO lines
    referencing items not in the item-list result are silently dropped.
    Zero-qty Bin rows are retained as-is (they encode "warehouse exists for
    this item but is currently empty").
    """
    wh_list = list(warehouses) or [DEFAULT_WAREHOUSE]

    # 1. Items + default_manufacturer_part_no; exclude template rows via has_variants=0.
    items_filter = {
        "item_code": ["like", item_code_pattern],
        "has_variants": 0,
    }
    items_raw = _run_cli([
        "--json",
        "document",
        "list",
        "Item",
        "-f",
        _filter_dict_to_json(items_filter),
        "--fields",
        '["item_code","default_manufacturer_part_no"]',
    ])

    # 2. Bins for those items, filtered to requested warehouses.
    bins_filter = {
        "item_code": ["like", item_code_pattern],
        "warehouse": ["in", wh_list],
    }
    bins_raw = _run_cli([
        "--json",
        "document",
        "list",
        "Bin",
        "-f",
        _filter_dict_to_json(bins_filter),
        "--fields",
        '["item_code","warehouse","actual_qty"]',
    ])

    # 3. Open Purchase Order child lines (joined to parent via document children).
    po_parent_filter = {
        "docstatus": 1,
        "status": ["!=", "Completed"],
    }
    po_child_filter = [["item_code", "like", item_code_pattern]]
    pos_raw = _run_cli([
        "--json",
        "document",
        "children",
        "Purchase Order",
        "Purchase Order Item",
        "--parent-filters",
        _filter_dict_to_json(po_parent_filter),
        "--child-filters",
        json.dumps(po_child_filter, separators=(",", ":")),
        "--parent-fields",
        '["name","schedule_date","supplier","status"]',
        "--child-fields",
        '["item_code","qty","received_qty","schedule_date"]',
    ])

    return _assemble_item_records(items_raw, bins_raw, pos_raw, mpn_pattern)


def _assemble_item_records(
    items_raw: list[dict],
    bins_raw: list[dict],
    pos_raw: list[dict],
    mpn_pattern: re.Pattern[str],
) -> list[ItemRecord]:
    """Pure assembly step — no I/O, easy to test directly."""
    known_items: set[str] = {row["item_code"] for row in items_raw}

    # Group bins by item.
    bins_by_item: dict[str, list[OnHandEntry]] = {}
    for row in bins_raw:
        code = row.get("item_code")
        if code not in known_items:
            continue  # item-list authoritative; drop orphans
        bins_by_item.setdefault(code, []).append(
            OnHandEntry(warehouse=row["warehouse"], qty=float(row.get("actual_qty", 0)))
        )

    # Group open PO lines by item.
    pos_by_item: dict[str, list[OpenPO]] = {}
    for row in pos_raw:
        code = row.get("item_code")
        if code not in known_items:
            continue
        qty = float(row.get("qty", 0))
        received = float(row.get("received_qty", 0))
        outstanding = qty - received
        if outstanding <= 0:
            continue  # fully received; not open from procurement POV
        schedule = row.get("schedule_date") or row.get("parent_schedule_date")
        pos_by_item.setdefault(code, []).append(
            OpenPO(
                po=row.get("parent") or row.get("name", ""),
                qty=qty,
                outstanding_qty=outstanding,
                schedule_date=_parse_date(schedule),
                supplier=row.get("parent_supplier") or row.get("supplier"),
            )
        )

    records: list[ItemRecord] = []
    for row in items_raw:
        mpn = row.get("default_manufacturer_part_no")
        records.append(
            ItemRecord(
                item_code=row["item_code"],
                manufacturer_part_no=mpn,
                mpn_status=classify_mpn(mpn, mpn_pattern),
                on_hand=tuple(bins_by_item.get(row["item_code"], [])),
                open_pos=tuple(pos_by_item.get(row["item_code"], [])),
            )
        )
    return records


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None
