"""Daily net-liquidation-value log and the organisers' close-to-close Sharpe.

A session's closing NLV comes from broker funds only: a saved funds reply captured at or
after that session's close. A capture without a recorded time is used only when the saved
positions reply is empty and no fill happened that session (then NLV is cash, and cash only
moves on fills). Before any broker evidence, a session is recorded at the configured
starting equity only when the fills journal is empty through that session. Anything else
is "missing" -- never estimated. `state/nlv.json` is the file the dashboard reads.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import trade_journal
from desk_common import (DATA_DIR, LOGS_DIR, ROOT, STATE_DIR, is_trading_day, parse_now, read_json,
                         session_close, session_date, ts_sgt, utc_now, write_json)
from load_config import RISK_PATH, STRATEGY_PATH, load_config

TRADING_DAYS = 252


def reply_value(doc) -> float | None:
    """total_asset from a saved funds reply, as a number; None when absent or unparseable."""
    nodes = (doc.get("data") if isinstance(doc, dict) else None, doc)
    for node in nodes:
        if not isinstance(node, dict) or "total_asset" not in node:
            continue
        value = node["total_asset"]
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                return None
    return None


def _stamp(text) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _when(folder: Path) -> datetime | None:
    for name in ("work_started.json", "started.json", "completed.json"):
        path = folder / name
        if not path.exists():
            continue
        doc = read_json(path)
        for key in ("actual_sgt", "started_at", "finished_at"):
            stamp = _stamp(doc.get(key))
            if stamp is not None:
                return stamp
    return None


def _evidence(path: Path) -> str:
    try:
        return Path(path).relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def run_record_captures(state: Path, session: date) -> list[dict]:
    """Funds replies saved by this session's relay runs, each with the run's start time."""
    out = []
    for folder in sorted((Path(state) / "run_records" / session.isoformat()).glob("*/*")):
        for path in sorted(folder.glob("cash-*.json")):
            value = reply_value(read_json(path))
            if value is None:
                continue
            out.append({"nlv": value, "at": _when(folder), "evidence": _evidence(path),
                        "run": folder.parent.name})
    return out


def equity_captures(logs: Path, session: date) -> list[dict]:
    """Equity journal rows for one session that came from broker funds."""
    out = []
    for row in trade_journal.read_equity(Path(logs)):
        if row.get("session_date") != session.isoformat() or row.get("source") != "broker":
            continue
        at = _stamp(row.get("ts_sgt"))
        try:
            value = float(row.get("equity"))
        except (TypeError, ValueError):
            continue
        out.append({"nlv": value, "at": at, "evidence": f"logs/equity/{session.isoformat()}.csv"})
    return out


def state_capture(state: Path, session: date) -> dict | None:
    path = Path(state) / "broker_cash.json"
    if not path.exists():
        return None
    doc = read_json(path)
    if str(doc.get("run_key") or "").split(":", 1)[0] != session.isoformat():
        return None
    value = reply_value(doc)
    if value is None:
        return None
    return {"nlv": value, "at": _stamp(doc.get("fetched_at")), "evidence": _evidence(path)}


def raw_capture(raw_root: Path, session: date) -> dict | None:
    for path in sorted((Path(raw_root) / session.isoformat()).glob("broker_cash*.json")):
        value = reply_value(read_json(path))
        if value is not None:
            return {"nlv": value, "at": None, "evidence": _evidence(path)}
    return None


def positions_empty(raw_root: Path, session: date) -> bool:
    path = Path(raw_root) / session.isoformat() / "broker_positions.json"
    if not path.exists():
        return False
    rows = (read_json(path).get("data") or {}).get("positions")
    return isinstance(rows, list) and not rows


def fills_through(logs: Path, day: date) -> list[dict]:
    out = []
    for row in trade_journal.read_fills(Path(logs)):
        try:
            when = date.fromisoformat(row.get("session_date"))
        except (TypeError, ValueError):
            continue
        if when <= day:
            out.append(row)
    return out


def close_row(config, state: Path, logs: Path, raw_root: Path, day: date) -> dict:
    """One session's closing NLV and exactly where it came from."""
    starting = config.strategy["accounts"]["starting_equity_usd"]
    close = session_close(day, config.strategy)
    timed = sorted((c for c in run_record_captures(state, day) + equity_captures(logs, day)
                    if c["at"] is not None and c["at"] >= close), key=lambda c: c["at"])
    if timed:
        best = timed[0]
        return {"session_date": day.isoformat(), "nlv": best["nlv"], "status": "broker_close",
                "after_close": True, "captured_sgt": ts_sgt(best["at"]),
                "evidence": [best["evidence"]]}
    for capture in (state_capture(state, day), raw_capture(raw_root, day)):
        if capture is None:
            continue
        after_close = capture["at"] is not None and capture["at"] >= close
        if not after_close and not (positions_empty(raw_root, day) and not fills_through(logs, day)):
            continue
        row = {"session_date": day.isoformat(), "nlv": capture["nlv"],
               "status": "broker_close" if after_close else "broker_cash_only",
               "after_close": True if after_close else None,
               "captured_sgt": ts_sgt(capture["at"]) if capture["at"] else None,
               "evidence": [capture["evidence"]]}
        if not after_close:
            row["note"] = "capture time not recorded; no positions and no fills that session"
        return row
    if not fills_through(logs, day):
        return {"session_date": day.isoformat(), "nlv": float(starting), "status": "starting_equity_flat",
                "after_close": None, "captured_sgt": None,
                "evidence": ["config/strategy.yaml", "logs/fills"],
                "note": "no fills on or before this session; configured starting equity"}
    return {"session_date": day.isoformat(), "nlv": None, "status": "missing",
            "after_close": None, "captured_sgt": None, "evidence": []}


