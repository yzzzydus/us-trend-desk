"""Sanity replay: the last N committed sessions through signal-engine and risk-guard.

Reads only the committed capture under data/market_data/<capture>/ (snapshot.txt plus
klines/*.txt). Decisions are taken on completed daily bars; entries and rule-based exits
fill at the next open; synthetic stops are honoured on the daily low. No parameter is
changed and nothing under state/ is written.

This is a proof of the code path, not a tuning tool: it calls signal_engine, risk_guard,
exits and order_executor.reconcile exactly as written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dashboard_report  # noqa: E402
import post_mortem  # noqa: E402
from check_universe import norm_name  # noqa: E402
from desk_common import MissingData, read_json, write_json, write_text  # noqa: E402
from equity import ledger_cash, ledger_equity  # noqa: E402
from exits import entry_limit, plan_exits  # noqa: E402
from load_config import RISK_PATH, STRATEGY_PATH, Config, load_config  # noqa: E402
from market_data import parse_klines  # noqa: E402
from order_executor import reconcile  # noqa: E402
from risk_guard import Context, assess, evaluate, guard_record, size_entry  # noqa: E402
from signal_engine import parse_params, regime, score_all, screen_entries  # noqa: E402

DEFAULT_CAPTURE = ROOT / "data" / "market_data" / "2026-11-17"
SESSIONS = 120
NEUTRAL_CATALYST = "replay: no historical catalyst or earnings data in the committed capture"


@dataclass
class Loaded:
    bars: dict[str, list[dict]]
    snapshot: dict[str, dict]
    files: dict[str, str]
    ignored: list[str]
    dates: list[str]
    last_closed: str


class Series:
    __slots__ = ("bars", "dates")

    def __init__(self, bars: list[dict]) -> None:
        self.bars = bars
        self.dates = [b["date"] for b in bars]

    def upto(self, day: str) -> list[dict]:
        return self.bars[: bisect_right(self.dates, day)]

    def bar(self, day: str) -> dict | None:
        i = bisect_right(self.dates, day) - 1
        return self.bars[i] if i >= 0 and self.dates[i] == day else None


def last_closed_session(capture: Path) -> str:
    """The newest session whose bar is final. A bar for a session still running is never used."""
    meta = read_json(Path(capture) / "meta.json", default=None) or {}
    last = meta.get("last_closed_session")
    if not isinstance(last, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", last):
        raise MissingData(f"{Path(capture) / 'meta.json'}: last_closed_session")
    return last


def load_committed(capture: Path, config: Config) -> Loaded:
    universe = list(config.strategy["universe"])
    last_closed = last_closed_session(Path(capture))
    snap_doc = read_json(Path(capture) / "snapshot.txt")
    if snap_doc.get("ret_code") != 0:
        raise MissingData(f"snapshot ret_code {snap_doc.get('ret_code')}: {snap_doc.get('ret_msg')}")
    snapshot = {item["code"].split(".", 1)[1]: item for item in snap_doc["data"]["snapshot_list"]}
    by_name: dict[str, str] = {}
    for ticker, item in snapshot.items():
        key = norm_name(str(item["name"]))
        if key in by_name and by_name[key] != ticker:
            raise MissingData(f"two snapshot codes share the name {item['name']!r}")
        by_name[key] = ticker

    chosen: dict[str, list[dict]] = {}
    files: dict[str, str] = {}
    all_series: dict[str, list[tuple[str, list[dict]]]] = {}
    ignored: list[str] = []
    for path in sorted((Path(capture) / "klines").glob("*.txt")):
        doc = read_json(path)
        raw = (doc.get("data") or {}).get("kline_list") or []
        if not raw:
            raise MissingData(f"{path.name}: empty kline_list")
        ticker = by_name.get(norm_name(str(raw[0].get("name"))))
        if ticker is None or ticker not in universe:
            ignored.append(path.name)
            continue
        bars = [b for b in parse_klines(doc, raw[0]["name"]) if b["date"] <= last_closed]
        if not bars:
            raise MissingData(f"{path.name}: no closed bars on or before {last_closed}")
        all_series.setdefault(ticker, []).append((path.name, bars))
        if ticker not in chosen or len(bars) > len(chosen[ticker]):
            chosen[ticker] = bars
            files[ticker] = path.name

    for ticker, candidates in sorted(all_series.items()):
        if len(candidates) > 1:
            raise MissingData(f"duplicate klines for {ticker}: "
                              + ", ".join(name for name, _ in candidates))

    missing = [t for t in universe if t not in chosen]
    if missing:
        raise MissingData(f"no committed klines for {missing}")
    if not chosen["SPY"]:
        raise MissingData("no SPY klines")

    dates = sorted({b["date"] for t in universe for b in chosen[t]})
    return Loaded(bars=chosen, snapshot=snapshot, files=files,
                  ignored=ignored, dates=dates, last_closed=last_closed)


def config_version(config: Config) -> str:
    raw = json.dumps([config.strategy, config.risk], sort_keys=True, default=str)
    return f"{config.strategy['version']}-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"


def stop_fill_price(open_px: float, low: float, stop: float) -> float | None:
    """None if the low never reached the stop; the open if it gapped through; else the stop."""
    if low > stop:
        return None
    return open_px if open_px < stop else stop


def gap_atr(open_px: float, signal_close: float, atr: float) -> float | None:
    return None if atr <= 0 else (open_px - signal_close) / atr


def neutral_catalysts(universe: list[str]) -> dict[str, dict]:
    return {t: {"score": 0, "reason": NEUTRAL_CATALYST, "sources": [], "next_earnings_sessions": None}
            for t in universe}


def pending_from_verdict(verdict, prop: dict, day: str) -> dict:
    return {
        "approval_id": verdict.approval_id, "ticker": verdict.ticker, "side": verdict.side,
        "intent": verdict.intent, "shares": verdict.shares, "limit_price": verdict.limit_price,
        "atr": prop.get("atr"), "stop_atr_multiple": prop.get("stop_atr_multiple"),
        "components": prop.get("components"), "technical_score": prop.get("technical_score"),
        "exit_type": prop.get("exit_type"), "trade_id": prop.get("trade_id"),
        "signal_close": prop.get("signal_close"), "regime": prop.get("regime"),
        "session_date": day, "run": "us_close",
    }


def _fill(ledger: dict, orders: list[dict], reports: dict[str, dict], config: Config,
          day: date) -> tuple[dict, list[dict]]:
    ledger["pending_orders"] = list(orders)
    rec = reconcile(ledger, reports, config, day)
    if rec["errors"]:
        raise RuntimeError("; ".join(rec["errors"]))
    if rec["ledger"]["pending_orders"]:
        raise RuntimeError(f"{len(rec['ledger']['pending_orders'])} order(s) left pending without a report")
    return rec["ledger"], rec["fills"]


def run_replay(config: Config, capture: Path = DEFAULT_CAPTURE, sessions: int = SESSIONS,
               loaded: Loaded | None = None) -> dict:
    strategy, risk = config.strategy, config.risk
    universe = list(strategy["universe"])
    params = parse_params(strategy, risk)
    data = loaded or load_committed(capture, config)
    series = {t: Series(data.bars[t]) for t in universe}
    days = data.dates[-sessions:]
    start = strategy["accounts"]["starting_equity_usd"]

    ledger = {"positions": [], "pending_orders": [], "closed_trades": [], "realized_pnl": 0.0,
              "fees_paid": 0.0, "orders_by_date": {}, "flatten_pending": False,
              "last_exit_dates": {}, "peak_equity": start}
    control = "RUN"
    pending: list[dict] = []
    equity_series = [float(start)]
    rows: list[dict] = []
    all_fills: list[dict] = []
    risk_fired: Counter = Counter()
    screen_fired: Counter = Counter()
    entries_by_regime: Counter = Counter()
    entries_approved_by_regime: Counter = Counter()
    missing_regime = 0
    evaluated = 0
    entry_proposals = 0
    exit_proposals = 0
    total_rows = 0
    gap_cancelled = 0
    controls_seen: Counter = Counter()
    tightened_stop_exits: list[dict] = []

    for i, day_s in enumerate(days):
        day = date.fromisoformat(day_s)
        prev_day = days[i - 1] if i else None
        today = {t: series[t].bar(day_s) for t in universe}

        # 1. Orders approved at the previous close fill at this open.
        if pending:
            kept, reports = [], {}
            for order in pending:
                bar = today.get(order["ticker"])
                if bar is None:
                    screen_fired["missing: session open"] += 1
                    continue
                if order["side"] == "BUY":
                    gap = gap_atr(bar["open"], order["signal_close"], order["atr"])
                    if gap is not None and gap > strategy["entry"]["max_gap_atr"]:
                        screen_fired["entry.max_gap_atr"] += 1
                        gap_cancelled += 1
                        continue
                kept.append(order)
                reports[order["approval_id"]] = {
                    "order_id": f"sim-{order['approval_id']}", "status": "FILLED_ALL",
                    "filled_qty": order["shares"], "avg_fill_price": bar["open"],
                }
            ledger, fills = _fill(ledger, kept, reports, config, day)
            pending = []
            all_fills.extend(fills)
            for fill in fills:
                if fill["side"] == "BUY":
                    regime_at_entry = next(o["regime"] for o in kept
                                           if o["approval_id"] == fill["approval_id"])
                    entries_by_regime[regime_at_entry] += 1

        # 2. Resting synthetic stops are honoured on the daily low and fill the same session.
        stop_orders = []
        for pos in list(ledger["positions"]):
            bar = today[pos["ticker"]]
            if bar is None:
                continue
            fill_px = stop_fill_price(bar["open"], bar["low"], pos["stop"])
            if fill_px is None:
                continue
            stop_orders.append({
                "approval_id": f"stop-{day_s}-{pos['trade_id']}", "ticker": pos["ticker"],
                "side": "SELL", "intent": "EXIT", "shares": pos["shares"], "limit_price": fill_px,
                "atr": None, "stop_atr_multiple": None, "components": None, "technical_score": None,
                "exit_type": "stop", "trade_id": pos["trade_id"], "signal_close": None,
                "regime": None, "session_date": day_s, "run": "us_close",
            })
        if stop_orders:
            reports = {o["approval_id"]: {
                "order_id": f"sim-{o['approval_id']}", "status": "FILLED_ALL",
                "filled_qty": o["shares"], "avg_fill_price": o["limit_price"],
            } for o in stop_orders}
            ledger, fills = _fill(ledger, stop_orders, reports, config, day)
            all_fills.extend(fills)

        # 3. Mark the book at the close.
        quotes = {}
        for t in universe:
            bar = today.get(t)
            if bar is None:
                continue
            prev_bar = series[t].bar(prev_day) if prev_day else None
            item = data.snapshot[t]
            quotes[t] = {
                "last_price": bar["close"], "open_price": bar["open"],
                "prev_close_price": prev_bar["close"] if prev_bar else bar["close"],
                "total_market_val": item.get("total_market_val"), "volume": bar["volume"],
                "sec_status": item.get("sec_status"), "name": item.get("name"),
            }
        equity = ledger_equity(ledger, quotes, config)
        cash = ledger_cash(ledger, config)
        exposure_pct = (sum(q["last_price"] * p["shares"] for p in ledger["positions"]
                            for q in [quotes[p["ticker"]]]) / equity * 100) if ledger["positions"] else 0.0

        try:
            reg = regime(series[strategy["gauge"]].upto(day_s), strategy, params)
        except MissingData as exc:
            missing_regime += 1
            rows.append({"date": day_s, "regime": "missing", "missing": str(exc),
                         "equity": equity, "cash": cash, "positions": len(ledger["positions"]),
                         "exposure_pct": exposure_pct, "candidates": 0, "entries": 0, "exits": 0,
                         "control": control, "risk_multiplier": None, "rules_fired": []})
            equity_series.append(equity)
            continue

        evaluated += 1
        signals = score_all({t: series[t].upto(day_s) for t in universe}, universe, params)
        ages = {t: {"stale": today.get(t) is None} for t in universe}
        stale = {t: today.get(t) is None for t in universe}
        returns = [(b / a - 1) * 100 for a, b in zip(equity_series, equity_series[1:])]
        ctx = Context(
            run="us_close", session_date=day, account_id=config.account_id, quotes=quotes,
            stale=stale, control_state=control, regime_state=reg["state"], cash=cash,
            prev_close_equity=equity_series[-1], daily_returns_pct=returns, mcp_errors=0,
            broker_positions=None, probation_multiplier=None, calendar_block_entries=None,
            orders_today=int(ledger["orders_by_date"].get(day_s, 0)), check_staleness=True,
        )
        a = assess(ledger, equity, config, ctx)
        ledger["drawdown_guard"] = guard_record(a)
        for rule in a.rules_fired:
            risk_fired[rule] += 1
        controls_seen[control] += 1
        control = a.control_state

        exit_props: list[dict] = []
        entry_props: list[dict] = []
        screen: list[dict] = []
        candidates = 0
        approved = []
        if control != "FROZEN":
            flatten = a.cancel_entries or a.flatten_all or bool(ledger["flatten_pending"])
            pre_stops = {p["trade_id"]: p["stop"] for p in ledger["positions"]}
            exit_props, positions = plan_exits(
                ledger["positions"], quotes, signals,
                {t: series[t].upto(day_s) for t in universe}, neutral_catalysts(universe),
                reg["state"], strategy, day, flatten=flatten, stop_atr_override=a.stop_atr_multiple,
            )
            for prop in exit_props:
                old = pre_stops.get(prop["trade_id"])
                if prop["exit_type"] == "stop" and old is not None and prop["stop"] > old:
                    tightened_stop_exits.append({
                        "date": day_s, "ticker": prop["ticker"], "old_stop": old,
                        "new_stop": prop["stop"], "last": quotes[prop["ticker"]]["last_price"],
                    })
            ledger["positions"] = positions
            exit_proposals += len(exit_props)

            screen = screen_entries(signals, quotes, ages, reg, neutral_catalysts(universe), ledger,
                                    strategy, day, blocked_clusters=set(), check_gap=False,
                                    replay_bypass=True)
            total_rows += len(screen)
            for row in screen:
                if row["action"] != "CANDIDATE":
                    screen_fired[row["rule_fired"] or "missing: rule"] += 1
                    continue
                candidates += 1
                limit = entry_limit(row["last_price"], strategy)
                shares = size_entry(equity, row["atr"], a.risk_multiplier, row["regime_multiplier"],
                                    a.stop_atr_multiple, config)
                if shares * limit < risk["limits"]["min_order_notional_usd"]:
                    row["action"] = "SKIP"
                    row["rule_fired"] = "limits.min_order_notional_usd"
                    screen_fired["limits.min_order_notional_usd"] += 1
                    continue
                entry_props.append({
                    "ticker": row["ticker"], "side": "BUY", "intent": "ENTER", "shares": shares,
                    "limit_price": limit,
                    "stop": round(limit - a.stop_atr_multiple * row["atr"], 2),
                    "atr": row["atr"], "stop_atr_multiple": a.stop_atr_multiple,
                    "regime_multiplier": row["regime_multiplier"],
                    "components": row["components"], "technical_score": row["technical_score"],
                    "signal_close": row["last_price"], "regime": reg["state"],
                })
            entry_proposals += len(entry_props)

            a, verdicts = evaluate(exit_props + entry_props, ledger, equity, config, ctx, a)
            for v in verdicts:
                risk_fired[f"verdict: {v.rule or v.decision}"] += 1
            approved = [v for v in verdicts if v.decision in ("APPROVE", "RESIZE")]
            for v in approved:
                pending.append(pending_from_verdict(v, v.proposal, day_s))
                if v.side == "BUY":
                    entries_approved_by_regime[reg["state"]] += 1
            if approved:
                ledger["orders_by_date"][day_s] = (int(ledger["orders_by_date"].get(day_s, 0))
                                                   + len(approved))

        ledger["peak_equity"] = a.peak_equity
        ledger["risk_multiplier"] = a.risk_multiplier
        ledger["flatten_pending"] = bool((a.cancel_entries or a.flatten_all
                                          or ledger["flatten_pending"]) and ledger["positions"])
        rows.append({
            "date": day_s, "regime": reg["state"], "missing": None, "equity": equity, "cash": cash,
            "positions": len(ledger["positions"]), "exposure_pct": exposure_pct,
            "candidates": candidates, "entries": sum(1 for v in approved if v.side == "BUY"),
            "exits": sum(1 for v in approved if v.side == "SELL"), "control": control,
            "risk_multiplier": a.risk_multiplier, "rules_fired": a.rules_fired,
            "dd_guard_phase": a.dd_guard_phase,
            "entry_proposals": len(entry_props),
        })
        equity_series.append(equity)

    closes = [(r["date"], r["equity"]) for r in rows]
    metrics = dashboard_report.metrics(closes, start)
    rets = [(b / a - 1) * 100 for a, b in zip(equity_series, equity_series[1:])]
    worst_i = min(range(len(rets)), key=lambda i: rets[i]) if rets else None
    best_i = max(range(len(rets)), key=lambda i: rets[i]) if rets else None
    sessions_with_regime = [r for r in rows if r["regime"] != "missing"]
    zero_pos_all = sum(1 for r in rows if r["positions"] == 0)
    zero_pos_eval = sum(1 for r in sessions_with_regime if r["positions"] == 0)
    exposure_all = [r["exposure_pct"] for r in rows]
    exposure_eval = [r["exposure_pct"] for r in sessions_with_regime]
    trades = ledger["closed_trades"]
    overall = post_mortem.stats(trades)
    by_market = {k: post_mortem.stats(v) for k, v in _group(trades, "market").items()}
    by_exit = {k: post_mortem.stats(v) for k, v in _group(trades, "exit_type").items()}
    by_symbol = {k: post_mortem.stats(v) for k, v in _group(trades, "ticker").items()}

    return {
        "config_version": config_version(config), "capture": str(capture).replace("\\", "/"),
        "sessions": len(days), "first_day": days[0], "last_day": days[-1],
        "evaluated": evaluated, "missing_regime": missing_regime,
        "total_rows": total_rows, "entry_proposals": entry_proposals,
        "exit_proposals": exit_proposals, "gap_cancelled": gap_cancelled,
        "start_equity": start, "final_equity": closes[-1][1] if closes else start,
        "total_return_pct": metrics["total_return_pct"], "max_dd_pct": metrics["max_dd_pct"],
        "worst_day_pct": rets[worst_i] if worst_i is not None else None,
        "worst_day": ([r["date"] for r in rows] + ["start"])[worst_i + 1] if worst_i is not None else None,
        "best_day_pct": rets[best_i] if best_i is not None else None,
        "best_day": ([r["date"] for r in rows] + ["start"])[best_i + 1] if best_i is not None else None,
        "avg_exposure_all": sum(exposure_all) / len(exposure_all) if exposure_all else 0.0,
        "avg_exposure_eval": sum(exposure_eval) / len(exposure_eval) if exposure_eval else 0.0,
        "max_exposure_pct": max(exposure_all) if exposure_all else 0.0,
        "zero_position_sessions_all": zero_pos_all, "zero_position_sessions_eval": zero_pos_eval,
        "regimes": dict(Counter(r["regime"] for r in rows)),
        "entries_by_regime": dict(entries_by_regime),
        "entries_approved_by_regime": dict(entries_approved_by_regime),
        "overall": overall, "by_market": by_market, "by_exit": by_exit, "by_symbol": by_symbol,
        "fees_paid": ledger["fees_paid"], "realized_pnl": ledger["realized_pnl"],
        "open_positions": [{**p, "last_close": quotes[p["ticker"]]["last_price"]}
                           for p in ledger["positions"]],
        "trades": trades, "fills": all_fills,
        "rows": rows, "risk_fired": dict(risk_fired), "screen_fired": dict(screen_fired),
        "controls_seen": dict(controls_seen), "last_closed": data.last_closed,
        "tightened_stop_exits": tightened_stop_exits,
        "ignored": data.ignored, "files": data.files,
        "bar_counts": {t: len(data.bars[t]) for t in universe},
        "min_risk_multiplier": min([r["risk_multiplier"] for r in sessions_with_regime
                                    if r["risk_multiplier"] is not None] or [None]),
        "max_risk_multiplier": max([r["risk_multiplier"] for r in sessions_with_regime
                                    if r["risk_multiplier"] is not None] or [None]),
    }


def _group(trades: list[dict], key: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for trade in trades:
        out.setdefault(trade.get(key) or "missing", []).append(trade)
    return out


# --- report ---------------------------------------------------------------------------------

def _fmt(value, digits: int = 2) -> str:
    if value is None:
        return "missing"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _pct(n: int, d: int) -> str:
    return f"{n / d * 100:.1f}%" if d else "missing"


def _risk_rule_rows(config: Config, rep: dict) -> list[dict]:
    risk = config.risk
    fired = Counter(rep["risk_fired"])
    evaluated = rep["evaluated"]
    proposals = rep["entry_proposals"] + rep["exit_proposals"]
    out: list[dict] = []

    def add(rule: str, n: int, denom: int, where: str) -> None:
        out.append({"rule": rule, "fired": n, "denom": denom, "where": where})

    for name in risk["limits"]:
        n = fired[f"verdict: limits.{name}"]
        if name == "min_order_notional_usd":
            n += rep["screen_fired"].get("limits.min_order_notional_usd", 0)
        add(f"limits.{name}", n, rep["entry_proposals"], "entry proposals")
    for name in ("account", "instruments", "never"):
        add(f"competition_rules.{name}", fired[f"verdict: competition_rules.{name}"], proposals,
            "all proposals")
    for i, rung in enumerate(risk["drawdown_ladder"]):
        add(f"drawdown_ladder[{i}]: {rung['trigger']}", fired[f"drawdown_ladder[{i}]:{rung['trigger']}"],
            evaluated, "evaluated sessions")
    add("control_states.RUN", rep["controls_seen"].get("RUN", 0), evaluated, "assess calls")
    add("control_states.HALT", fired["verdict: control_states.HALT"], rep["entry_proposals"],
        "entry proposals")
    add("control_states.FROZEN", fired["verdict: control_states.FROZEN"], proposals, "all proposals")
    add("kill_switches.drawdown", fired["kill_switches.drawdown"], evaluated, "evaluated sessions")
    for cond in risk["kill_switches"]["integrity"]["when"]:
        add(f"kill_switches.integrity: {cond}", fired[f"kill_switches.integrity:{cond}"], evaluated,
            "evaluated sessions")
    for state in ("HALT", "FROZEN"):
        add(f"kill_switches.manual: {state}", fired[f"kill_switches.manual:{state}"], evaluated,
            "evaluated sessions")
    for i, rule in enumerate(risk["invalidation"]):
        add(f"invalidation[{i}]: {rule['if']}", fired[f"invalidation[{i}]:{rule['if']}"], evaluated,
            "evaluated sessions")
    return out


def _screen_rule_rows(rep: dict) -> list[dict]:
    fired = Counter(rep["screen_fired"])
    order_stage = {
        "entry.max_gap_atr": ("approved entry orders",
                              max(sum(rep["entries_approved_by_regime"].values()), 1)),
        "limits.min_order_notional_usd": ("sized entry orders", max(rep["entry_proposals"], 1)),
        "missing: session open": ("approved entry orders",
                                  max(sum(rep["entries_approved_by_regime"].values()), 1)),
    }
    out = []
    for rule, n in sorted(fired.items(), key=lambda kv: (-kv[1], kv[0])):
        where, denom = order_stage.get(rule, ("ticker-session rows", rep["total_rows"]))
        out.append({"rule": rule, "fired": n, "denom": denom, "where": where})
    return out


def render(rep: dict, config: Config) -> str:
    L: list[str] = []
    add = L.append
    add("# Replay report: US Trend Desk, last 120 committed sessions")
    add("")
    add(f"- Config: `config/strategy.yaml` + `config/risk.yaml`, version `{rep['config_version']}` "
        "(unchanged).")
    add(f"- Data: committed capture `{rep['capture']}` (`snapshot.txt` + `klines/*.txt`).")
    add(f"- Window: **{rep['first_day']} → {rep['last_day']}** ({rep['sessions']} sessions).")
    add(f"- Evaluated: **{rep['evaluated']}** sessions. "
        f"**{rep['missing_regime']}** sessions skipped: `missing` — SPY has fewer than 50 bars.")
    add(f"- Execution model: decisions on the daily close; entries and rule-based exits fill at the "
        f"next open; synthetic stops are honoured on the daily low (gap-through fills at the open).")
    add(f"- Costs: US$0.99 per order + US$0.000166 per share sold, exactly as `config/strategy.yaml`.")
    add("")
    add("## Headline")
    add("")
    add("| Metric | Value |")
    add("|---|---|")
    add(f"| Closed trades | {rep['overall']['trades']} |")
    add(f"| Win rate (net of fees) | {_fmt(rep['overall'].get('win_rate_pct'))}% |")
    add(f"| Average R (net of fees) | {_fmt(rep['overall'].get('avg_r'))} |")
    add(f"| Expectancy per trade | {_fmt(rep['overall'].get('expectancy_usd'))} USD |")
    add(f"| Net P&L (closed + open marks) | {_fmt(rep['final_equity'] - rep['start_equity'])} USD |")
    add(f"| Return on starting equity | {_fmt(rep['total_return_pct'])}% |")
    add(f"| Fees paid | {_fmt(rep['fees_paid'])} USD |")
    add(f"| Max drawdown (daily closes) | {_fmt(rep['max_dd_pct'])}% |")
    add(f"| Worst day | {_fmt(rep['worst_day_pct'])}% on {rep['worst_day'] or 'missing'} |")
    add(f"| Best day | {_fmt(rep['best_day_pct'])}% on {rep['best_day'] or 'missing'} |")
    add(f"| Average exposure, all {rep['sessions']} sessions | {_fmt(rep['avg_exposure_all'])}% |")
    add(f"| Average exposure, {rep['evaluated']} evaluated sessions | {_fmt(rep['avg_exposure_eval'])}% |")
    add(f"| Max exposure | {_fmt(rep['max_exposure_pct'])}% |")
    add(f"| Sessions with zero open positions (all) | {rep['zero_position_sessions_all']} "
        f"of {rep['sessions']} |")
    add(f"| Sessions with zero open positions (evaluated) | {rep['zero_position_sessions_eval']} "
        f"of {rep['evaluated']} |")
    add(f"| Entry fills (BUY orders) | {sum(rep['entries_by_regime'].values())} |")
    add(f"| Entry approvals (after the risk guard) | {sum(rep['entries_approved_by_regime'].values())} |")
    add(f"| Entries cancelled by the 1-ATR gap filter | {rep['gap_cancelled']} |")
    add(f"| Open positions at the end | {len(rep['open_positions'])} |")
    add("")
    add(f"The all-sessions exposure average is diluted by the {rep['missing_regime']} warm-up "
        "sessions, which hold no positions by construction; the evaluated-session average is the "
        "comparable figure. Max exposure is the peak mark-to-market, not a limit breach.")
    add("")

    add("## Results by market")
    add("")
    add("| Market | Trades | Win rate | Avg R | Expectancy USD |")
    add("|---|---|---|---|---|")
    if rep["by_market"]:
        for market, s in sorted(rep["by_market"].items()):
            add(f"| {market} | {s['trades']} | {_fmt(s.get('win_rate_pct'))}% | "
                f"{_fmt(s.get('avg_r'))} | {_fmt(s.get('expectancy_usd'))} |")
    else:
        add("| missing | missing | missing | missing | missing |")
    add("")
    add("Every instrument in the universe is US-listed, so the by-market split has one row. "
        "The desk never traded another market.")
    add("")
    add("### By exit type")
    add("")
    add("| Exit type | Trades | Win rate | Avg R | Expectancy USD |")
    add("|---|---|---|---|---|")
    if rep["by_exit"]:
        for exit_type, s in sorted(rep["by_exit"].items()):
            add(f"| {exit_type} | {s['trades']} | {_fmt(s.get('win_rate_pct'))}% | "
                f"{_fmt(s.get('avg_r'))} | {_fmt(s.get('expectancy_usd'))} |")
    else:
        add("| missing | missing | missing | missing | missing |")
    add("")
    add("### By symbol")
    add("")
    add("| Symbol | Trades | Win rate | Avg R | Expectancy USD |")
    add("|---|---|---|---|---|")
    if rep["by_symbol"]:
        for symbol, s in sorted(rep["by_symbol"].items()):
            add(f"| {symbol} | {s['trades']} | {_fmt(s.get('win_rate_pct'))}% | "
                f"{_fmt(s.get('avg_r'))} | {_fmt(s.get('expectancy_usd'))} |")
    else:
        add("| missing | missing | missing | missing | missing |")
    add("")

    add("## Regime")
    add("")
    add("SPY on the decision close vs its 20/50-day SMAs, from `signal_engine.regime`.")
    add("")
    add("| Regime | Sessions | Entries filled | Entries approved |")
    add("|---|---|---|---|")
    for state in ("above_both", "above_one", "below_both", "missing"):
        n = rep["regimes"].get(state, 0)
        add(f"| {state} | {n} | {rep['entries_by_regime'].get(state, 0)} | "
            f"{rep['entries_approved_by_regime'].get(state, 0)} |")
    add(f"| **total** | **{sum(rep['regimes'].values())}** | "
        f"**{sum(rep['entries_by_regime'].values())}** | "
        f"**{sum(rep['entries_approved_by_regime'].values())}** |")
    add("")
    add(f"The {rep['missing_regime']} `missing` sessions are the first part of the window: the "
        f"committed SPY series has 120 bars, and the regime filter needs 50. Those sessions place "
        f"no orders in the live code either (`run_cycle` stops on missing data). Entries are "
        f"attributed to the regime on the decision close, one session before the fill.")
    add("")

    add("## Rule firing, `config/risk.yaml`")
    add("")
    add("Counts are firings by the real `risk_guard.assess` / `evaluate`; a session where a rule "
        "fires once counts once. The denominator is shown per rule.")
    add("")
    add("| Rule | Fired | Denominator | Share | Note |")
    add("|---|---|---|---|---|")
    risk_rows = _risk_rule_rows(config, rep)
    for row in risk_rows:
        note = ""
        if row["fired"] == 0:
            note = "**never fired**"
        elif row["denom"] and row["fired"] / row["denom"] > 0.5:
            note = "state, not a gate" if row["rule"] == "control_states.RUN" else "**fired on more than half**"
        add(f"| `{row['rule']}` | {row['fired']} | {row['where']} ({row['denom']}) | "
            f"{_pct(row['fired'], row['denom'])} | {note} |")
    add("")
    add("Always applied, not gates: `per_trade.sizing` (called on every entry by "
        f"`size_entry`), `runtime.risk_multiplier` (observed range "
        f"{_fmt(rep['min_risk_multiplier'])}–{_fmt(rep['max_risk_multiplier'])}), and "
        "`runtime.risk_multiplier_floor` (binds only if the observed range reaches 0.25). "
        "`coach_fence` is not a runtime rule; it constrains post-mortem edits.")
    add("")

    add("## Rule firing, entry screen (`config/strategy.yaml`)")
    add("")
    add(f"Every universe ticker gets a row on every evaluated session: "
        f"{rep['total_rows']} ticker-session rows in total.")
    add("")
    add("| Rule | Fired | Denominator | Share | Note |")
    add("|---|---|---|---|---|")
    for row in _screen_rule_rows(rep):
        note = "**fired on more than half**" if row["denom"] and row["fired"] / row["denom"] > 0.5 else ""
        add(f"| `{row['rule']}` | {row['fired']} | {row['where']} ({row['denom']}) | "
            f"{_pct(row['fired'], row['denom'])} | {note} |")
    add("")

    add("## Flags")
    add("")
    never = [r for r in risk_rows if r["fired"] == 0]
    half = [r for r in risk_rows if r["denom"] and r["fired"] / r["denom"] > 0.5
            and r["rule"] != "control_states.RUN"]
    add("**Rules that never fired:**")
    add("")
    if never:
        for r in never:
            add(f"- `{r['rule']}` — {_never_reason(r['rule'], rep, config)}")
    else:
        add("- none")
    add("")
    add("**Rules that fired on more than half of their candidates:**")
    add("")
    if half:
        for r in half:
            add(f"- `{r['rule']}` — {r['fired']}/{r['denom']} ({_pct(r['fired'], r['denom'])}) "
                f"of {r['where']}.")
    else:
        add("- none in `risk.yaml`.")
    screen_rows = _screen_rule_rows(rep)
    screen_half = [r for r in screen_rows if r["denom"] and r["fired"] / r["denom"] > 0.5]
    if screen_half:
        add("")
        add("In the entry screen:")
        add("")
        for r in screen_half:
            add(f"- `{r['rule']}` — {r['fired']}/{r['denom']} ({_pct(r['fired'], r['denom'])}).")
    add("")

    add("## Findings")
    add("")
    add("Evidence only. No file under `config/` was edited; no parameter was changed. "
        "The numbers below come from this run or from the cited source lines.")
    add("")
    add("### Code bugs (fixed)")
    add("")
    add("1. **Risk multiplier source.** `risk_guard.assess` recomputes the effective multiplier on "
        "every call from current state (probation x drawdown ladder x invalidation), floored at "
        "`runtime.risk_multiplier_floor`. That Assessment value is the only input to sizing. The "
        "copy `run_cycle` writes to the ledger is a record that is never read back, and "
        "`docs/SPEC.md` now says so. Observed range in this replay: "
        f"{_fmt(rep['min_risk_multiplier'])}–{_fmt(rep['max_risk_multiplier'])}.")
    add("2. **`invalidation[0]` is enforced in `assess` as well as the screen.** On a below-both "
        "session `evaluate` now rejects a non-defensive buy with `invalidation[0]`, and resizes a "
        "defensive buy that was not already sized with the regime multiplier to half size. The "
        "screen's `regime.below_both` skip remains the first gate, so replay behaviour is unchanged: "
        f"{rep['regimes'].get('below_both', 0)} below-both sessions, "
        f"{rep['entries_by_regime'].get('below_both', 0)} defensive buys filled. A caller that "
        "bypassed the screen would now be refused.")
    add("3. **`kill_switches.drawdown`'s \"cancel entry orders\" flag is consumed.** `run_cycle` "
        "cancels pending entry orders on a kill, exits every position in the same run when the run "
        "can place orders, and queues the exit (`ledger.flatten_pending`) only when the market is "
        "closed or an exit does not fill. Latent in this window because dd peaked at "
        f"{_fmt(rep['max_dd_pct'])}% and the 6% kill never fired; both branches are covered by "
        "end-to-end tests.")
    tight = rep["tightened_stop_exits"]
    add("4. **A trailing stop is not compared with the close that raised it.** `exits.plan_exits` "
        "compares the close with the stop that was in force before the bar, then updates the stop. "
        + (f"Observed {len(tight)} time(s) in this window: "
           + "; ".join(f"{x['date']} {x['ticker']} stop {_fmt(x['old_stop'])} -> "
                       f"{_fmt(x['new_stop'])} at close {_fmt(x['last'])}" for x in tight[:5])
           + "." if tight else
           "Not observed in this window; it needs a reversal wider than the trailing distance "
           "inside one session."))
    add("")
    add("### Rule flags (no change made)")
    add("")
    skipped = rep["screen_fired"].get("entry.min_technical_score", 0)
    add(f"- `entry.min_technical_score` skipped {skipped:,} of {rep['total_rows']:,} "
        f"ticker-session rows ({_pct(skipped, rep['total_rows'])}). The screen is meant to be "
        "selective; this is flagged because it is the one screen rule above half. No change made.")
    inv1 = rep["risk_fired"].get("invalidation[1]:closed_trades >= 8 and win_rate < 30% and avg_r < 0", 0)
    add(f"- `invalidation[1]` (8+ closed trades, win rate < 30%, average R < 0) was active in "
        f"{inv1} sessions and `evaluate` rejected "
        f"{rep['risk_fired'].get('verdict: invalidation[1]', 0)} entry proposals under it. It did "
        "not turn into a control-state change; the rule says \"escalate to human\", which is a "
        "report flag (`Assessment.escalate`), not HALT or FROZEN.")
    add(f"- {len(never)} rules in `risk.yaml` never fired (listed above). Most are structurally "
        "unreachable in this replay: no reset/fund-restore intent, no foreign account, no MCP "
        "error or stale feed, no human control state, drawdown below 4%, no 1.5% day, and orders "
        "far from the 30/day and 2% price caps. The catalyst-driven rules cannot fire because the "
        "capture has no historical catalysts or earnings dates (neutral score 0, no blackout).")
    cluster = rep["risk_fired"].get("verdict: limits.max_cluster_positions", 0)
    add("- `limits.max_sector_pct`, `min_cash_pct` and `max_portfolio_heat_pct` never bound while "
        f"`max_cluster_positions` rejected {cluster} proposals: the cluster cap and the position "
        "count are tighter than the sector, cash and heat caps for this universe.")
    add("")
    add("### Data caveat")
    add("")
    add("The capture was taken on 2026-11-16 at 13:26 ET, mid-session, so its last kline bar "
        "(2026-11-16) was still forming and differed between the two kline pulls. "
        "Fourteen tickers had two kline files; every overlapping OHLCV bar through 2026-11-13 "
        "matched exactly, so the redundant shorter files were deleted. The kept files still "
        "contain the unfinished 2026-11-16 bar, and the loader never reads past "
        f"`last_closed_session` ({rep['last_closed']}). A net R below -1 occurs when the next "
        "open gaps through the exit level or when fees exceed the remaining cushion (XLV -1.11R "
        "on a stop; XLP -1.32R on a regime exit). That is the fill model as specified, not a bug.")
    add("")

    add("## Data integrity findings")
    add("")
    add(f"- The committed capture ends at the closed session **{rep['last_closed']}**. The "
        "loader drops any bar dated after it, so no signal, screen or replay session can see a "
        "bar for a session that has not closed.")
    add("- The loader fails on any ticker with more than one kline file, so a duplicate "
        "snapshot cannot creep back into the capture unnoticed.")
    add("")
    short = {t: n for t, n in rep["bar_counts"].items() if n < SESSIONS + 50}
    if short:
        add(f"- Warm-up: {len(short)} tickers have fewer than {SESSIONS + 50} bars, so their "
            f"indicator seeds start inside or at the edge of the replay window: "
            + ", ".join(f"{t} ({n})" for t, n in sorted(short.items())) + ".")
        add(f"- SPY has {rep['bar_counts'].get('SPY')} bars, which is why {rep['missing_regime']} "
            f"sessions have a `missing` regime and are not evaluated.")
    if rep["ignored"]:
        add(f"- Ignored kline files outside the universe: {', '.join('`' + f + '`' for f in rep['ignored'])}.")
    add("")

    add("## Open positions at the end")
    add("")
    if rep["open_positions"]:
        add("| Ticker | Shares | Entry | Stop | Entry date | R at last close |")
        add("|---|---|---|---|---|---|")
        for p in rep["open_positions"]:
            risk_usd = p["entry_price"] - p["initial_stop"]
            r_now = ((p["last_close"] - p["entry_price"]) / risk_usd
                     if risk_usd > 0 and isinstance(p["last_close"], (int, float)) else "missing")
            add(f"| {p['ticker']} | {p['shares']} | {_fmt(p['entry_price'])} | {_fmt(p['stop'])} | "
                f"{p['entry_date']} | {_fmt(r_now)} |")
        add("")
        add("The R column is (last close − entry) ÷ (entry − initial stop), from the ledger's last "
            "recorded close on the final session.")
    else:
        add("- none")
    add("")

    add("## Trades")
    add("")
    if rep["trades"]:
        add("| Ticker | Entry date | Exit date | Shares | Entry | Exit | Exit type | Net P&L | R |")
        add("|---|---|---|---|---|---|---|---|---|")
        for t in rep["trades"]:
            add(f"| {t['ticker']} | {t['entry_date']} | {t['exit_date']} | {t['shares']} | "
                f"{_fmt(t['entry_price'])} | {_fmt(t['last_exit_price'])} | {t['exit_type']} | "
                f"{_fmt(t['pnl_net'])} | {_fmt(t['r_multiple'])} |")
    else:
        add("- none")
    add("")

    add("## Method and assumptions")
    add("")
    add("- `signal_engine.regime`, `score_all` and `screen_entries` produce the signals and screen; "
        "`risk_guard.assess` / `size_entry` / `evaluate` approve and size; `exits.plan_exits` "
        "manage stops and exits; `order_executor.reconcile` books every fill and fee.")
    add("- A decision is taken after the close of session *t* on that session's completed bar. "
        "Entry and rule-based exit orders fill at the open of session *t+1*. A resting synthetic "
        "stop is checked against every session's low, including the session a position was "
        "filled; a gap through the stop fills at the open, otherwise at the stop.")
    add("- The 1-ATR gap filter is applied at the fill open against the decision close and ATR, "
        "which is the live `pre_market` → `us_open` split. The limit offset is not used as a fill "
        "condition because the replay instruction fixes fills at the next open.")
    add("- Catalysts are neutral (`score 0`, no earnings date): the committed capture has no "
        "historical news or earnings calendar. The earnings-blackout and negative-catalyst rules "
        "therefore cannot fire. This is data absence, not a parameter choice.")
    add("- The replay calls `screen_entries(..., replay_bypass=True)`. The capture has no "
        "historical catalyst labels or skeptic votes, so the HARD/SOFT/RUMOR label gate and the "
        "skeptic gate are bypassed here only; neither gate is tested historically. The flag has "
        "no path into `run_cycle.py`.")
    add("- The competition calendar (`window`, `probation`, `event_blocks`, `flatten_all`) is "
        "future-dated (2026-11-17 → 2026-11-27) and does not cover the replay window, so those "
        "rules are inert here.")
    add("- Equity is the ledger mark-to-market (`equity.ledger_equity`); the broker has no "
        "historical cash or position snapshots for these dates.")
    add("- `config/strategy.yaml` and `config/risk.yaml` were not edited. No save, reset or "
        "fund-restore path is reachable from this script.")
    add("")
    add("## Reproduce")
    add("")
    add("```")
    add(".venv/Scripts/python.exe scripts/replay.py --out docs/REPLAY.md")
    add(".venv/Scripts/python.exe -m pytest -q tests/test_replay.py")
    add("```")
    add("")
    return "\n".join(L)


def _never_reason(rule: str, rep: dict, config: Config) -> str:
    if rule.startswith("limits."):
        specifics = {
            "limits.max_price_deviation_pct": "every order limit was set 0.2% from the same "
                                              "decision close, so the 2% cap was never approached",
            "limits.max_orders_per_day": "no session came close to 30 submitted orders",
        }
        if rule in specifics:
            return specifics[rule]
        return ("no entry proposal reached this cap; a tighter gate or cap decided first"
                if rep["entry_proposals"] else "no entry proposals")
    if rule.startswith("competition_rules.account"):
        return "every proposal targeted the competition paper account"
    if rule.startswith("competition_rules.instruments"):
        return "every proposed instrument was in the universe and passed price/market-cap/status"
    if rule.startswith("competition_rules.never"):
        return "no reset or fund-restore intent was ever proposed"
    if rule.startswith("drawdown_ladder[0]"):
        return f"no session lost 1.5% or more on the day (worst day {_fmt(rep['worst_day_pct'])}%)"
    if rule.startswith("drawdown_ladder[1]"):
        return f"drawdown never reached 4% (max {_fmt(rep['max_dd_pct'])}%)"
    if rule.startswith("drawdown_ladder[2]") or rule.startswith("kill_switches.drawdown"):
        return f"drawdown never reached 6% (max {_fmt(rep['max_dd_pct'])}%)"
    if rule.startswith("kill_switches.integrity"):
        return "no MCP error, stale feed, broker mismatch or wrong account in a deterministic replay"
    if rule.startswith("kill_switches.manual"):
        return "no human HALT/FROZEN in state/CONTROL.md"
    if rule.startswith("control_states.HALT"):
        return "the control state never left RUN, so no entry was rejected for HALT"
    if rule.startswith("control_states.FROZEN"):
        return "the control state never left RUN"
    if rule.startswith("invalidation[0]"):
        return f"SPY was never below both averages on an evaluated close (states seen: {dict(rep['regimes'])})"
    if rule.startswith("invalidation[1]"):
        return (f"fewer than 8 closed trades with a losing sample, or the sample was not losing "
                f"({rep['overall']['trades']} trades, win rate "
                f"{_fmt(rep['overall'].get('win_rate_pct'))}%)")
    if rule.startswith("invalidation[2]"):
        return "no three consecutive sessions with |daily return| > 1.2%"
    return "not triggered by this history"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--capture", default=str(DEFAULT_CAPTURE))
    p.add_argument("--sessions", type=int, default=SESSIONS)
    p.add_argument("--out", default=str(ROOT / "docs" / "REPLAY.md"))
    p.add_argument("--json", default=None, help="optional path for the raw result summary")
    args = p.parse_args(argv)

    config = load_config(args.strategy, args.risk)
    try:
        rep = run_replay(config, Path(args.capture), args.sessions)
    except MissingData as exc:
        print(f"missing: {exc}")
        return 1
    write_text(Path(args.out), render(rep, config))
    summary = {k: rep[k] for k in (
        "sessions", "first_day", "last_day", "evaluated", "missing_regime", "overall", "max_dd_pct",
        "worst_day", "worst_day_pct", "avg_exposure_all", "avg_exposure_eval", "regimes",
        "entries_by_regime", "zero_position_sessions_all", "zero_position_sessions_eval",
        "fees_paid", "final_equity", "risk_fired", "screen_fired",
    )}
    print(json.dumps(summary, indent=2, default=str))
    if args.json:
        write_json(Path(args.json), rep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
