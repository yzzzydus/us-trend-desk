"""Tracking-site snapshot: one read-only JSON built after every scheduled run.

`build` is pure apart from reading state, logs and the quote cache. `build_and_write`
writes exactly two paths: site/snapshot.json (atomic) and a line in logs/publish/build.log.
No account number, ticket, token or webhook URL enters the snapshot.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from desk_common import (DATA_DIR, LOGS_DIR, RUNTIME_ROOT, SGT, STATE_DIR, MissingData, append_text,
                         is_trading_day, market_tz, read_json, session_date, ticker_group, ts_sgt,
                         utc_now, write_json, write_text)
from load_config import RISK_PATH, ROOT, STRATEGY_PATH, load_config
from local_ops import RUN_ORDER, expected_time, load_schedule, mode_for
from market_data import quote_ages
from run_lifecycle import missed
from signal_engine import (below_both_rule, load_catalysts, load_skeptic_votes, parse_params, regime,
                           score_all, screen_entries)
from trade_journal import daily_closes, read_equity, read_fills
import tracking_metrics as tm

TRACKING_PATH = ROOT / "config" / "tracking.yaml"
SITE_DIR = RUNTIME_ROOT / "site"
SCHEMA = "desk-snapshot/3"
RUN_TEXT = {
    "pre_market": "Research · news and a second opinion",
    "us_open": "Market open · buys only if every check passes",
    "us_mid": "Midday check · stop moves and exits",
    "us_close": "Before close · exits",
    "daily_review": "Daily review · grades the day",
}
SIGNALS = (("trend", "trend"), ("macd", "MACD"), ("rsi", "RSI"),
           ("relative_strength", "relative strength"), ("volume", "volume"))


def load_tracking(path: Path = TRACKING_PATH) -> dict:
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    required = {"site": ("title", "market", "currency", "benchmark", "timezone"),
                "risk_report": ("confidence", "periods_per_year", "min_returns_var",
                                "min_sharpe_returns", "final_sharpe_after_close",
                                "min_beta_returns", "beta_full_returns"),
                "shadow": ("macd", "rsi", "bollinger", "adx", "rs_windows")}
    for section, keys in required.items():
        if not isinstance(doc, dict) or not isinstance(doc.get(section), dict):
            raise ValueError(f"config/tracking.yaml: missing {section}")
        for key in keys:
            if key not in doc[section]:
                raise ValueError(f"config/tracking.yaml: missing {section}.{key}")
    return doc


def _bars(state_dir: Path, tickers: list[str]) -> dict[str, list[dict]]:
    out = {}
    for ticker in tickers:
        path = state_dir / "market_data" / "bars" / f"{ticker}.json"
        try:
            doc = read_json(path, default={})
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("bars"), list):
            out[ticker] = doc["bars"]
    return out


def _settled(state_dir: Path, ticker: str) -> list[dict]:
    """Settled daily bars saved from a read-only Moomoo kline fetch, oldest first."""
    doc = read_json(Path(state_dir) / "market_data" / "settled" / f"{ticker}.json", default={})
    bars = doc.get("bars") if isinstance(doc, dict) else None
    if not isinstance(bars, list):
        return []
    return sorted((b for b in bars if isinstance(b, dict) and isinstance(b.get("date"), str)
                   and isinstance(b.get("close"), (int, float))), key=lambda b: b["date"])


def _with_settled(cached: list[dict], overlay: list[dict]) -> list[dict]:
    """Display-only merge: overlay bars newer than the cache's last bar. Cache is never written."""
    if not overlay:
        return cached
    last = cached[-1]["date"] if cached else ""
    return sorted(cached + [b for b in overlay if b["date"] > last], key=lambda b: b["date"])


def _quotes(data_dir: Path) -> dict[str, dict]:
    return read_json(data_dir / "cache" / "quotes.json", default={"quotes": {}}).get("quotes", {})


def _account(logs_dir: Path, start_equity: float) -> tuple[dict, dict]:
    rows = sorted(read_equity(logs_dir), key=lambda r: (r["session_date"], r.get("ts_sgt") or ""))
    closes = daily_closes(logs_dir)
    m = tm.max_drawdown([start_equity] + [v for _, v in closes])
    if not rows:
        return ({"status": "missing", "reason": "no equity rows"}, {"max_dd_pct": m, "sessions": 0})
    last = rows[-1]
    equity = float(last["equity"])
    total = equity - start_equity
    day_pnl = equity - closes[-2][1] if len(closes) >= 2 else "missing"
    account = {
        "status": "ok", "as_of_session": last["session_date"], "source": last.get("source"),
        "total_value": equity, "start_equity": start_equity,
        "total_pnl_usd": total, "total_pnl_pct": total / start_equity * 100,
        "day_pnl_usd": day_pnl,
        "day_pnl_pct": day_pnl / closes[-2][1] * 100 if day_pnl != "missing" and closes[-2][1] else "missing",
        "cash": float(last["cash"]) if last.get("cash") not in (None, "") else "missing",
        "drawdown_pct": float(last["dd_pct"]) if last.get("dd_pct") not in (None, "") else "missing",
    }
    return account, {"max_dd_pct": m, "sessions": len(closes)}


def _benchmark(strategy: dict, tracking: dict, bars: dict[str, list[dict]], closes: list[tuple[str, float]],
               start_equity: float, regime_doc: dict | None) -> dict:
    window = strategy["calendar"]["window"]
    start = date.fromisoformat(str(window["start"]))
    bench = tracking["site"]["benchmark"]
    spy = {b["date"]: b["close"] for b in bars.get(bench, [])}
    base = spy.get(start.isoformat())
    if base is None:
        return {"status": "missing", "reason": f"no {bench} close on {start.isoformat()}"}
    points = [{"date": start.isoformat(), "desk": 100.0, "benchmark": 100.0}]
    for day, equity in closes:
        if date.fromisoformat(day) <= start:
            continue
        if day not in spy:
            continue
        points.append({"date": day, "desk": equity / start_equity * 100,
                       "benchmark": spy[day] / base * 100})
    out = {"status": "ok", "benchmark": bench, "window_start": start.isoformat(), "points": points,
           "regime": regime_doc if regime_doc else "missing"}
    if len(points) > 1:
        vals = [p["desk"] - 100 for p in points] + [p["benchmark"] - 100 for p in points]
        lo, hi = min(vals), max(vals)
        floor_lo, ceil_hi = math.floor(lo / 3.0) * 3.0, math.ceil(hi / 3.0) * 3.0
        ticks, v = [], ceil_hi
        while v >= floor_lo:
            ticks.append(v)
            v -= 3.0
        out["change_pct"] = points[-1]["benchmark"] - 100
        out["axis"] = {"min": floor_lo, "max": ceil_hi, "ticks": ticks}
    else:
        out["change_pct"] = "missing"
    if regime_doc:
        close = regime_doc["close"]
        leave = min(regime_doc["ma_fast"], regime_doc["ma_slow"])
        above_both = max(regime_doc["ma_fast"], regime_doc["ma_slow"])
        out["levels"] = {"leave_below_both_close_above": leave,
                         "leave_below_both_distance_pct": (leave / close - 1) * 100,
                         "above_both_close_above": above_both,
                         "above_both_distance_pct": (above_both / close - 1) * 100}
    return out


