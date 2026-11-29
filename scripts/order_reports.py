"""Convert the trader's saved sim order list into state/order_reports.json.

  .venv/Scripts/python.exe scripts/order_reports.py --orders state/raw_orders.json

Maps broker rows to the approval ids of the latest run (ticket remark text) and writes
{"reports": {approval_id: {order_id, status, raw_status, filled_qty, avg_fill_price}}}.
Missing matches or invalid matched rows refuse the update, preserving prior reports.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from desk_common import STATE_DIR, read_json, utc_now, write_json
from load_config import load_config

LISTS = ("order_list", "orders", "history_order_list", "today_order_list", "data")
ID_KEYS = ("order_id", "orderid", "id")
STATUS_KEYS = ("order_status", "status", "order_state")
QTY_KEYS = ("order_qty", "qty", "quantity")
FILLED_KEYS = ("dealt_qty", "filled_qty", "filled_quantity", "dealt_amount_qty", "cum_qty")
PRICE_KEYS = ("dealt_avg_price", "avg_price", "avg_fill_price", "dealt_price")
TEXT_KEYS = ("remark", "text", "note", "order_remark")


# Sim-only enum: https://open.moomoo.com/api/sim-trade/order-list#response-fields
SIM_STATUS_MAP = {
    "1": "WAITING_SUBMIT",
    "2": "SUBMITTED",
    "3": "FILLED_PART",
    "4": "FILLED_ALL",
    "5": "CANCELLED_ALL",
    "6": "FAILED",
    "7": "CANCELLED_PART",
}
STATUS_MAP = {
    "UNSUBMITTED": "UNSUBMITTED",
    "WAITING_SUBMIT": "WAITING_SUBMIT",
    "SUBMITTING": "SUBMITTING",
    "SUBMITTED": "SUBMITTED",
    "FILLED_PART": "FILLED_PART",
    "FILLED_ALL": "FILLED_ALL",
    "FILLED": "FILLED_ALL",
    "CANCELLING_PART": "CANCELLING_PART",
    "CANCELLING_ALL": "CANCELLING_ALL",
    "CANCELLED_PART": "CANCELLED_PART",
    "CANCELLED_ALL": "CANCELLED_ALL",
    "CANCELLED": "CANCELLED_ALL",
    "CANCELED": "CANCELLED_ALL",
    "FAILED": "FAILED",
    "SUBMIT_FAILED": "FAILED",
    "REJECTED": "FAILED",
    "DISABLED": "FAILED",
    "DELETED": "DELETED",
}


def order_rows(doc: dict | list) -> list[dict]:
    data = doc.get("data", doc) if isinstance(doc, dict) else doc
    if isinstance(data, dict):
        for key in LISTS:
            if key in data:
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError("missing: invalid order list")
    return data


def normalize_status(raw) -> str:
    key = str(raw) if type(raw) is int else raw.strip().upper() if isinstance(raw, str) else None
    if key in SIM_STATUS_MAP:
        return SIM_STATUS_MAP[key]
    if key in STATUS_MAP:
        return STATUS_MAP[key]
    raise ValueError("missing: unknown, missing or invalid broker status; documented status mapping required")


def _field(row: dict, keys: tuple[str, ...]):
    # A present but invalid primary field must not fall back to a usable alias.
    return next((row[key] for key in keys if key in row), None)


def _number(raw, field: str) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        raise ValueError(f"missing: invalid {field}")
    try:
        value = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError(f"missing: invalid {field}") from exc
    if not value.is_finite() or value < 0:
        raise ValueError(f"missing: invalid {field}")
    return value


def _quantity(raw, field: str) -> int:
    value = _number(raw, field)
    if value != value.to_integral_value():
        raise ValueError(f"missing: {field} must be a whole quantity")
    return int(value)


def _order_id(raw) -> str:
    # Never round/coerce a floating-point broker identifier.
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if type(raw) is int and raw > 0:
        return str(raw)
    raise ValueError("missing: invalid order_id")


def _fill_price(raw, filled: int) -> float | None:
    if raw is None and filled == 0:
        return None
    value = _number(raw, "avg_fill_price")
    if value == 0 and filled == 0:
        return None  # An unfilled order has no execution price.
    price = float(value)
    if not math.isfinite(price) or price <= 0:
        raise ValueError("missing: invalid avg_fill_price")
    return price


def match_reports(rows: list[dict], approval_ids: list[str]) -> tuple[dict, list[str]]:
    reports, by_id = {}, {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("missing: invalid order row")
        text = " ".join(str(row.get(k) or "") for k in TEXT_KEYS)
        matches = [aid for aid in approval_ids if aid and aid in text]
        if len(matches) > 1 or any(aid in by_id for aid in matches):
            raise ValueError("missing: ambiguous approval match in order list")
        if matches:
            by_id[matches[0]] = row
    missing = []
    for aid in approval_ids:
        row = by_id.get(aid)
        if row is None:
            missing.append(aid)
            continue
        raw_status = _field(row, STATUS_KEYS)
        status = normalize_status(raw_status)
        order_id = _order_id(_field(row, ID_KEYS))
        filled = _quantity(_field(row, FILLED_KEYS), "filled_qty")
        if any(key in row for key in QTY_KEYS):
            quantity = _quantity(_field(row, QTY_KEYS), "order_qty")
            if filled > quantity:
                raise ValueError("missing: filled_qty exceeds order_qty")
        price = _fill_price(_field(row, PRICE_KEYS), filled)
        reports[aid] = {"order_id": order_id, "status": status, "raw_status": raw_status,
                        "filled_qty": filled, "avg_fill_price": price}
    return reports, missing


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--orders", required=True, help="saved sim order list JSON")
    a = p.parse_args(argv)
    try:
        config = load_config()
        approved = read_json(STATE_DIR / "approved_orders.json", default={})
        if not isinstance(approved, dict) or not isinstance(approved.get("tickets", []), list):
            raise ValueError("invalid approved tickets")
        ids = []
        for ticket in approved.get("tickets", []):
            if (not isinstance(ticket, dict) or not isinstance(ticket.get("approval_id"), str)
                    or not ticket["approval_id"].strip()):
                raise ValueError("invalid approval_id")
            ids.append(ticket["approval_id"])
        if not ids:
            raise ValueError("no approved tickets to reconcile this run")
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate approval_id")
        doc = json.loads(Path(a.orders).read_text(encoding="utf-8"))
        reports, missing = match_reports(order_rows(doc), ids)
        if missing:
            raise ValueError(f"order reports for {', '.join(missing)}")
        existing = read_json(STATE_DIR / "order_reports.json", default={})
        if not isinstance(existing, dict) or not isinstance(existing.get("reports", {}), dict):
            raise ValueError("invalid existing order reports")
        merged = {**existing.get("reports", {}), **reports}
        # Refusal must not publish a subset that a later run could reconcile or cancel.
        write_json(STATE_DIR / "order_reports.json", {"reports": merged})
    except (OSError, ValueError) as exc:
        print(f"missing: order reports refused ({exc}); stop before reconciliation")
        return 1
    print(json.dumps({"account": config.account_id, "matched": len(reports), "missing": [],
                      "fetched_at": utc_now().isoformat(timespec="seconds")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
