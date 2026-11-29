"""Turn the trader's saved Moomoo sim-account output into the broker snapshots run_cycle requires.

  .venv/Scripts/python.exe scripts/broker_snapshot.py --run us_open \\
      --cash state/raw_cash.json --positions state/raw_positions.json

The raw files are the exact JSON the Moomoo connector returned. Only the competition paper
account is accepted; any other account is refused before anything is written.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

from desk_common import STATE_DIR, MissingData, utc_now
from load_config import load_config
from local_ops import session_day_for

FORBIDDEN = {"9900002", "9900003", "9900004"}
ACC_KEYS = ("acc_id", "trd_acc_id", "accid", "account_id")
POSITION_LISTS = ("position_list", "positions", "stock_list")
CODE_KEYS = ("code", "stock_code", "symbol", "ticker")
QTY_KEYS = ("qty", "quantity", "shares", "holding_qty")


def _find_acc(doc: dict) -> str | None:
    for key in ACC_KEYS:
        if doc.get(key) not in (None, ""):
            return str(doc[key])
    data = doc.get("data")
    for item in (data if isinstance(data, list) else [data]):
        if isinstance(item, dict):
            for key in ACC_KEYS:
                if item.get(key) not in (None, ""):
                    return str(item[key])
    return None


def _rows(doc: dict) -> list[dict]:
    data = doc.get("data", doc)
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("cash_info_list", "cash_list", "funds", *POSITION_LISTS):
            if isinstance(data.get(key), list):
                return [r for r in data[key] if isinstance(r, dict)]
        return [data]
    return []


def _amount(value, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise MissingData(f"broker {label}: missing numeric amount") from None
    if isinstance(value, bool) or not math.isfinite(number):
        raise MissingData(f"broker {label}: invalid numeric amount")
    return number


def _success(doc: dict) -> None:
    if (not isinstance(doc, dict) or type(doc.get("ret_code")) is not int
            or doc["ret_code"] != 0 or doc.get("error")):
        raise MissingData("broker read-only query failed; refresh required")


def normalize_cash(doc: dict) -> dict:
    rows = [r for r in _rows(doc) if "total_asset" in r and ("cash" in r or "balance" in r)
            and str(r.get("currency", "USD")).upper() == "USD"]
    if len(rows) != 1:
        raise MissingData("cash snapshot: missing unique USD total_asset/cash fields")
    row = rows[0]
    return {"total_asset": _amount(row["total_asset"], "total_asset"),
            "cash": _amount(row.get("cash", row.get("balance")), "cash")}


def normalize_positions(doc: dict) -> dict:
    data = doc.get("data", doc)
    rows = data if isinstance(data, list) else None
    if isinstance(data, dict):
        rows = next((data[k] for k in POSITION_LISTS if isinstance(data.get(k), list)), None)
        if rows is None and isinstance(data.get("positions"), dict):
            rows = [{"symbol": k, "qty": v} for k, v in data["positions"].items()]
    if rows is None:
        raise MissingData("positions snapshot: missing explicit position list")
    out, seen = {}, set()
    for row in rows:
        if not isinstance(row, dict) or row.get("market", 100) != 100:
            raise MissingData("positions snapshot: invalid US position row")
        code = next((row.get(k) for k in CODE_KEYS if row.get(k)), None)
        qty = _amount(next((row[k] for k in QTY_KEYS if k in row), None), "position quantity")
        if not isinstance(code, str) or not code.strip() or qty < 0 or not qty.is_integer():
            raise MissingData("positions snapshot: missing symbol or whole long quantity")
        ticker = code.removeprefix("US.").upper()
        if not ticker.strip() or code.startswith(("HK.", "SG.")) or ticker in seen:
            raise MissingData("positions snapshot: non-US or duplicate symbol")
        seen.add(ticker)
        if qty:
            out[ticker] = int(qty)
    return out


def check_account(acc: str | None, config) -> str:
    if not acc:
        raise MissingData("account id missing from the connector output")
    if acc in FORBIDDEN:
        raise MissingData(f"account {acc} is not the competition account; refusing")
    if not config.account_confirmed:
        raise MissingData("accounts.competition_account_id is unconfirmed; refusing")
    if acc != config.account_id:
        raise MissingData(f"account {acc} is not the competition account {config.account_id}")
    return acc


def build(cash_doc: dict, positions_doc: dict, run: str, now: datetime, config) -> tuple[dict, dict]:
    acc = _find_acc(cash_doc) or _find_acc(positions_doc)
    check_account(acc, config)
    for doc in (cash_doc, positions_doc):
        if "ret_code" in doc or doc.get("error"):
            _success(doc)
        for row in (doc, doc.get("data"), *_rows(doc)):
            if isinstance(row, dict):
                for name in ACC_KEYS:
                    if name in row:
                        check_account(str(row[name]), config)
    key = f"{session_day_for(run, now).isoformat()}:{run}"
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    cash = normalize_cash(cash_doc)
    positions = normalize_positions(positions_doc)
    cash_doc = {"acc_id": acc, **cash, "fetched_at": stamp, "run_key": key}
    pos_doc = {"acc_id": acc, "positions": positions, "fetched_at": stamp, "run_key": key}
    return cash_doc, pos_doc


def query_retry(config, attempt: int) -> dict:
    policy = config.strategy["data"]["retry"]
    if type(attempt) is not int or not 1 <= attempt <= policy["max_attempts"]:
        raise MissingData("broker refresh: invalid query attempt")
    retry = attempt < policy["max_attempts"]
    delays = policy["backoff_seconds"]
    return {"attempt": attempt, "max_attempts": policy["max_attempts"], "retry": retry,
            "delay_seconds": delays[min(attempt - 1, len(delays) - 1)] if retry else None,
            "error": None if retry else "missing: broker refresh exhausted; no old snapshot fallback"}


def _fresh_stamp(value, now: datetime, config) -> datetime:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise MissingData("broker refresh: missing observation time") from None
    if stamp.tzinfo is None or now.tzinfo is None:
        raise MissingData("broker refresh: observation time needs a timezone")
    if not 0 <= (now - stamp).total_seconds() <= config.strategy["data"]["max_quote_age_min"] * 60:
        raise MissingData("broker refresh: stale or future observation; no old snapshot fallback")
    return stamp


def build_capture(capture: dict, run: str, now: datetime, config) -> tuple[dict, dict]:
    from order_completion import ACCOUNT_TITLE
    from order_executor import US_ACCOUNT_MARKET

    key = f"{session_day_for(run, now).isoformat()}:{run}"
    if not isinstance(capture, dict) or capture.get("run_key") != key:
        raise MissingData(f"broker refresh: missing capture for {key}")
    stamp = _fresh_stamp(capture.get("fetched_at"), now, config)
    account = capture.get("account") or {}
    acc = check_account(str(account.get("account_id", "")), config)
    if (account.get("account_title") != ACCOUNT_TITLE or account.get("account_type") != 2
            or account.get("market_id") != US_ACCOUNT_MARKET):
        raise MissingData("broker refresh: competition paper account identity is not confirmed")
    if (capture.get("cash_query") != {"acc_id": acc}
            or capture.get("positions_query") != {"acc_id": acc, "market": US_ACCOUNT_MARKET}):
        raise MissingData("broker refresh: query arguments do not match the competition paper account")
    cash, positions = capture.get("cash"), capture.get("positions")
    _success(cash)
    _success(positions)
    for response in (cash, positions):
        for row in (response, response.get("data"), *_rows(response)):
            if isinstance(row, dict):
                for name in ACC_KEYS:
                    if name in row:
                        check_account(str(row[name]), config)
    return build({**cash, "acc_id": acc}, {**positions, "acc_id": acc}, run, stamp, config)


def require_fresh(state: Path, run: str, now: datetime, config, mode: str) -> None:
    from run_lifecycle import _read_record

    try:
        capture = json.loads((state / "broker_refresh.json").read_text(encoding="utf-8"))
        expected = build_capture(capture, run, now, config)
        day = capture["run_key"].split(":")[0]
        started_path = state / "run_records" / day / run / mode / "started.json"
        started = _read_record(started_path, {"session_date": day, "run": run, "mode": mode}, "started")
        if started is not None:
            beginning = datetime.fromisoformat(started["started_at"])
            if _fresh_stamp(capture["fetched_at"], now, config) < beginning:
                raise MissingData("broker refresh predates this run's admission")
        for name, doc in zip(("broker_cash.json", "broker_positions.json"), expected):
            if json.loads((state / name).read_text(encoding="utf-8")) != doc:
                raise MissingData(f"broker refresh: {name} does not match current capture")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise MissingData(f"broker refresh required before validation: {exc}") from None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run", required=True)
    p.add_argument("--cash", help="saved sim_trade_cash_info JSON")
    p.add_argument("--positions", help="saved sim_trade_position_list JSON")
    p.add_argument("--capture", help="run-bound raw broker capture with verified account and query arguments")
    p.add_argument("--retry-attempt", type=int, help="return configured backoff after a failed read-only query")
    p.add_argument("--now", default=None)
    a = p.parse_args(argv)
    now = datetime.fromisoformat(a.now) if a.now else utc_now()
    if now.tzinfo is None:
        p.error("--now needs a timezone offset")
    config = load_config()
    try:
        if a.retry_attempt is not None:
            decision = query_retry(config, a.retry_attempt)
            print(json.dumps(decision))
            return 0 if decision["retry"] else 1
        capture = None
        if a.capture:
            capture = json.loads(Path(a.capture).read_text(encoding="utf-8"))
            cash_out, pos_out = build_capture(capture, a.run, now, config)
        else:
            if a.run == "pre_market":
                raise MissingData("pre_market requires --capture from fresh read-only queries; no old snapshot fallback")
            if not a.cash or not a.positions:
                raise MissingData("cash and positions inputs required")
            cash_doc = json.loads(Path(a.cash).read_text(encoding="utf-8"))
            positions_doc = json.loads(Path(a.positions).read_text(encoding="utf-8"))
            cash_out, pos_out = build(cash_doc, positions_doc, a.run, now, config)
        from automation_run import atomic_json
        atomic_json(STATE_DIR / "broker_cash.json", cash_out)
        atomic_json(STATE_DIR / "broker_positions.json", pos_out)
        if capture is not None:
            atomic_json(STATE_DIR / "broker_refresh.json", capture)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, MissingData) as exc:
        print(f"missing: {exc}")
        return 1
    print(json.dumps({"acc_id": cash_out["acc_id"], "run_key": cash_out["run_key"],
                      "total_asset": cash_out["total_asset"], "cash": cash_out["cash"],
                      "positions": len(pos_out["positions"])}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