def _beta_pairs(sessions: list[dict], spy_bars: list[dict]) -> tuple[list[float], list[float]]:
    """Paired daily percentage returns: desk NLV vs benchmark close, only where both dates exist."""
    closes = {b["date"]: float(b["close"]) for b in spy_bars
              if isinstance(b.get("date"), str) and isinstance(b.get("close"), (int, float))}
    desk, bench = [], []
    for prior, row in zip(sessions, sessions[1:]):
        prev_day, day = str(prior.get("session_date") or ""), str(row.get("session_date") or "")
        pv, v = prior.get("nlv"), row.get("nlv")
        if not (isinstance(pv, (int, float)) and isinstance(v, (int, float)) and pv):
            continue
        if prev_day not in closes or day not in closes or not closes[prev_day]:
            continue
        desk.append((v / pv - 1) * 100)
        bench.append((closes[day] / closes[prev_day] - 1) * 100)
    return desk, bench


def _final_session_closed(sessions: list[dict], final_day: str | None) -> bool:
    """True once a session on or after calendar.final_day was recorded after the close."""
    if not final_day:
        return False
    for row in sessions:
        day = str(row.get("session_date") or "")
        if day >= str(final_day) and (row.get("after_close") is True
                                      or row.get("status") == "broker_close"):
            return True
    return False


def _risk(tracking: dict, state_dir: Path, acc: dict, *, spy_bars: list[dict] | None = None,
          final_day: str | None = None) -> dict:
    settings = tracking["risk_report"]
    nlv = read_json(state_dir / "nlv.json", default={}) or {}
    sessions = nlv.get("sessions") or []
    values = [float(s["nlv"]) for s in sessions if isinstance(s.get("nlv"), (int, float))]
    rets = tm.returns_pct(values)
    n = len(values)
    gate = int(settings["min_sharpe_returns"])
    organisers = nlv.get("sharpe") or {}
    sharpe = dict(organisers) if organisers else {"status": "missing"}
    if not organisers:
        sharpe = tm.sharpe(rets, settings["periods_per_year"])
    final_mode = bool(settings["final_sharpe_after_close"]) and _final_session_closed(
        sessions, final_day)
    enough = sharpe.get("n", 0) >= gate or final_mode
    sharpe = {**sharpe, "status": "ok" if enough else "insufficient data",
              "min_returns": gate, "final": final_mode,
              "sharpe_daily": sharpe.get("sharpe_daily", "missing"),
              "method": "daily EOD NLV close-to-close; annualised mean/sd*sqrt(periods_per_year)"}
    beta_gate = int(settings["min_beta_returns"])
    desk_pcts, bench_pcts = _beta_pairs(sessions, spy_bars or [])
    beta = tm.beta_split(desk_pcts, bench_pcts) if desk_pcts else {"status": tm.INSUFFICIENT, "n": 0}
    beta = {**beta, "min_returns": beta_gate, "full_returns": int(settings["beta_full_returns"]),
            "status": "ok" if beta.get("status") == "ok" and beta.get("n", 0) >= beta_gate
            else tm.INSUFFICIENT}
    total = acc.get("total_pnl_pct")
    return {
        "max_dd_pct": acc.get("max_dd_pct", "missing"),
        "sharpe": sharpe,
        "beta": beta,
        "sortino": tm.sortino(rets, settings["periods_per_year"]),
        "calmar": tm.calmar(total, acc["max_dd_pct"]) if isinstance(total, float)
        and isinstance(acc.get("max_dd_pct"), float) else "missing",
        "var_es": tm.var_es(rets, settings["confidence"], settings["min_returns_var"]),
        "probabilistic_sharpe": tm.probabilistic_sharpe(rets, settings["periods_per_year"]),
        "sessions": n, "window": nlv.get("window", "missing"),
    }


def _as_float(value) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _as_int(value) -> int | None:
    number = _as_float(value)
    return int(number) if number is not None else None


def _story_id(trade_id, approval_id, order_id) -> str | None:
    for value in (trade_id, approval_id, order_id):
        if value not in (None, ""):
            return str(value)
    return None


def _fills(logs_dir: Path) -> list[dict]:
    out = []
    for row in read_fills(logs_dir):
        qty, price = _as_int(row.get("filled_qty")), _as_float(row.get("fill_price"))
        if qty is None or price is None:
            continue
        out.append({"ts_sgt": row.get("ts_sgt"), "session_date": row.get("session_date"),
                    "ticker": row.get("ticker"), "side": str(row.get("side") or "").upper(), "qty": qty,
                    "price": price, "fee": _as_float(row.get("fee_usd")), "stop": _as_float(row.get("stop")),
                    "pnl_usd": _as_float(row.get("pnl_usd")), "exit_type": row.get("exit_type"),
                    "order_id": row.get("order_id"), "approval_id": row.get("approval_id"),
                    "trade_id": row.get("trade_id"),
                    "test_fire": str(row.get("test_fire")).lower() == "true"})
    out.sort(key=lambda r: (r["ts_sgt"] or "", r["ticker"] or ""), reverse=True)
    return out