def window_sessions(config, now: datetime) -> list[date]:
    """Trading sessions from calendar.window.start through the last one whose close has passed."""
    window = config.strategy["calendar"]["window"]
    start, end = date.fromisoformat(str(window["start"])), date.fromisoformat(str(window["end"]))
    day = min(session_date(now, config.strategy), end)
    while day >= start and not (is_trading_day(day, config.strategy)
                                and session_close(day, config.strategy) <= now):
        day -= timedelta(days=1)
    out, cursor = [], start
    while cursor <= day:
        if is_trading_day(cursor, config.strategy):
            out.append(cursor)
        cursor += timedelta(days=1)
    return out


def close_to_close(sessions: list[dict]) -> list[dict]:
    """Daily NLV returns between consecutive sessions; a gap never skips over a missing close."""
    out, prior = [], None
    for row in sessions:
        if prior is not None and prior["nlv"] is not None and row["nlv"] is not None:
            out.append({"session_date": row["session_date"],
                        "return": row["nlv"] / prior["nlv"] - 1 if prior["nlv"] else None})
        prior = row
    return [r for r in out if r["return"] is not None]


def sharpe_stats(returns: list[dict]) -> dict:
    """Daily mean and n-1 standard deviation of NLV returns, plus mean/sd*sqrt(252)."""
    values = [r["return"] for r in returns]
    out = {"n": len(values), "periods_per_year": TRADING_DAYS, "risk_free_rate": 0.0, "sd_ddof": 1,
           "mean": "missing", "sd": "missing", "sharpe_daily": "missing", "sharpe_annualised": "missing",
           "method": "daily close-to-close NLV simple returns; annualised = mean/sd*sqrt(252)"}
    if len(values) >= 2:
        mean = sum(values) / len(values)
        sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))
        out.update(mean=mean, sd=sd)
        if sd > 0:
            out["sharpe_daily"] = mean / sd
            out["sharpe_annualised"] = mean / sd * math.sqrt(TRADING_DAYS)
    return out


def build(config, state: Path, logs: Path, raw_root: Path, now: datetime) -> dict:
    sessions = [close_row(config, state, logs, raw_root, day) for day in window_sessions(config, now)]
    returns = close_to_close(sessions)
    return {"as_of": ts_sgt(now), "currency": "USD",
            "window": {key: str(value) for key, value in config.strategy["calendar"]["window"].items()},
            "sessions": sessions, "returns": returns, "sharpe": sharpe_stats(returns),
            "missing": [row["session_date"] for row in sessions if row["nlv"] is None]}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--state-dir", default=str(STATE_DIR))
    p.add_argument("--logs-dir", default=str(LOGS_DIR))
    p.add_argument("--raw-dir", default=str(DATA_DIR / "raw"))
    p.add_argument("--out", default=None, help="default <state-dir>/nlv.json")
    p.add_argument("--no-write", action="store_true")
    p.add_argument("--now", default=None)
    args = p.parse_args(argv)
    config = load_config(args.strategy, args.risk)
    state = Path(args.state_dir)
    doc = build(config, state, Path(args.logs_dir), Path(args.raw_dir), parse_now(args.now))
    if not args.no_write:
        write_json(Path(args.out) if args.out else state / "nlv.json", doc)
    print(json.dumps(doc, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
