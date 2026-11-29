"""One entry point: scripts/run_cycle.py --run {pre_market|us_open|us_mid|us_close|daily_review} [--dry-run]

Chains market-data -> signal-engine -> risk-guard (-> order-executor tickets), writes
state/candidates.json and state/approved_orders.json, and enforces the strategy.yaml
calendar itself. state/runs.json, keyed by New York session date + run name, makes a
duplicate trigger a no-op. Live runs also write state/run_summary.json, a compact
result the seats read instead of candidates.json or the frozen scripts. A dry run
writes only candidates.json and approved_orders.json.

Exit codes: 0 done (or nothing to do), 1 missing data, 2 config error, 3 FROZEN.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import asdict, dataclass, replace
import os
from datetime import date, datetime
from pathlib import Path
from typing import Callable

import dashboard_report
import ledger_rebuild
import nlv
import post_mortem
import outlook
import sync_memory
from desk_common import (
    DASHBOARD_DIR, DATA_DIR, LOGS_DIR, STATE_DIR, MissingData, is_trading_day, parse_now, read_json,
    session_date, tickers_arg, ts_sgt, write_json,
)
from equity import account_equity
from exits import entry_limit, plan_exits
from load_config import RISK_PATH, STRATEGY_PATH, Config, ConfigError, load_config
from market_data import ingest, quote_ages, write_bars_cache, write_cache
from order_executor import build_tickets, pending_from_tickets, reconcile
from risk_guard import SEVERITY, Context, assess, evaluate, guard_record, order_fee, size_entry
from signal_engine import load_catalysts, load_skeptic_votes, parse_params, regime, score_all, screen_entries
from trade_journal import (
    append_decisions, append_equity, append_fills, daily_closes, daily_returns_pct, participation_status,
)

RUNS = ("pre_market", "us_open", "us_mid", "us_close", "daily_review")
ORDER_RUNS = {"us_open", "us_mid", "us_close"}
SCREEN_RUNS = {"pre_market", "us_open"}


def equity_row(stamp, today, run, eq, a):
    return {"ts_sgt": stamp, "session_date": today.isoformat(), "run": run, "equity": eq["equity"],
            "cash": eq["cash"], "source": eq["source"], "peak_equity": a.peak_equity, "dd_pct": a.dd_pct,
            "risk_multiplier": a.risk_multiplier, "control_state": a.control_state}


LEDGER_DEFAULTS = {
    "positions": [], "pending_orders": [], "closed_trades": [], "realized_pnl": 0.0, "fees_paid": 0.0,
    "orders_by_date": {}, "flatten_pending": False, "last_exit_dates": {},
    "drawdown_guard": {"phase": "normal", "cooldown_remaining": 0, "armed": True,
                       "last_session": None},
}
MIN_NOTIONAL = "limits.min_order_notional_usd"


@dataclass(frozen=True)
class Paths:
    state: Path
    logs: Path
    raw: Path
    dashboard: Path
    cache: Path | None = None
    bars_cache: Path | None = None
    memory_root: Path | None = None
    sync: bool = False


def run_key(today: date, run: str) -> str:
    return f"{today.isoformat()}:{run}"


def load_ledger(path: Path, config: Config) -> dict:
    doc = read_json(path, default={"peak_equity": config.strategy["accounts"]["starting_equity_usd"]})
    out = {**{k: (v.copy() if isinstance(v, (list, dict)) else v) for k, v in LEDGER_DEFAULTS.items()}, **doc}
    out.setdefault("peak_equity", config.strategy["accounts"]["starting_equity_usd"])
    return out


def load_broker_snapshot(path: Path, config: Config, key: str, label: str) -> dict:
    """A broker snapshot is only valid for the run it was fetched for."""
    doc = read_json(path, default={})
    if str(doc.get("acc_id")) != config.account_id:
        raise MissingData(f"broker {label} for the competition account")
    if doc.get("run_key") != key:
        raise MissingData(f"broker {label} is from {doc.get('run_key') or 'an unknown run'}; "
                          f"refresh it at the start of {key}")
    try:
        stamp = datetime.fromisoformat(str(doc.get("fetched_at")).replace("Z", "+00:00"))
    except ValueError:
        stamp = None
    if stamp is None or stamp.tzinfo is None:
        raise MissingData(f"broker {label} has no valid fetched_at")
    return doc


def read_control(path: Path) -> str:
    """One word. A missing or unreadable file is treated as FROZEN."""
    try:
        word = Path(path).read_text(encoding="utf-8").strip().upper()
    except FileNotFoundError:
        return "FROZEN"
    return word if word in SEVERITY else "FROZEN"


def calendar_today(strategy: dict, today: date) -> dict:
    cal = strategy["calendar"]
    return {
        "in_window": cal["window"]["start"] <= today <= cal["window"]["end"],
        "trading_day": is_trading_day(today, strategy),
        "half_day": today in set(cal["us_half_day"]),
        "final_day": today == cal["final_day"],
        "flatten": today == cal["flatten_all"],
        "probation": cal["probation"]["risk_multiplier"] if today == cal["probation"]["date"] else None,
        "blocked_clusters": sorted({c for b in cal["event_blocks"] if b["date"] == today for c in b["block_clusters"]}),
    }


def config_version(config: Config) -> str:
    raw = json.dumps([config.strategy, config.risk], sort_keys=True, default=str)
    return f"{config.strategy['version']}-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"


def _action(v, ticket: dict | None) -> tuple[str, str | None]:
    if v.decision == "REJECT":
        return ("SKIP" if (v.rule or "").startswith(MIN_NOTIONAL) else "REJECT"), v.rule
    if ticket and ticket["status"] == "refused":
        return "REJECT", f"order_executor: {ticket['reason']}"
    if v.decision == "RESIZE":
        return "RESIZE", v.rule
    return ("ENTER" if v.side == "BUY" else "EXIT"), v.proposal.get("exit_type") if v.side == "SELL" else None


SUMMARY_NAME = "run_summary.json"
SUMMARY_ROW_KEYS = ("ticker", "action", "technical_score", "catalyst_score", "catalyst_label",
                    "rule_fired", "last_price", "atr", "limit_price", "sized_shares", "skeptic_vote")


def summary_row(row: dict) -> dict:
    return {k: row.get(k) for k in SUMMARY_ROW_KEYS}


def summary_verdict(v, ticket: dict | None) -> dict:
    act, rule = _action(v, ticket)
    return {"ticker": v.ticker, "side": v.side, "decision": v.decision, "action": act, "rule": rule,
            "shares": v.shares, "requested_shares": v.requested_shares, "limit_price": v.limit_price,
            "stop": v.stop, "approval_id": v.approval_id,
            "ticket": None if ticket is None else ticket.get("status")}


def sync_now(paths: Paths, summary: dict, log: Callable[[str], None]) -> None:
    """Push persistent files to the Memory Store; a final failure is reported, never hidden."""
    if not paths.sync:
        return
    report = sync_memory.sync_from_env(paths.state, log=log)
    summary["memory_sync"] = report
    if not report.get("ok"):
        summary["warnings"].append("missing: memory sync")
        log(f"WARN missing: memory sync ({report.get('error')})")
    else:
        log(f"memory sync ok: {len(report.get('pushed') or [])} pushed, {report.get('skipped')} unchanged")


def finish(paths: Paths, summary: dict, code: int, status: str, log: Callable[[str], None]) -> int:
    """Live runs only: write the compact summary the seats read instead of the full artifacts."""
    summary.update(status=status, exit_code=code)
    try:
        write_json(paths.state / SUMMARY_NAME, summary)
    except (OSError, MissingData, ValueError) as exc:
        log(f"WARN run_summary: {exc}")
    return code


def cycle(run: str, *, dry_run: bool, config: Config, now: datetime, tickers: list[str], paths: Paths,
          mcp_errors: int = 0, log: Callable[[str], None] = print) -> int:
    strategy = config.strategy
    today = session_date(now, strategy)
    cal = calendar_today(strategy, today)
    key = run_key(today, run)
    stamp = ts_sgt(now)
    market = None
    market_outlook = None
    headline = f"{'DRY RUN' if dry_run else 'LIVE'} {run} | NY session {today} | {stamp} SGT | account {config.account_id}"
    if run != "pre_market":
        log(headline)
    summary = {
        "schema": 1, "run": run, "session_date": today.isoformat(), "dry_run": dry_run,
        "ts_sgt": stamp, "account": config.account_id, "config_version": config_version(config),
        "headline": headline, "status": "running", "exit_code": None, "warnings": [],
        "missing": [], "stale": [], "calendar": cal, "control_state": None, "regime": None,
        "equity": None, "assessment": None, "participation": None, "skeptic": None,
        "market_outlook": market_outlook, "mcp_errors": mcp_errors, "counts": {},
        "candidates": [], "skips": [], "exits": [], "verdicts": [],
        "post_mortem": None, "memory_sync": None,
    }

    if not cal["in_window"]:
        if not dry_run:
            log("calendar.window: outside the competition window; nothing to do")
            return 0
        log("WARN calendar.window: outside the competition window (dry run continues)")
    if not cal["trading_day"]:
        log(f"calendar.us_closed: US market closed on {today}; exiting early")
        return 0
    runs = read_json(paths.state / "runs.json", default=[])
    if any(r.get("key") == key for r in runs):
        if not dry_run:
            log(f"duplicate: {key} already ran; doing nothing")
            return 0
        log(f"WARN duplicate: {key} already ran live (dry run continues)")

    from order_completion import unfinished
    unresolved = unfinished(paths.state, (today.isoformat(), run, stamp) if not dry_run and run in ORDER_RUNS else None)
    if unresolved:
        log("UNRESOLVED: unfinished broker completion; no new entries or replay: " + ", ".join(unresolved))
        return 1
    control = read_control(paths.state / "CONTROL.md")
    ledger = load_ledger(paths.state / "ledger.json", config)
    params = parse_params(strategy, config.risk)
    universe = list(strategy["universe"])
    if run == "pre_market":
        try:
            market = ingest(paths.raw, universe, today, bars_cache_dir=paths.bars_cache)
            spy = regime(market["bars"].get(strategy["gauge"], []), strategy, params)
            market_outlook = outlook.from_market(strategy, spy, market["bars"], paths.raw, today)
        except MissingData as exc:
            market_outlook = {"label": "missing", "reason": str(exc), "informational_only": True}
        log(outlook.render(market_outlook))
        log(headline)
    try:
        market = market or ingest(paths.raw, universe, today, bars_cache_dir=paths.bars_cache)
    except MissingData as exc:
        log(f"missing: {exc}")
        return 1
    quotes, bars = market["quotes"], market["bars"]
    if not dry_run and paths.bars_cache is not None:
        write_bars_cache(paths.bars_cache, market, today)
    ages = quote_ages(quotes, universe, now, strategy["data"]["max_quote_age_min"])
    stale = {t: a["stale"] for t, a in ages.items()}
    summary["missing"] = list(market["missing"])
    summary["stale"] = sorted(t for t, s in stale.items() if s)
    summary["market_outlook"] = market_outlook
    log(f"snapshot {market['snapshot']} | stale {sum(stale.values())}/{len(universe)} "
        f"(limit {strategy['data']['max_quote_age_min']} min) | missing {market['missing'] or 'none'}")

    rec = {"ledger": ledger, "fills": [], "cancels": [], "errors": []}
    pending_entries = [o for o in ledger["pending_orders"] if o["side"] == "BUY"]
    if ledger["pending_orders"]:
        if os.environ.get("FTSD_RELAY_ORDERS"):
            # Broker evidence arrives after execute; the relay order phase owns working orders.
            log("relay: working orders are reconciled by the order phase")
        else:
            reports = read_json(paths.state / "order_reports.json", default={}).get("reports", {})
            rec = reconcile(ledger, reports, config, today)
    if rec["errors"]:
        for e in rec["errors"]:
            log(e)
        return 1
    ledger = {**rec["ledger"], "orders_by_date": dict(ledger["orders_by_date"])}
    participation = participation_status(strategy, paths.logs, today, run, rec["fills"])
    prefix = "WARN PARTICIPATION" if participation["warning"] else "Participation"
    log(f"{prefix}: {participation['count']}/{participation['target']} distinct tickers traded; "
        f"test trades {participation['test_trade_count']} (excluded); informational only, never force a trade")
    summary["participation"] = participation
    if participation["warning"]:
        summary["warnings"].append("PARTICIPATION")
    if participation["count"] == "missing":
        log(f"missing: {participation['reason']}")

    broker_cash, broker_positions = None, None
    if config.account_confirmed:
        try:
            pos = load_broker_snapshot(paths.state / "broker_positions.json", config, key, "positions")
            broker_cash = load_broker_snapshot(paths.state / "broker_cash.json", config, key, "cash")
        except MissingData as exc:
            log(f"missing: {exc}")
            return 1
        if not isinstance(pos.get("positions"), dict):
            log("missing: broker positions for the competition account")
            return 1
        broker_positions = pos["positions"]
    else:
        broker_cash = read_json(paths.state / "broker_cash.json", default={}) or None
    if not dry_run and paths.sync and broker_positions is not None and sync_memory.last_failed(paths.state):
        ledger, problems = ledger_rebuild.rebuild(ledger, broker_positions)
        if problems:
            (paths.state / "CONTROL.md").write_text("FROZEN\n", encoding="utf-8")
            summary["warnings"].append("ledger.rebuild_mismatch")
            log("FROZEN ledger.rebuild_mismatch: " + "; ".join(problems))
            return finish(paths, summary, 3, "frozen", log)
        write_json(paths.state / "ledger.json", ledger)
        summary["warnings"].append("ledger.rebuilt")
        log("ledger rebuilt from broker positions after a failed memory sync")
    try:
        eq = account_equity(config, ledger, quotes, broker_cash)
        reg = regime(bars.get(strategy["gauge"], []), strategy, params)
    except MissingData as exc:
        log(f"missing: {exc}")
        return 1
    signals = score_all(bars, universe, params)
    catalysts = load_catalysts(paths.state / "catalysts.json", today)

    start = strategy["accounts"]["starting_equity_usd"]
    closes = [(d, v) for d, v in daily_closes(paths.logs) if d < today.isoformat()]
    # Day P&L is measured from the previous session's close. Without one, use the first
    # broker mark recorded for this session; never substitute the starting equity.
    prev_close = closes[-1][1] if closes else (ledger.get("session_open") or {}).get(today.isoformat())
    if prev_close is None:
        prev_close = eq["equity"]
        ledger["session_open"] = {today.isoformat(): prev_close}
    ctx = Context(
        run=run, session_date=today, account_id=config.account_id, quotes=quotes, stale=stale,
        control_state=control, regime_state=reg["state"], cash=eq["cash"],
        prev_close_equity=prev_close,
        daily_returns_pct=daily_returns_pct([("start", start)] + closes), mcp_errors=mcp_errors,
        broker_positions=broker_positions, probation_multiplier=cal["probation"],
        calendar_block_entries="calendar.flatten_all" if cal["flatten"] else None,
        orders_today=int(ledger["orders_by_date"].get(today.isoformat(), 0)),
        check_staleness=run in ORDER_RUNS,
    )
    a = assess(ledger, eq["equity"], config, ctx)
    eq_note = f" (ledger {eq['ledger_equity']:.2f}, diff {eq['diff']:.2f})" if eq["diff"] is not None else ""
    day_note = f"{a.day_pnl_pct:.3f}%" if a.day_pnl_pct is not None else "missing"
    summary.update(
        control_state=a.control_state,
        regime={"state": reg["state"], "close": reg["close"], "ma_fast": reg["ma_fast"],
                "ma_slow": reg["ma_slow"], "as_of": reg["as_of"]},
        equity={"equity": eq["equity"], "cash": eq["cash"], "source": eq["source"],
                "ledger_equity": eq["ledger_equity"], "diff": eq["diff"], "peak": a.peak_equity,
                "dd_pct": a.dd_pct, "day_pnl_pct": a.day_pnl_pct,
                "risk_multiplier": a.risk_multiplier},
        assessment={"control_state": a.control_state, "rules_fired": a.rules_fired,
                    "escalate": a.escalate, "stop_atr_multiple": a.stop_atr_multiple,
                    "flatten_all": a.flatten_all, "cancel_entries": a.cancel_entries},
    )
    log(f"equity {eq['equity']:.2f} [{eq['source']}]{eq_note} | cash {eq['cash']:.2f} | peak {a.peak_equity:.2f} "
        f"| dd {a.dd_pct:.3f}% | day {day_note}")
    log(f"regime {reg['state']} (SPY {reg['close']:.2f} vs MA{params.ma_fast} {reg['ma_fast']:.2f} / "
        f"MA{params.ma_slow} {reg['ma_slow']:.2f}, bars to {reg['as_of']}) | risk multiplier {a.risk_multiplier:g} "
        f"| control {a.control_state} | rules fired: {', '.join(a.rules_fired) or 'none'}")

    if a.control_state == "FROZEN":
        verb = "FROZEN" if control == "FROZEN" else "would FREEZE"
        log(f"{verb}: no orders of any kind. Rules: {', '.join(r for r in a.rules_fired if 'integrity' in r or 'manual' in r)}")
        summary["warnings"].append("FROZEN")
        if dry_run:
            log("dry run: CONTROL.md not written; stopping")
            return 3
        (paths.state / "CONTROL.md").write_text("FROZEN\n", encoding="utf-8")
        log("CONTROL.md set to FROZEN; a human must clear it")
        append_equity(equity_row(stamp, today, run, eq, a), paths.logs)
        sync_now(paths, summary, log)
        return finish(paths, summary, 3, "frozen", log)

    flatten = (cal["flatten"] or a.flatten_all or a.cancel_entries
               or bool(ledger["flatten_pending"]))
    if a.cancel_entries:
        if run in ORDER_RUNS:
            log(f"kill: cancelling {len(pending_entries)} pending entry order(s); "
                "exits sent in this run")
        else:
            log("kill: pending entries cancelled; exits queued for the next order run")
    exit_props = []
    if run in ORDER_RUNS:
        exit_props, positions = plan_exits(ledger["positions"], quotes, signals, bars, catalysts, reg["state"],
                                           strategy, today, flatten=flatten, stop_atr_override=a.stop_atr_multiple)
        ledger["positions"] = positions
        # A working exit is reconciled (or cancelled as stale) by the order phase; re-proposing it
        # here would double the sell when both orders fill.
        working_exits = {o.get("trade_id") for o in ledger["pending_orders"] if o.get("side") == "SELL"}
        deferred = [p for p in exit_props if p["trade_id"] in working_exits]
        exit_props = [p for p in exit_props if p["trade_id"] not in working_exits]
        if deferred:
            log(f"waiting on {len(deferred)} working exit order(s); no duplicate exit")

    screen, entry_props = [], []
    eval_ctx = ctx
    # The skeptic gate guards live entries only. pre_market runs before the skeptic writes
    # its votes; that screen is research and never creates an order.
    skeptic = load_skeptic_votes(paths.state / "skeptic.json", today) if run == "us_open" else None
    summary["skeptic"] = None if skeptic is None else {"available": skeptic.available,
                                                       "votes": len(skeptic.votes)}
    if skeptic is not None and not skeptic.available:
        log("WARN skeptic: no votes for this session (state/skeptic.json missing, unreadable "
            "or from another session); every new entry is treated as WAIT")
        summary["warnings"].append("skeptic.missing")
    if run in SCREEN_RUNS:
        screen_ages = ages
        if run == "pre_market":
            # a plan, not an order: quotes are re-checked for age at us_open
            screen_ages = {t: {**ages[t], "stale": not isinstance((quotes.get(t) or {}).get("last_price"), (int, float))}
                           for t in universe}
            eval_ctx = replace(ctx, stale={t: s["stale"] for t, s in screen_ages.items()})
        screen = screen_entries({t: signals[t] for t in tickers}, quotes, screen_ages, reg, catalysts, ledger,
                                strategy, today, blocked_clusters=set(cal["blocked_clusters"]),
                                check_gap=run == "us_open", skeptic=skeptic)
        min_notional = config.risk["limits"]["min_order_notional_usd"]
        for row in screen:
            if row["action"] != "CANDIDATE":
                continue
            limit = entry_limit(row["last_price"], strategy)
            shares = size_entry(eq["equity"], row["atr"], a.risk_multiplier, row["regime_multiplier"],
                                a.stop_atr_multiple, config)
            row.update(limit_price=limit, sized_shares=shares)
            if shares * limit < min_notional:
                row.update(action="SKIP", rule_fired=MIN_NOTIONAL)
                continue
            entry_props.append({"ticker": row["ticker"], "side": "BUY", "intent": "ENTER", "shares": shares,
                                "limit_price": limit, "stop": round(limit - a.stop_atr_multiple * row["atr"], 2),
                                "atr": row["atr"], "stop_atr_multiple": a.stop_atr_multiple,
                                "regime_multiplier": row["regime_multiplier"],
                                "components": row["components"], "technical_score": row["technical_score"]})

    a, verdicts = evaluate(exit_props + entry_props, ledger, eq["equity"], config, eval_ctx, a)
    approved = [v for v in verdicts if v.decision in ("APPROVE", "RESIZE")]
    orders = [{**v.proposal, "shares": v.shares, "approval_id": v.approval_id} for v in approved]
    test_trade_ids = {p["trade_id"] for p in ledger["positions"] if p.get("test_fire")}
    for order in orders:
        if order.get("trade_id") in test_trade_ids:
            order["test_fire"] = True
    tickets = build_tickets(orders, config, quotes, now, dry_run=dry_run) if run in ORDER_RUNS else []
    by_approval = {t["approval_id"]: t for t in tickets}
    summary["counts"] = {
        "candidates": sum(1 for r in screen if r["action"] == "CANDIDATE"),
        "skips": sum(1 for r in screen if r["action"] == "SKIP"),
        "verdicts": len(verdicts),
        "approved": len(approved),
        "tickets_ready": sum(1 for t in tickets if t["status"] == "ready"),
        "tickets_dry_run": sum(1 for t in tickets if t["status"] == "dry_run"),
        "refused": sum(1 for t in tickets if t["status"] == "refused"),
        "exits": len(exit_props),
        "stale": sum(1 for s in stale.values() if s),
        "missing": len(market["missing"]),
    }
    summary["candidates"] = [summary_row(r) for r in screen if r["action"] == "CANDIDATE"][:8]
    summary["skips"] = [{"ticker": r["ticker"], "rule": r["rule_fired"]}
                        for r in screen if r["action"] == "SKIP"][:40]
    summary["exits"] = [{"ticker": p["ticker"], "reason": p.get("exit_type"), "shares": p.get("shares"),
                         "limit_price": p.get("limit_price"), "stop": p.get("stop")}
                        for p in exit_props[:10]]
    summary["verdicts"] = [summary_verdict(v, by_approval.get(v.approval_id)) for v in verdicts[:12]]
    if a.escalate:
        summary["warnings"].append("ESCALATE")

    write_json(paths.state / "candidates.json", {
        "session_date": today, "run": run, "dry_run": dry_run, "ts_sgt": stamp, "snapshot": market["snapshot"],
        "missing": market["missing"], "stale": sorted(t for t, s in stale.items() if s), "calendar": cal,
        "regime": reg, "equity": eq, "assessment": asdict(a), "escalate": a.escalate,
        "catalysts": "missing" if catalysts is None else "loaded",
        "skeptic": None if skeptic is None else {"available": skeptic.available, "votes": len(skeptic.votes)},
        "market_outlook": market_outlook, "participation": participation,
        "rows": screen, "exits": exit_props,
    })
    write_json(paths.state / "approved_orders.json", {
        "session_date": today, "run": run, "dry_run": dry_run, "ts_sgt": stamp,
        "orders_allowed": run in ORDER_RUNS,
        "verdicts": [{k: v for k, v in asdict(x).items() if k != "proposal"} for x in verdicts],
        "tickets": tickets, "cancels": rec["cancels"],
        "cancel_working_entries": bool(a.cancel_entries or flatten),
        "flatten": bool(flatten),
    })

    for row in screen:
        if row["action"] == "SKIP":
            log(f"  SKIP   {row['ticker']:<6} score {row['technical_score']} | {row['rule_fired']}")
    for v in verdicts:
        t = by_approval.get(v.approval_id)
        act, rule = _action(v, t)
        log(f"  {act:<6} {v.side} {v.ticker:<6} {v.shares}/{v.requested_shares} @ {v.limit_price} stop {v.stop}"
            f" | {rule or v.decision} | ticket {t['status'] if t else 'none'}")
    log(f"candidates {sum(1 for r in screen if r['action'] == 'CANDIDATE')} | verdicts {len(verdicts)} | "
        f"tickets ready {sum(1 for t in tickets if t['status'] == 'ready')} | dry-run tickets "
        f"{sum(1 for t in tickets if t['status'] == 'dry_run')} | refused {sum(1 for t in tickets if t['status'] == 'refused')}"
        f" | cancels {len(rec['cancels'])}")
    if a.escalate:
        log("ESCALATE to human: invalidation rule fired; new entries stopped")

    if run == "daily_review":
        pm = post_mortem.run(config, ledger, today.isoformat(), None if dry_run else paths.logs / "post_mortem")
        summary["post_mortem"] = {"trades": pm["report"]["overall"]["trades"], "change": pm["change"]}
        log(f"post-mortem: {pm['report']['overall']['trades']} closed trades | change proposed: {pm['change'] or 'none'}")

    if dry_run:
        log("dry run: ledger, runs.json, CONTROL.md and logs untouched")
        return 0

    _commit_live(run, today, stamp, now, config, paths, ledger, rec, a, eq, reg, signals, catalysts,
                 screen, verdicts, tickets, orders, by_approval, control, runs, key, market)
    sync_now(paths, summary, log)
    return finish(paths, summary, 0, "done", log)


def _commit_live(run, today, stamp, now, config, paths, ledger, rec, a, eq, reg, signals, catalysts,
                 screen, verdicts, tickets, orders, by_approval, control, runs, key, market) -> None:
    version = config_version(config)
    base = {"ts_sgt": stamp, "run": run, "regime": reg["state"], "config_version": version}
    by_row = {r["ticker"]: r for r in screen}
    records = []
    for row in screen:
        if row["action"] == "SKIP" and run == "us_open":
            records.append({**base, "ticker": row["ticker"], "action": "SKIP",
                            "technical_score": row["technical_score"], "components": row["components"],
                            "catalyst_score": row["catalyst_score"], "catalyst_reason": row["catalyst_reason"],
                            "catalyst_label": row["catalyst_label"], "catalyst_as_of": row["catalyst_as_of"],
                            "sources": row["sources"], "rule_fired": row["rule_fired"],
                            "skeptic_vote": row["skeptic_vote"], "skeptic_reason": row["skeptic_reason"]})
    for v in verdicts:
        act, rule = _action(v, by_approval.get(v.approval_id))
        sig = signals.get(v.ticker) or {}
        cat = (catalysts or {}).get(v.ticker) or {}
        row = by_row.get(v.ticker) or {}
        risk_usd = (v.shares * (v.limit_price - v.stop)
                    if v.side == "BUY" and v.shares and isinstance(v.limit_price, (int, float))
                    and isinstance(v.stop, (int, float)) else None)
        records.append({**base, "ticker": v.ticker, "action": act, "technical_score": sig.get("score"),
                        "components": sig.get("components"), "catalyst_score": cat.get("score"),
                        "catalyst_reason": cat.get("reason"), "catalyst_label": row.get("catalyst_label"),
                        "catalyst_as_of": row.get("catalyst_as_of"), "sources": cat.get("sources"),
                        "shares": v.shares, "price": v.limit_price, "stop": v.stop, "risk_usd": risk_usd,
                        "fees_usd": order_fee(config, v.side, v.shares) if v.shares else None,
                        "rule_fired": rule, "skeptic_vote": row.get("skeptic_vote"),
                        "skeptic_reason": row.get("skeptic_reason"), "approval_id": v.approval_id,
                        "trade_id": v.proposal.get("trade_id") or (v.approval_id if v.side == "BUY" else None)})
    for f in rec["fills"]:
        records.append({**base, "ticker": f["ticker"], "action": "ENTER" if f["side"] == "BUY" else "EXIT",
                        "shares": f["filled_qty"], "price": f["fill_price"], "stop": f.get("stop"),
                        "fees_usd": f["fee_usd"], "rule_fired": "fill", "approval_id": f["approval_id"],
                        "order_id": f["order_id"], "fill_price": f["fill_price"], "filled_qty": f["filled_qty"],
                        "trade_id": f["trade_id"]})
    append_decisions(records, paths.logs, session=today)
    if rec["fills"]:
        append_fills([{**f, "ts_sgt": stamp} for f in rec["fills"]], paths.logs)
    append_equity(equity_row(stamp, today, run, eq, a), paths.logs)

    new_pending = pending_from_tickets(tickets, orders, today, run)
    ledger["pending_orders"] = list(ledger["pending_orders"]) + new_pending
    ledger["orders_by_date"][today.isoformat()] = int(ledger["orders_by_date"].get(today.isoformat(), 0)) + len(new_pending)
    ledger["risk_multiplier"] = a.risk_multiplier  # record only: assess recomputes it next run
    ledger["peak_equity"] = a.peak_equity
    ledger["drawdown_guard"] = guard_record(a)
    ledger["flatten_pending"] = bool((a.flatten_all or a.cancel_entries or ledger["flatten_pending"])
                                     and ledger["positions"])
    write_json(paths.state / "ledger.json", ledger)
    if paths.cache is not None:
        write_cache(market, paths.cache, today=today)

    if SEVERITY[a.control_state] > SEVERITY[control]:
        (paths.state / "CONTROL.md").write_text(f"{a.control_state}\n", encoding="utf-8")
    last_run = {"key": key, "run": run, "session_date": today.isoformat(), "ts_sgt": stamp,
                "control_state": a.control_state, "rules_fired": a.rules_fired}
    write_json(paths.state / "runs.json", list(runs) + [last_run])

    if run == "daily_review":
        nlv_doc = nlv.build(config, paths.state, paths.logs, paths.raw.parent, now)
        write_json(paths.state / "nlv.json", nlv_doc)
        data = dashboard_report.build(config, ledger, market["quotes"], a.control_state, paths.logs,
                                      last_run, nlv_doc)
        dashboard_report.write(data, paths.dashboard)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run", required=True, choices=RUNS)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--tickers", default=None, help="comma list for new entries; default = universe")
    p.add_argument("--raw-dir", default=None, help="default data/raw/<NY session date>")
    p.add_argument("--state-dir", default=str(STATE_DIR))
    p.add_argument("--logs-dir", default=str(LOGS_DIR))
    p.add_argument("--dashboard-dir", default=str(DASHBOARD_DIR))
    p.add_argument("--bars-cache-dir", default=None, help="store-backed daily bars; default <state-dir>/market_data")
    p.add_argument("--now", default=None, help="ISO time with offset; default = now")
    p.add_argument("--mcp-errors", type=int, default=0,
                   help="final MCP failures after retries (not throttled attempts)")
    p.add_argument("--sync-memory", action="store_true",
                   help="push persistent files to the Memory Store at the end of the run")
    args = p.parse_args(argv)
    try:
        config = load_config(args.strategy, args.risk)
    except ConfigError as exc:
        print(f"FAIL: {len(exc.errors)} config error(s)")
        for e in exc.errors:
            print(f" - {e}")
        return 2
    now = parse_now(args.now)
    today = session_date(now, config.strategy)
    state_dir = Path(args.state_dir)
    paths = Paths(state=state_dir, logs=Path(args.logs_dir),
                  raw=Path(args.raw_dir) if args.raw_dir else DATA_DIR / "raw" / today.isoformat(),
                  dashboard=Path(args.dashboard_dir), cache=DATA_DIR / "cache",
                  bars_cache=Path(args.bars_cache_dir) if args.bars_cache_dir else state_dir / "market_data",
                  memory_root=sync_memory.root_from_env(),
                  sync=args.sync_memory or bool(os.environ.get("FTSD_MEMORY_STORE")))
    return cycle(args.run, dry_run=args.dry_run, config=config, now=now,
                 tickers=tickers_arg(args.tickers, config.strategy), paths=paths, mcp_errors=args.mcp_errors)


if __name__ == "__main__":
    sys.exit(main())