def _order_remarks(state_dir: Path) -> dict:
    """Order text for the story panel, read from broker evidence and capture plans only."""
    out: dict[str, str] = {}

    def visit(node) -> None:
        if isinstance(node, dict):
            approval, remark = node.get("approval_id"), node.get("remark")
            if isinstance(approval, str) and isinstance(remark, str):
                out.setdefault(approval, remark)
            order_id, text = node.get("order_id"), node.get("text")
            if order_id not in (None, "") and isinstance(text, str) and (
                    text.startswith("TEST_FIRE ") or text.startswith("US-TREND ")):
                out.setdefault(str(order_id), text)
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(read_json(state_dir / "test_fire_round_trip.json", default={}))
    for path in sorted((Path(state_dir) / "run_records").glob("*/*/*/capture_plan.json")):
        visit(read_json(path, default={}))
    return out


def _orders(fills: list[dict], ledger: dict, remarks: dict) -> list[dict]:
    out = []
    for row in fills:
        if row["test_fire"]:
            continue
        out.append({"ts_sgt": row["ts_sgt"], "session_date": row["session_date"], "ticker": row["ticker"],
                    "side": row["side"], "qty": row["qty"], "price": row["price"], "status": "filled",
                    "order_id": row["order_id"], "approval_id": row["approval_id"],
                    "trade_id": row["trade_id"],
                    "remark": remarks.get(str(row["order_id"])) or remarks.get(str(row["approval_id"])),
                    "story_id": _story_id(row["trade_id"], row["approval_id"], row["order_id"]),
                    "test_fire": row["test_fire"]})
    for order in ledger.get("pending_orders", []):
        approval = order.get("approval_id")
        out.append({"ts_sgt": None, "session_date": order.get("session_date"), "ticker": order["ticker"],
                    "side": order["side"], "qty": _as_int(order.get("shares")),
                    "price": _as_float(order.get("limit_price")), "status": "working", "order_id": None,
                    "approval_id": approval, "trade_id": None,
                    "remark": remarks.get(str(approval)),
                    "story_id": "pending:" + str(approval) if approval else None,
                    "test_fire": bool(order.get("test_fire"))})
    out.sort(key=lambda r: (r["ts_sgt"] or "", r["ticker"] or ""), reverse=True)
    return out[:50]


def _exit_reason(exit_type) -> str:
    if exit_type == "supervised_close":
        return "Closed by the owner-approved supervised test."
    if exit_type:
        return "Exit rule recorded: " + str(exit_type).replace("_", " ") + "."
    return "No exit recorded."


def _trade_stories(ledger: dict, fills: list[dict], state_dir: Path, equity: float | None) -> list[dict]:
    catalyst_cache: dict = {}
    skeptic_cache: dict = {}

    def catalyst_for(ticker: str, day) -> dict | None:
        if not day:
            return None
        if day not in catalyst_cache:
            try:
                catalyst_cache[day] = load_catalysts(state_dir / "catalysts.json", date.fromisoformat(day)) or {}
            except (OSError, ValueError):
                catalyst_cache[day] = {}
        return catalyst_cache[day].get(ticker)

    def skeptic_for(ticker: str, day) -> dict | None:
        if not day:
            return None
        if day not in skeptic_cache:
            try:
                skeptic_cache[day] = load_skeptic_votes(state_dir / "skeptic.json", date.fromisoformat(day)).votes
            except (OSError, ValueError):
                skeptic_cache[day] = {}
        return skeptic_cache[day].get(ticker)

    def market_view(ticker: str, day, test_fire: bool) -> tuple[dict, dict]:
        if test_fire:
            skipped = {"status": "skipped", "reason": "Skipped for the supervised test."}
            return skipped, dict(skipped)
        cat = catalyst_for(ticker, day)
        scout = ({"status": "ok", "score": cat.get("score"), "label": cat.get("label"),
                  "note": cat.get("reason"), "as_of": cat.get("as_of")} if cat
                 else {"status": "missing", "reason": "No Scout note recorded for that session."})
        vote = skeptic_for(ticker, day)
        skeptic = ({"status": "ok", "vote": vote.get("vote"), "reason": vote.get("reason")} if vote
                   else {"status": "missing", "reason": "No Skeptic vote recorded for that session."})
        return scout, skeptic

    def risk_of(entry, stop, shares, initial_risk) -> dict:
        risk_ps = entry - stop if entry is not None and stop is not None and entry > stop else None
        risk_usd = initial_risk if initial_risk is not None else (
            risk_ps * shares if risk_ps is not None and shares is not None else None)
        return {"entry": entry, "stop": stop, "shares": shares, "risk_per_share": risk_ps,
                "risk_usd": risk_usd,
                "risk_pct": risk_usd / equity * 100 if risk_usd is not None and equity else None,
                "equity": equity}

    def order_rows(rows: list[dict], remarks: dict) -> list[dict]:
        return [{"side": f["side"], "qty": f["qty"], "price": f["price"], "fee": f["fee"],
                 "order_id": f["order_id"], "approval_id": f["approval_id"],
                 "remark": remarks.get(str(f["order_id"])) or remarks.get(str(f["approval_id"])),
                 "ts_sgt": f["ts_sgt"], "test_fire": f["test_fire"]} for f in rows]

    remarks = _order_remarks(state_dir)
    by_trade: dict[str, list[dict]] = {}
    for fill in fills:
        sid = _story_id(fill["trade_id"], fill["approval_id"], fill["order_id"])
        if sid:
            by_trade.setdefault(sid, []).append(fill)

    stories = []
    for trade in ledger.get("closed_trades", []):
        sid = _story_id(trade.get("trade_id"), None, None)
        if not sid:
            continue
        ticker = trade.get("ticker")
        test_fire = bool(trade.get("test_fire"))
        day = trade.get("entry_date")
        rows = by_trade.get(sid, [])
        buy = next((f for f in rows if f["side"] == "BUY"), None)
        scout, skeptic = market_view(ticker, day, test_fire)
        entry = _as_float(trade.get("entry_price")) or (buy["price"] if buy else None)
        stop = buy["stop"] if buy else None
        shares = _as_int(trade.get("shares"))
        exit_type = trade.get("exit_type")
        stories.append({
            "id": sid, "kind": "closed", "ticker": ticker, "test_fire": test_fire,
            "shares": shares, "entry_date": trade.get("entry_date"),
            "exit_date": trade.get("exit_date"), "entry": entry,
            "last_exit": _as_float(trade.get("last_exit_price")),
            "pnl_net": _as_float(trade.get("pnl_net")), "fees": _as_float(trade.get("fees")),
            "r": _as_float(trade.get("r_multiple")),
            "signal": {"status": "ok" if isinstance(trade.get("technical_score"), int) else "missing",
                       "score": trade.get("technical_score"),
                       "components": trade.get("components") or {}, "as_of": trade.get("entry_date")},
            "scout": scout, "skeptic": skeptic,
            "risk": risk_of(entry, stop, shares, _as_float(trade.get("initial_risk_usd"))),
            "orders": order_rows(rows, remarks),
            "exit": {"type": exit_type, "price": _as_float(trade.get("last_exit_price")),
                     "date": trade.get("exit_date"), "reason": _exit_reason(exit_type)},
        })
    for pos in ledger.get("positions", []):
        sid = _story_id(pos.get("trade_id"), None, None) or "pos:" + str(pos.get("ticker"))
        ticker = pos.get("ticker")
        rows = by_trade.get(sid, [])
        scout, skeptic = market_view(ticker, pos.get("entry_date"), bool(pos.get("test_fire")))
        stories.append({
            "id": sid, "kind": "open", "ticker": ticker, "test_fire": bool(pos.get("test_fire")),
            "shares": _as_int(pos.get("shares")), "entry_date": pos.get("entry_date"),
            "exit_date": None, "entry": _as_float(pos.get("entry_price")), "last_exit": None,
            "pnl_net": None, "fees": _as_float(pos.get("entry_fees")), "r": None,
            "signal": {"status": "missing", "reason": "Signal recorded at entry is not in the ledger."},
            "scout": scout, "skeptic": skeptic,
            "risk": risk_of(_as_float(pos.get("entry_price")), _as_float(pos.get("initial_stop")),
                            _as_int(pos.get("shares")), _as_float(pos.get("initial_risk_usd"))),
            "orders": order_rows(rows, remarks),
            "exit": None,
        })
    for order in ledger.get("pending_orders", []):
        approval = order.get("approval_id")
        sid = "pending:" + str(approval) if approval else None
        if not sid:
            continue
        stories.append({
            "id": sid, "kind": "pending", "ticker": order.get("ticker"),
            "test_fire": bool(order.get("test_fire")), "shares": _as_int(order.get("shares")),
            "entry_date": order.get("session_date"), "exit_date": None,
            "entry": _as_float(order.get("limit_price")), "last_exit": None, "pnl_net": None,
            "fees": None, "r": None, "signal": {"status": "missing"},
            "scout": {"status": "missing", "reason": "No Scout note recorded yet."},
            "skeptic": {"status": "missing", "reason": "No Skeptic vote recorded yet."},
            "risk": risk_of(_as_float(order.get("limit_price")), None, _as_int(order.get("shares")), None),
            "orders": [{"side": str(order.get("side") or "").upper(), "qty": _as_int(order.get("shares")),
                        "price": _as_float(order.get("limit_price")), "fee": None, "order_id": None,
                        "approval_id": approval, "remark": remarks.get(str(approval)),
                        "ts_sgt": None, "test_fire": bool(order.get("test_fire"))}],
            "exit": None,
        })
    return stories


def _positions(ledger: dict, quotes: dict[str, dict]) -> list[dict]:
    rows = []
    for p in ledger.get("positions", []):
        if p.get("test_fire"):
            continue
        last = (quotes.get(p["ticker"]) or {}).get("last_price")
        risk = p["entry_price"] - p["initial_stop"]
        rows.append({
            "ticker": p["ticker"], "trade_id": p.get("trade_id"),
            "shares": p["shares"], "entry": p["entry_price"], "stop": p["stop"],
            "entry_date": p.get("entry_date"), "last": last if isinstance(last, (int, float)) else "missing",
            "market_value": last * p["shares"] if isinstance(last, (int, float)) else "missing",
            "unrealised_usd": (last - p["entry_price"]) * p["shares"] if isinstance(last, (int, float)) else "missing",
            "unrealised_pct": (last / p["entry_price"] - 1) * 100 if isinstance(last, (int, float)) else "missing",
            "r": (last - p["entry_price"]) / risk if isinstance(last, (int, float)) and risk > 0 else "missing",
            "test_fire": bool(p.get("test_fire")),
        })
    return rows


def _spark(bars: list[dict]) -> dict:
    rows = [b for b in bars if isinstance(b.get("close"), (int, float))][-20:]
    return {"closes": [b["close"] for b in rows], "dates": [b.get("date") for b in rows],
            "from": rows[0].get("date") if rows else None,
            "to": rows[-1].get("date") if rows else None, "n": len(rows)}


def _num(value, digits: int = 2) -> str:
    return f"{value:,.{digits}f}" if isinstance(value, (int, float)) else "missing"


def _compact(value) -> str:
    if not isinstance(value, (int, float)):
        return "missing"
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= size:
            return f"{value / size:,.1f}{suffix}"
    return f"{value:,.0f}"


def _signed_pct(value) -> str:
    return f"{value:+.2f}%" if isinstance(value, (int, float)) else "missing"


def _trend_text(close, ema_fast, ema_slow, fast: int, slow: int) -> str:
    if not all(isinstance(v, (int, float)) for v in (close, ema_fast, ema_slow)):
        return "Value missing."
    head = f"Close {_num(close)}, EMA{fast} {_num(ema_fast)}, EMA{slow} {_num(ema_slow)}."
    if close > ema_fast and ema_fast > ema_slow:
        return f"{head} Close is above EMA{fast} and EMA{fast} is above EMA{slow}."
    missed = []
    if not close > ema_fast:
        missed.append(f"close is below EMA{fast}")
    if not ema_fast > ema_slow:
        missed.append(f"EMA{fast} is below EMA{slow}")
    rule = f"Needs close above EMA{fast} and EMA{fast} above EMA{slow}"
    return f"{head} {rule} ({' and '.join(missed)})."


def _macd_text(hist, prior) -> str:
    if not all(isinstance(v, (int, float)) for v in (hist, prior)):
        return "Value missing."
    head = f"MACD histogram {_num(hist, 3)}, prior bar {_num(prior, 3)}."
    if hist > 0 and hist > prior:
        return f"{head} Histogram is above 0 and above the prior bar."
    missed = []
    if not hist > 0:
        missed.append("histogram is not above 0")
    if not hist > prior:
        missed.append("histogram is not above the prior bar")
    return f"{head} Needs above 0 and above the prior bar ({' and '.join(missed)})."


def _rsi_text(value, low: float, high: float) -> str:
    if not isinstance(value, (int, float)):
        return "Value missing."
    band = f"{low:g} to {high:g}"
    if low <= value <= high:
        return f"RSI {_num(value)}. In the {band} band, inclusive."
    missed = f"RSI is below {low:g}" if value < low else f"RSI is above {high:g}"
    return f"RSI {_num(value)}. Needs {band} inclusive ({missed})."


def _rs_text(value, benchmark, bench_symbol: str, days: int) -> str:
    if not all(isinstance(v, (int, float)) for v in (value, benchmark)):
        return "Value missing."
    head = f"{days}-day return {_signed_pct(value)} vs {bench_symbol} {_signed_pct(benchmark)}."
    if value > benchmark:
        return f"{head} Above {bench_symbol}'s {days}-day return."
    return (f"{head} Needs to be above {bench_symbol}'s {days}-day return "
            f"({bench_symbol}'s is higher).")


def _volume_text(value, average, days: int) -> str:
    if not all(isinstance(v, (int, float)) for v in (value, average)):
        return "Value missing."
    head = f"Last volume {_compact(value)} vs {days}-day average {_compact(average)}."
    if value > average:
        return f"{head} Last volume is above the {days}-day average."
    return (f"{head} Needs last volume above the {days}-day average "
            "(last volume is below the average).")


def _checks(sig: dict, params) -> dict:
    if not isinstance(sig, dict) or sig.get("score") is None:
        return {"status": "missing", "reason": (sig or {}).get("missing") or "no bars"}
    comps = sig.get("components") or {}
    return {
        "status": "ok", "as_of": sig.get("as_of"),
        "trend": {"pass": bool(comps.get("trend")), "close": sig.get("close"),
                  "ema_fast": sig.get("ema_fast"), "ema_slow": sig.get("ema_slow"),
                  "text": _trend_text(sig.get("close"), sig.get("ema_fast"), sig.get("ema_slow"),
                                      params.ema_fast, params.ema_slow)},
        "macd": {"pass": bool(comps.get("macd")), "hist": sig.get("macd_hist"),
                 "prior": sig.get("macd_hist_prev"),
                 "text": _macd_text(sig.get("macd_hist"), sig.get("macd_hist_prev"))},
        "rsi": {"pass": bool(comps.get("rsi")), "value": sig.get("rsi"),
                "low": params.rsi_lo, "high": params.rsi_hi,
                "text": _rsi_text(sig.get("rsi"), params.rsi_lo, params.rsi_hi)},
        "relative_strength": {"pass": bool(comps.get("relative_strength")), "value": sig.get("ret"),
                              "benchmark": sig.get("bench_ret"),
                              "benchmark_symbol": params.rs_benchmark,
                              "text": _rs_text(sig.get("ret"), sig.get("bench_ret"),
                                               params.rs_benchmark, params.rs_len)},
        "volume": {"pass": bool(comps.get("volume")), "value": sig.get("volume"),
                   "average": sig.get("avg_volume"),
                   "text": _volume_text(sig.get("volume"), sig.get("avg_volume"), params.vol_len)},
    }


def _watch_sort(rows: list[dict], regime_state: str | None) -> None:
    def key(row):
        score = row.get("score") if isinstance(row.get("score"), int) else -1
        allowed = 0 if regime_state == "below_both" and row.get("defensive") else 1
        return (allowed, -score, str(row.get("ticker") or ""))
    rows.sort(key=key)


def _reason_text(row: dict, status: str, defensive: bool, min_score: int,
                 regime_state: str | None = None) -> str:
    rule = row.get("rule_fired")
    comps = row.get("components") if isinstance(row.get("components"), dict) else {}
    off = [label for key, label in SIGNALS if not comps.get(key)]
    if status == "open":
        return "Open position. Managing the exit only."
    if rule == "already_held":
        return "Already held."
    if rule == "order_pending":
        return "Order already working."
    if regime_state == "below_both" and not defensive and status in ("candidate", "waiting", "blocked"):
        return "Blocked: not a defensive fund in a downtrend."
    if status == "candidate":
        return "Qualifies. Waiting for the order run."
    if isinstance(rule, str) and rule.startswith("regime."):
        if defensive:
            return "Defensive, allowed while the market is below its trend."
        if rule == "regime.below_both":
            return "Blocked: not a defensive fund in a downtrend."
        return "Blocked by the market regime."
    if rule == "entry.min_technical_score":
        prefix = "Defensive, allowed. " if defensive else ""
        score = row.get("technical_score")
        if isinstance(score, int) and off:
            need = min_score - score
            names = ", ".join(off[:-1]) + " and " + off[-1] if len(off) > 1 else off[0]
            return f"{prefix}Needs {need} more signal{'s' if need > 1 else ''} from {names}."
        return prefix + f"Below the {min_score}-of-5 bar."
    if rule == "entry.min_catalyst_score":
        return "Blocked by the news check."
    if rule == "entry.max_gap_atr":
        return "Blocked: the opening gap was too wide."
    if isinstance(rule, str) and rule.startswith("skeptic."):
        return "Screened. Waiting on the second opinion."
    if isinstance(rule, str) and (rule.startswith("missing:") or rule.startswith("data.")):
        return "Waiting on data."
    if rule == "calendar.event_blocks":
        return "Blocked: event risk today."
    return "Blocked by a pre-trade check." if rule else ""


def _screen(config, state_dir: Path, data_dir: Path, bars: dict[str, list[dict]], today: date,
            run: str, now: datetime, regime_state: str | None = None) -> tuple[list[dict], dict]:
    strategy = config.strategy
    params = parse_params(strategy, config.risk)
    tickers = list(strategy["universe"])
    signals = score_all(bars, tickers, params)
    catalysts = load_catalysts(state_dir / "catalysts.json", today)
    skeptics = load_skeptic_votes(state_dir / "skeptic.json", today)
    cands = read_json(state_dir / "candidates.json", default={}) or {}
    rows = cands.get("rows") or []
    extra = [r["ticker"] for r in rows if isinstance(r, dict) and r.get("ticker") not in signals]
    if extra:
        signals.update(score_all(bars, extra, params))
    meta = {"as_of_session": cands.get("session_date") or today.isoformat(), "run": cands.get("run") or run,
            "source": "saved screen"}
    if not rows:
        reg = regime(bars[strategy["gauge"]], strategy, params) if bars.get(strategy["gauge"]) else None
        if reg is None:
            return [], {**meta, "source": "missing", "reason": "no gauge bars"}
        quotes = _quotes(data_dir)
        ages = quote_ages(quotes, tickers, now, strategy["data"]["max_quote_age_min"])
        ledger = read_json(state_dir / "ledger.json", default={"positions": []})
        rows = screen_entries(signals, quotes, ages, reg, catalysts, ledger, strategy, today,
                              blocked_clusters=set((cands.get("calendar") or {}).get("blocked_clusters", [])),
                              check_gap=run == "us_open", skeptic=skeptics)
        meta["source"] = "recomputed from saved bars and quotes"
    held = {p["ticker"] for p in read_json(state_dir / "ledger.json", default={"positions": []}).get("positions", [])}
    defensive_cluster = below_both_rule(strategy)[0]
    min_score = int(strategy["entry"]["min_technical_score"])
    out = []
    for r in rows:
        ticker = r["ticker"]
        sig = signals.get(ticker) or {}
        rule = r.get("rule_fired")
        if r.get("action") == "CANDIDATE":
            status = "candidate"
        elif ticker in held:
            status = "open"
        elif rule == "skeptic.missing" or rule == "skeptic.no_vote" or rule == "skeptic.vote":
            status = "waiting"
        elif isinstance(rule, str) and (rule.startswith("missing:") or rule.startswith("data.")):
            status = "waiting"
        else:
            status = "blocked"
        defensive = ticker_group(ticker, strategy["clusters"]) == defensive_cluster
        review = skeptics.votes.get(ticker) or {}
        score = r.get("technical_score")
        if not isinstance(score, int) and isinstance(sig.get("score"), int):
            score = sig["score"]
        waiting = defensive and rule == "entry.min_technical_score"
        if waiting and isinstance(score, int):
            reason_text = f"Defensive, allowed. Score {score} of 5, needs {min_score}."
        else:
            reason_text = _reason_text(r, status, defensive, min_score, regime_state)
        out.append({"ticker": ticker, "score": score,
                    "components": r.get("components") if isinstance(r.get("components"), dict)
                    else sig.get("components"),
                    "catalyst_score": r.get("catalyst_score"), "catalyst_label": r.get("catalyst_label"),
                    "skeptic_vote": r.get("skeptic_vote") or review.get("vote"),
                    "skeptic_reason": r.get("skeptic_reason") or review.get("reason"),
                    "status": status, "display_status": "waiting" if waiting else status,
                    "reason": rule or None, "defensive": defensive,
                    "checks": _checks(sig, params), "spark": _spark(bars.get(ticker, [])),
                    "reason_text": reason_text})
    _watch_sort(out, regime_state)
    meta["min_score"] = min_score
    return out, meta


def _next_run(now: datetime, schedule: dict, strategy: dict) -> dict:
    window = strategy["calendar"]["window"]
    w_start, w_end = date.fromisoformat(str(window["start"])), date.fromisoformat(str(window["end"]))
    today_sgt = now.astimezone(SGT).date()
    specs = []
    for run in RUN_ORDER:
        spec = schedule["runs"][run]
        hh, mm = (int(x) for x in str(spec["time"]).split(":"))
        specs.append((time(hh, mm), run, spec))
    for offset in range(0, 16):
        day = today_sgt + timedelta(days=offset)
        for at, run, spec in sorted(specs):
            start = datetime.combine(day, at, SGT)
            if start <= now.astimezone(SGT):
                continue
            sd = start.astimezone(market_tz(strategy)).date()
            if not (w_start <= sd <= w_end) or not is_trading_day(sd, strategy):
                continue
            mode = (schedule.get("date_overrides") or {}).get(sd.isoformat(), {}).get(run, spec.get("mode"))
            return {"run": run, "time_sgt": start.isoformat(), "session_date": sd.isoformat(), "mode": mode}
    return {"run": "missing", "reason": "no scheduled run left in the competition window"}


def _rule_state(assessment: dict) -> str:
    control = str(assessment.get("control_state") or "").upper()
    if control and control != "RUN":
        return f"Trading is stopped ({control.lower()})."
    if assessment.get("defensive_only"):
        return "Only defensive funds may be bought until the market recovers."
    if assessment.get("entries_allowed") is False:
        return "No new entries until the next check."
    return "All qualifying names may be bought."


def _verdict(regime_doc, has_positions: bool) -> str:
    state = regime_doc.get("state") if isinstance(regime_doc, dict) else None
    if state == "below_both":
        return ("The market is falling. The desk is holding defensive funds." if has_positions
                else "The market is falling. The desk is holding cash.")
    if state == "above_one":
        return "The market is mixed. The desk is buying at half size."
    if state == "above_both":
        return "The market is rising. The desk is buying the strongest names."
    return "The market read is unavailable. The desk is not trading."


def _baro(regime_doc, levels: dict) -> dict:
    if not isinstance(regime_doc, dict):
        return {"status": "missing"}
    close, fast, slow = regime_doc["close"], regime_doc["ma_fast"], regime_doc["ma_slow"]
    lo, hi = min(fast, slow), max(fast, slow)
    state = regime_doc["state"]
    if state == "below_both":
        pos = 54 * max(0.0, min(1.0, close / lo))
    elif state == "above_one":
        pos = 58 + 12 * ((close - lo) / (hi - lo) if hi > lo else 0.0)
    else:
        pos = 70 + 30 * max(0.0, min(1.0, (close / hi - 1) / 0.05 if hi else 0.0))
    need = levels.get("leave_below_both_distance_pct") if state == "below_both" else None
    return {"status": "ok", "state": state, "as_of": regime_doc["as_of"], "close": close,
            "ma_fast": fast, "ma_slow": slow, "position_pct": round(pos, 1),
            "need_pct": round(need, 2) if isinstance(need, (int, float)) else "missing"}


def _sgt_iso(value) -> str | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(SGT).isoformat(timespec="minutes")


def _rules_fired(state_dir: Path, day: str, run: str, output: dict) -> list[str]:
    rules = output.get("rules_fired")
    if not isinstance(rules, list):
        rules = (output.get("assessment") or {}).get("rules_fired") if isinstance(
            output.get("assessment"), dict) else None
    if isinstance(rules, list):
        return [str(rule) for rule in rules]
    for entry in read_json(Path(state_dir) / "runs.json", default=[]):
        if entry.get("session_date") == day and entry.get("run") == run:
            return [str(rule) for rule in entry.get("rules_fired") or []]
    return []


def _run_detail(state_dir: Path, day: str, run: str, mode: str, state: str) -> dict:
    base = Path(state_dir) / "run_records" / day / run / mode
    started = read_json(base / "started.json", default={}) or {}
    completed = read_json(base / "completed.json", default={}) or {}
    result = read_json(base / "result.json", default={}) or {}
    failure = read_json(base / "failure_alert.json", default={}) or {}
    output = result.get("output") if isinstance(result.get("output"), dict) else {}
    alerts = [str(note) for note in output.get("alerts") or []
              if isinstance(note, str) and not note.startswith("missing runs:")][:3]
    if failure.get("error"):
        alerts.append(str(failure["error"]))
    status = state if state in ("done", "failed") else "not started"
    return {"status": status,
            "started_sgt": _sgt_iso(started.get("started_at")) or _sgt_iso(output.get("start", {}).get("actual_sgt")),
            "finished_sgt": _sgt_iso(completed.get("completed_at")) or _sgt_iso(result.get("finished_at")),
            "rules_fired": _rules_fired(state_dir, day, run, output),
            "alerts": alerts}


def _tonight(state_dir: Path, schedule: dict, now: datetime, next_run: dict) -> list[dict]:
    if not next_run or next_run.get("run") == "missing":
        return []
    day = date.fromisoformat(next_run["session_date"])
    records = Path(state_dir) / "run_records"
    rows, upcoming = [], False
    for run in RUN_ORDER:
        expected = expected_time(run, day, schedule)
        mode = mode_for(run, day, schedule)
        if (records / day.isoformat() / run / mode / "completed.json").exists():
            state = "done"
        elif expected <= now:
            state = "failed"
        elif not upcoming:
            state, upcoming = "next", True
        else:
            state = "pending"
        rows.append({"run": run, "label": RUN_TEXT.get(run, run), "mode": mode,
                     "session_date": day.isoformat(),
                     "time_sgt": expected.strftime("%H:%M"),
                     "expected_sgt": expected.isoformat(timespec="minutes"), "state": state,
                     "detail": _run_detail(state_dir, day.isoformat(), run, mode, state)})
    return rows


def _alerts(state_dir: Path, now: datetime, missed_runs: list[dict] | None = None) -> list[dict]:
    cutoff = now - timedelta(hours=48)
    alerts = []
    cloud = read_json(Path(state_dir) / "cloud_alerts.json", default={}) or {}
    for a in (cloud.get("alerts") or [])[-20:]:
        ts = _run_stamp(a.get("ts_sgt"))
        if ts is None or ts < cutoff:
            continue
        alerts.append({"source": "cloud", "ts_sgt": a.get("ts_sgt"),
                       "note": f"{a.get('seat')} session {a.get('credits')} credits (budget {a.get('budget')})"})
    advice = read_json(Path(state_dir) / "advice.json", default={}) or {}
    generated = advice.get("generated_at_sgt")
    gen_ts = _run_stamp(generated)
    if gen_ts is not None and gen_ts >= cutoff:
        for note in advice.get("alerts") or []:
            if str(note).startswith("missing runs:"):
                continue
            alerts.append({"source": "advice", "ts_sgt": generated, "note": str(note)})
    for row in missed_runs or []:
        ts = _run_stamp(row.get("expected_sgt"))
        if ts is None or ts < cutoff:
            continue
        label = RUN_TEXT.get(row.get("run"), str(row.get("run") or "run"))
        alerts.append({"source": "missed", "ts_sgt": row.get("expected_sgt"),
                       "note": f"No completion record: {label} on {day_month(row.get('session_date'))} "
                               f"({row.get('mode')})."})
    alerts.sort(key=lambda a: str(a.get("ts_sgt") or ""), reverse=True)
    return alerts[:8]


def _run_stamp(value) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def day_month(iso) -> str:
    try:
        d = date.fromisoformat(str(iso)[:10])
    except ValueError:
        return "missing"
    return f"{d.day} {d.strftime('%b')}"


def _test_trades(ledger: dict, logs_dir: Path) -> list[dict]:
    exits = {row.get("trade_id"): row for row in read_fills(logs_dir)
             if row.get("test_fire") == "True" and row.get("side") == "SELL"}
    out = []
    for trade in ledger.get("closed_trades", []):
        if not trade.get("test_fire"):
            continue
        pnl = trade.get("pnl_net")
        out.append({"ticker": trade.get("ticker"), "trade_id": trade.get("trade_id"),
                    "shares": int(trade.get("shares") or 0),
                    "entry_date": trade.get("entry_date"), "exit_date": trade.get("exit_date"),
                    "pnl_net": pnl if isinstance(pnl, (int, float)) else "missing",
                    "exit_type": trade.get("exit_type"),
                    "exit_ts_sgt": (exits.get(trade.get("trade_id")) or {}).get("ts_sgt")})
    return out


def _desk(config, state_dir: Path, logs_dir: Path, schedule: dict, now: datetime, tracking: dict,
          benchmark: dict, ledger: dict) -> dict:
    control = (state_dir / "CONTROL.md").read_text(encoding="utf-8").strip() \
        if (state_dir / "CONTROL.md").exists() else "missing"
    runs = read_json(state_dir / "runs.json", default=[])
    start = read_json(state_dir / "last_start.json", default={}) or {}
    cands = read_json(state_dir / "candidates.json", default={}) or {}
    assessment = cands.get("assessment") or {}
    positions = ledger.get("positions") or []
    guard = float(config.risk["runtime"]["risk_multiplier"])
    base_pct = float(config.risk["per_trade"]["risk_pct"])
    next_run = _next_run(now, schedule, config.strategy)
    missed_runs = missed(Path(state_dir) / "run_records", now, config, schedule)
    return {
        "control_state": control,
        "risk_multiplier": assessment.get("risk_multiplier", "missing"),
        "entries_allowed": assessment.get("entries_allowed", "missing"),
        "rule_state": _rule_state(assessment),
        "verdict": _verdict(benchmark.get("regime"), bool(positions)),
        "baro": _baro(benchmark.get("regime"), benchmark.get("levels") or {}),
        "risk_per_trade": {"base_pct": base_pct, "guard_multiplier": guard,
                           "effective_pct": base_pct * guard,
                           "below_both_multiplier": below_both_rule(config.strategy)[1]},
        "last_run": runs[-1] if runs else "missing",
        "last_start": {k: start.get(k) for k in ("run", "session_date", "actual_sgt", "late")}
        if start else "missing",
        "next_run": next_run,
        "tonight": _tonight(state_dir, schedule, now, next_run),
        "missed_runs": missed_runs,
        "alerts": _alerts(state_dir, now, missed_runs),
        "test_trades": _test_trades(ledger, logs_dir),
        "timezone": tracking["site"]["timezone"],
    }


FORBIDDEN_KEYS = {"acc_id", "account_id", "access_token", "token", "secret", "authorization", "webhook"}


def _assert_public(doc: dict, config) -> None:
    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).lower() in FORBIDDEN_KEYS:
                    raise MissingData(f"snapshot carries a private key: {key}")
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(doc)
    account = str((config.strategy.get("accounts") or {}).get("competition_account_id") or "")
    if account and account != "unconfirmed" and account in json.dumps(doc):
        raise MissingData("snapshot carries the competition account number")


def build(state_dir: Path = STATE_DIR, logs_dir: Path = LOGS_DIR, data_dir: Path = DATA_DIR, *,
          config=None, tracking: dict | None = None, schedule: dict | None = None,
          now: datetime | None = None) -> dict:
    config = config or load_config(STRATEGY_PATH, RISK_PATH)
    tracking = tracking or load_tracking()
    schedule = schedule or load_schedule()
    now = now or utc_now()
    strategy = config.strategy
    start_equity = float(strategy["accounts"]["starting_equity_usd"])
    ledger = read_json(state_dir / "ledger.json", default={"positions": []})
    quotes = _quotes(data_dir)
    gauge, benchmark_symbol = strategy["gauge"], tracking["site"]["benchmark"]
    saved_rows = (read_json(state_dir / "candidates.json", default={}) or {}).get("rows") or []
    saved_tickers = {r.get("ticker") for r in saved_rows if isinstance(r, dict) and r.get("ticker")}
    bars = _bars(state_dir, sorted(set(strategy["universe"]) | {gauge, benchmark_symbol} | saved_tickers))
    visible = dict(bars)
    for ticker in (gauge, benchmark_symbol):
        overlay = _settled(state_dir, ticker)
        if ticker in visible:
            visible[ticker] = _with_settled(visible[ticker], overlay)
        elif overlay:
            visible[ticker] = overlay
    runs = read_json(state_dir / "runs.json", default=[])
    run = runs[-1]["run"] if runs else "missing"
    today = session_date(now, strategy)
    if runs and runs[-1].get("session_date"):
        today = date.fromisoformat(runs[-1]["session_date"])
    acc, risk_base = _account(logs_dir, start_equity)
    try:
        regime_doc = regime(visible[gauge], strategy, parse_params(strategy, config.risk))
    except (KeyError, ValueError, MissingData):
        regime_doc = None
    watchlist, watch_meta = _screen(config, state_dir, data_dir, bars, today, run, now,
                                    regime_doc.get("state") if isinstance(regime_doc, dict) else None)
    benchmark = _benchmark(strategy, tracking, visible, daily_closes(logs_dir), start_equity, regime_doc)
    fills = _fills(logs_dir)
    remarks = _order_remarks(state_dir)
    doc = {
        "schema": SCHEMA, "generated_sgt": ts_sgt(now),
        "site": dict(tracking["site"]),
        "account": acc,
        "benchmark": benchmark,
        "risk": _risk(tracking, state_dir, {**acc, **risk_base},
                      spy_bars=visible.get(benchmark_symbol),
                      final_day=str(strategy["calendar"]["final_day"])),
        "orders": _orders(fills, ledger, remarks),
        "positions": _positions(ledger, quotes),
        "trade_stories": _trade_stories(ledger, fills, state_dir, acc.get("total_value")),
        "watchlist": {**watch_meta, "rows": watchlist},
        "desk": _desk(config, state_dir, logs_dir, schedule, now, tracking, benchmark, ledger),
    }
    _assert_public(doc, config)
    return doc


def build_and_write(site_dir: Path = SITE_DIR, state_dir: Path = STATE_DIR, logs_dir: Path = LOGS_DIR,
                    data_dir: Path = DATA_DIR, *, now: datetime | None = None, config=None,
                    tracking: dict | None = None, schedule: dict | None = None) -> dict:
    snapshot = build(state_dir, logs_dir, data_dir, config=config, tracking=tracking,
                     schedule=schedule, now=now)
    # Compact on purpose: the browser fetches this file raw, and a chunked manifest would
    # not be readable there. Compact also keeps it under the persistence chunk threshold.
    write_text(Path(site_dir) / "snapshot.json",
               json.dumps(snapshot, separators=(",", ":"), default=str) + "\n")
    append_text(Path(logs_dir) / "publish" / "build.log",
                f"{snapshot['generated_sgt']} built {snapshot['schema']} run={snapshot['watchlist']['run']}\n")
    return snapshot


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--site-dir", default=str(SITE_DIR))
    p.add_argument("--state-dir", default=str(STATE_DIR))
    p.add_argument("--logs-dir", default=str(LOGS_DIR))
    p.add_argument("--data-dir", default=str(DATA_DIR))
    p.add_argument("--now", default=None)
    args = p.parse_args(argv)
    now = datetime.fromisoformat(args.now) if args.now else None
    snap = build_and_write(Path(args.site_dir), Path(args.state_dir), Path(args.logs_dir),
                           Path(args.data_dir), now=now)
    print(f"built {snap['schema']} -> {Path(args.site_dir) / 'snapshot.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
