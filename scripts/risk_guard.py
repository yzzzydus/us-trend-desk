"""risk-guard skill: (proposed orders, ledger, equity, config) -> APPROVE / RESIZE / REJECT.

Pure and deterministic: no I/O, no clock, no model call. Every threshold is read from
config/risk.yaml; rule wording that cannot be parsed raises instead of guessing.

The effective risk multiplier is recomputed by assess() on every run from current state
(probation x drawdown ladder x invalidation, floored at runtime.risk_multiplier_floor).
That computed value is the single source for sizing; the copy in state/ledger.json is a
record only and is never read back.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_CEILING
from typing import Any

from check_universe import parse_thresholds
from desk_common import ticker_group
from load_config import PROHIBITED_ACCOUNTS, Config
from order_executor import fee_for
from signal_engine import below_both_rule

SEVERITY = {"RUN": 0, "HALT": 1, "FROZEN": 2}
MISSING_PREV_CLOSE = "missing: previous session close equity"
SIZING_RULE = (r"shares = floor\(equity_usd \* risk_pct% \* risk_multiplier \* regime_multiplier"
               r" / \(stop_atr_multiple \* atr(\d+)\)\)")
RECOVERY_KEYS = ("cooldown_sessions", "recover_dd_pct", "recover_multiplier")
GUARD_PHASES = ("normal", "cooldown", "reduced")


@dataclass
class Context:
    run: str
    session_date: date
    account_id: str
    quotes: dict[str, dict]
    stale: dict[str, bool]
    control_state: str = "RUN"
    regime_state: str = "above_both"
    cash: float = 0.0
    prev_close_equity: float | None = None
    daily_returns_pct: list[float] = field(default_factory=list)
    mcp_errors: int = 0
    broker_positions: dict[str, float] | None = None
    probation_multiplier: float | None = None
    calendar_block_entries: str | None = None
    orders_today: int = 0
    check_staleness: bool = True  # False only for runs that can place no orders


@dataclass
class Assessment:
    control_state: str
    risk_multiplier: float
    entries_allowed: bool
    entry_block_rule: str | None
    stop_atr_multiple: float
    dd_pct: float
    day_pnl_pct: float | None
    peak_equity: float
    flatten_all: bool
    cancel_entries: bool
    escalate: bool
    rules_fired: list[str]
    defensive_only: bool = False
    defensive_rule: str | None = None
    dd_guard_phase: str = "normal"
    dd_guard_cooldown_remaining: int = 0
    dd_guard_armed: bool = True
    dd_guard_last_session: str | None = None


@dataclass
class Verdict:
    ticker: str
    intent: str
    side: str
    decision: str
    shares: int
    requested_shares: int
    limit_price: float | None
    stop: float | None
    rule: str | None
    approval_id: str | None = None
    proposal: dict = field(default_factory=dict)


# --- rule parsing -------------------------------------------------------------------------

def _fail(label: str, text: Any) -> ValueError:
    return ValueError(f"cannot parse risk.yaml {label}: {text!r}")


def parse_trigger(text: str) -> tuple[str, str, float]:
    m = re.fullmatch(r"\s*(day_pnl|dd)\s*(<=|>=)\s*(-?[0-9.]+)%\s*", text)
    if not m:
        raise _fail("trigger", text)
    return m.group(1), m.group(2), float(m.group(3))


def parse_action(text: str) -> dict:
    action: dict[str, Any] = {}
    if text.strip() == "KILL":
        action["kill"] = True
    if m := re.search(r"risk_multiplier x ([0-9.]+)", text):
        action["multiplier"] = float(m.group(1))
    if "no_new_entries" in text or "stop new entries" in text:
        action["block_entries"] = True
    if m := re.search(r"stops tightened to ([0-9.]+) ATR", text):
        action["stop_atr"] = float(m.group(1))
    if "escalate to human" in text:
        action["escalate"] = True
    if "defensive_assets only" in text:
        action["regime_rule"] = True
    if not action:
        raise _fail("action", text)
    return action


def _cmp(value: float | None, op: str, threshold: float) -> bool:
    if value is None:
        return False
    return value <= threshold if op == "<=" else value >= threshold


def _set_state(text: str, label: str) -> str:
    m = re.search(r"set (HALT|FROZEN)", text)
    if not m:
        raise _fail(label, text)
    return m.group(1)


def sizing_atr_len(risk: dict) -> int:
    m = re.fullmatch(SIZING_RULE, risk["per_trade"]["sizing"].strip())
    if not m:
        raise _fail("per_trade.sizing", risk["per_trade"]["sizing"])
    return int(m.group(1))


# --- drawdown guard state -----------------------------------------------------------------

def recovery_params(rung: dict) -> dict | None:
    """The optional recovery keys of a ladder rung, or None for a plain rung."""
    present = [k for k in RECOVERY_KEYS if k in rung]
    if not present:
        return None
    if len(present) != len(RECOVERY_KEYS):
        raise _fail("drawdown_ladder recovery keys", rung)
    return {
        "cooldown_sessions": int(rung["cooldown_sessions"]),
        "recover_dd_pct": float(rung["recover_dd_pct"]),
        "recover_multiplier": float(rung["recover_multiplier"]),
    }


def guard_state(ledger: dict) -> tuple[str, int, bool, str | None]:
    """The drawdown-guard phase stored in the ledger, normalized to a safe default."""
    doc = ledger.get("drawdown_guard")
    if not isinstance(doc, dict):
        return "normal", 0, True, None
    phase = doc.get("phase") if doc.get("phase") in GUARD_PHASES else "normal"
    remaining = doc.get("cooldown_remaining")
    if not isinstance(remaining, int) or isinstance(remaining, bool) or remaining < 0:
        remaining = 0
    armed = doc.get("armed") if isinstance(doc.get("armed"), bool) else True
    last = doc.get("last_session") if isinstance(doc.get("last_session"), str) else None
    return phase, remaining, armed, last


def guard_record(a: Assessment) -> dict:
    return {
        "phase": a.dd_guard_phase,
        "cooldown_remaining": a.dd_guard_cooldown_remaining,
        "armed": a.dd_guard_armed,
        "last_session": a.dd_guard_last_session,
    }


def step_drawdown_guard(dd: float, today: str, index: int, trigger: float, rung: dict,
                        props: dict, phase: str, remaining: int, armed: bool, last: str | None,
                        fired: list[str]) -> dict:
    """Step the cooldown/recovery machine once per session.

    remaining counts blocked sessions still ahead: the trigger session is blocked session 1,
    the next session is session 2. A fresh crossing restarts the cooldown only when dd had
    come back below the trigger (or the state had cleared); staying at or above it does not.
    """
    rule = f"drawdown_ladder[{index}]"
    params = recovery_params(rung)
    assert params is not None
    stepped = last == today
    block, stop_atr, multiplier, started = False, None, 1.0, False

    if phase != "normal" and dd <= params["recover_dd_pct"]:
        phase, remaining, armed = "normal", 0, True
        fired.append(f"{rule}:recovered")
    elif armed and dd >= trigger and not (stepped and phase == "cooldown"):
        phase = "cooldown"
        remaining = max(params["cooldown_sessions"] - 1, 0)
        armed = False
        block = True
        stop_atr = float(props["stop_atr"])
        fired.append(f"{rule}:cooldown-start")
        started = True

    if not started:
        if phase == "cooldown" and remaining <= 0 and not stepped:
            phase, remaining = "reduced", 0
            fired.append(f"{rule}:cooldown-end")
        if phase == "cooldown":
            block = True
            stop_atr = float(props["stop_atr"])
            fired.append(f"{rule}:cooldown")
            if not stepped:
                remaining -= 1
                if remaining <= 0:
                    phase, remaining = "reduced", 0
                    fired.append(f"{rule}:cooldown-end")
        elif phase == "reduced":
            multiplier = params["recover_multiplier"]
            fired.append(f"{rule}:reduced")

    if not stepped:
        if dd < trigger:
            armed = True
        last = today

    return {"phase": phase, "remaining": remaining, "armed": armed, "last": last,
            "block": block, "stop_atr": stop_atr, "multiplier": multiplier}


# --- portfolio helpers --------------------------------------------------------------------

def order_fee(config: Config, side: str, shares: float) -> float:
    return fee_for(config, side, shares)


def size_entry(equity: float, atr: float, risk_multiplier: float, regime_multiplier: float,
               stop_atr_multiple: float, config: Config) -> int:
    sizing_atr_len(config.risk)
    risk_usd = equity * config.risk["per_trade"]["risk_pct"] / 100 * risk_multiplier * regime_multiplier
    if atr <= 0 or risk_usd <= 0:
        return 0
    return math.floor(risk_usd / (stop_atr_multiple * atr))


def minimum_order_shares(price: float, config: Config, *, remaining_multiplier: float = 1.0) -> int:
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        raise ValueError("missing: positive finite quote for minimum order sizing")
    if (isinstance(remaining_multiplier, bool) or not isinstance(remaining_multiplier, (int, float))
            or not math.isfinite(remaining_multiplier) or not 0 < remaining_multiplier <= 1):
        raise ValueError("missing: remaining size multiplier in (0, 1]")
    minimum = Decimal(str(config.risk["limits"]["min_order_notional_usd"]))
    final_shares = (minimum / Decimal(str(price))).to_integral_value(rounding=ROUND_CEILING)
    # Round the final quantity first because the guard floors the reduced quantity.
    return int((final_shares / Decimal(str(remaining_multiplier))).to_integral_value(rounding=ROUND_CEILING))


def position_heat(pos: dict, price: float) -> float:
    return max(0.0, (price - pos["stop"]) * pos["shares"])


def approval_id(ctx: Context, prop: dict, shares: int) -> str:
    raw = f"{ctx.session_date}|{ctx.run}|{prop['ticker']}|{prop['side']}|{shares}|{prop.get('limit_price')}"
    return f"{ctx.session_date:%Y%m%d}-{ctx.run}-{prop['ticker']}-{hashlib.sha256(raw.encode()).hexdigest()[:10]}"


def closed_trade_stats(ledger: dict) -> tuple[int, float, float]:
    trades = ledger.get("closed_trades", [])
    if not trades:
        return 0, 0.0, 0.0
    wins = sum(1 for t in trades if t["pnl_net"] > 0)
    return len(trades), wins / len(trades) * 100, sum(t["r_multiple"] for t in trades) / len(trades)


def ledger_quantities(ledger: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for p in ledger.get("positions", []):
        out[p["ticker"]] = out.get(p["ticker"], 0) + p["shares"]
    return out


# --- assessment ---------------------------------------------------------------------------

def assess(ledger: dict, equity: float, config: Config, ctx: Context) -> Assessment:
    risk, strategy = config.risk, config.strategy
    fired: list[str] = []
    peak = max(float(ledger.get("peak_equity", strategy["accounts"]["starting_equity_usd"])), equity)
    dd = (peak - equity) / peak * 100 if peak > 0 else 0.0
    prev = ctx.prev_close_equity
    day_pnl = (equity / prev - 1) * 100 if isinstance(prev, (int, float)) and prev > 0 else None
    metrics = {"dd": dd, "day_pnl": day_pnl}

    multiplier = float(risk["runtime"]["risk_multiplier"])  # neutral base; the ledger copy is never read
    if ctx.probation_multiplier is not None:
        multiplier *= ctx.probation_multiplier
        fired.append("calendar.probation")
    block_rule = ctx.calendar_block_entries
    if block_rule:
        fired.append(block_rule)
    if day_pnl is None:
        fired.append(MISSING_PREV_CLOSE)
        block_rule = block_rule or MISSING_PREV_CLOSE
    stop_atr = float(strategy["exit"]["stop_atr_multiple"])
    state = ctx.control_state if ctx.control_state in SEVERITY else "FROZEN"
    if ctx.control_state != "RUN":
        fired.append(f"kill_switches.manual:{state}")
    flatten = cancel = escalate = False
    defensive_only, defensive_rule = False, None

    def escalate_to(new: str) -> None:
        nonlocal state
        if SEVERITY[new] > SEVERITY[state]:
            state = new

    recovery = None
    for i, rung in enumerate(risk["drawdown_ladder"]):
        metric, op, threshold = parse_trigger(rung["trigger"])
        if recovery_params(rung) is not None:
            if metric != "dd" or op != ">=":
                raise _fail("drawdown_ladder recovery trigger", rung["trigger"])
            if recovery is not None:
                raise _fail("drawdown_ladder recovery keys", "more than one recovery rung")
            props = parse_action(rung["action"])
            if not props.get("block_entries") or "stop_atr" not in props:
                raise _fail("drawdown_ladder recovery action", rung["action"])
            recovery = (i, rung, threshold, props)
            continue
        if not _cmp(metrics[metric], op, threshold):
            continue
        action = parse_action(rung["action"])
        fired.append(f"drawdown_ladder[{i}]:{rung['trigger']}")
        multiplier *= action.get("multiplier", 1.0)
        if action.get("block_entries"):
            block_rule = block_rule or f"drawdown_ladder[{i}]"
        if "stop_atr" in action:
            stop_atr = min(stop_atr, action["stop_atr"])
        if action.get("kill"):
            flatten = cancel = True

    phase, remaining, armed, last_session = guard_state(ledger)
    if recovery is not None:
        i, rung, threshold, props = recovery
        if _cmp(dd, ">=", threshold):
            fired.append(f"drawdown_ladder[{i}]:{rung['trigger']}")
        effects = step_drawdown_guard(dd, ctx.session_date.isoformat(), i, threshold, rung,
                                      props, phase, remaining, armed, last_session, fired)
        phase, remaining = effects["phase"], effects["remaining"]
        armed, last_session = effects["armed"], effects["last"]
        if effects["block"]:
            block_rule = block_rule or f"drawdown_ladder[{i}]"
        if effects["stop_atr"] is not None:
            stop_atr = min(stop_atr, effects["stop_atr"])
        multiplier *= effects["multiplier"]

    ks = risk["kill_switches"]
    metric, op, threshold = parse_trigger(ks["drawdown"]["when"])
    if _cmp(metrics[metric], op, threshold):
        fired.append("kill_switches.drawdown")
        flatten = cancel = True
        escalate_to(_set_state(ks["drawdown"]["do"], "kill_switches.drawdown.do"))

    integrity_state = _set_state(ks["integrity"]["do"], "kill_switches.integrity.do")
    for cond in ks["integrity"]["when"]:
        if m := re.fullmatch(r"mcp_errors_in_run >= (\d+)", cond):
            hit = ctx.mcp_errors >= int(m.group(1))
        elif m := re.fullmatch(r"([A-Z]+) quote or half the universe stale", cond):
            stale_n = sum(1 for t in strategy["universe"] if ctx.stale.get(t, True))
            hit = ctx.check_staleness and (
                ctx.stale.get(m.group(1), True) or stale_n >= len(strategy["universe"]) * 0.5)
        elif cond == "broker_positions != ledger":
            hit = ctx.broker_positions is not None and {
                k: v for k, v in ctx.broker_positions.items() if v} != ledger_quantities(ledger)
        elif cond == "account is not the competition account":
            hit = ctx.account_id != config.account_id or ctx.account_id in PROHIBITED_ACCOUNTS
        else:
            raise _fail("kill_switches.integrity.when", cond)
        if hit:
            fired.append(f"kill_switches.integrity:{cond}")
            escalate_to(integrity_state)

    for i, rule in enumerate(risk["invalidation"]):
        cond, action = rule["if"], parse_action(rule["then"])
        if m := re.fullmatch(r"([A-Z]+) below both moving averages", cond):
            hit = m.group(1) == strategy["gauge"] and ctx.regime_state == "below_both"
        elif m := re.fullmatch(r"closed_trades >= (\d+) and win_rate < ([0-9.]+)% and avg_r < (-?[0-9.]+)", cond):
            n, win, avg_r = closed_trade_stats(ledger)
            hit = n >= int(m.group(1)) and win < float(m.group(2)) and avg_r < float(m.group(3))
        elif m := re.fullmatch(r"abs\(daily return\) > ([0-9.]+)% for (\d+) sessions running", cond):
            k = int(m.group(2))
            recent = ctx.daily_returns_pct[-k:]
            hit = len(recent) == k and all(abs(r) > float(m.group(1)) for r in recent)
        else:
            raise _fail("invalidation.if", cond)
        if not hit:
            continue
        fired.append(f"invalidation[{i}]:{cond}")
        multiplier *= action.get("multiplier", 1.0)
        if action.get("block_entries"):
            block_rule = block_rule or f"invalidation[{i}]"
        if action.get("regime_rule"):
            defensive_only = True
            defensive_rule = defensive_rule or f"invalidation[{i}]"
        escalate = escalate or bool(action.get("escalate"))

    multiplier = max(multiplier, float(risk["runtime"]["risk_multiplier_floor"]))
    if state != "RUN":
        block_rule = block_rule or f"control_states.{state}"
    return Assessment(
        control_state=state, risk_multiplier=multiplier, entries_allowed=block_rule is None,
        entry_block_rule=block_rule, stop_atr_multiple=stop_atr, dd_pct=dd, day_pnl_pct=day_pnl,
        peak_equity=peak, flatten_all=flatten, cancel_entries=cancel, escalate=escalate,
        rules_fired=fired, defensive_only=defensive_only, defensive_rule=defensive_rule,
        dd_guard_phase=phase, dd_guard_cooldown_remaining=remaining,
        dd_guard_armed=armed, dd_guard_last_session=last_session,
    )


# --- order evaluation ---------------------------------------------------------------------

def evaluate(proposals: list[dict], ledger: dict, equity: float, config: Config, ctx: Context,
             assessment: Assessment | None = None) -> tuple[Assessment, list[Verdict]]:
    a = assessment or assess(ledger, equity, config, ctx)
    limits, strategy = config.risk["limits"], config.strategy
    min_price, min_mcap = parse_thresholds(config.risk)
    positions = list(ledger.get("positions", []))
    held_qty = ledger_quantities(ledger)
    open_tickers = set(held_qty)
    cluster_count: dict[str, int] = {}
    sector_value: dict[str, float] = {}
    heat = 0.0
    heat_missing = False
    for p in positions:
        c = ticker_group(p["ticker"], strategy["clusters"])
        cluster_count[c] = cluster_count.get(c, 0) + 1
        last = (ctx.quotes.get(p["ticker"]) or {}).get("last_price")
        if not isinstance(last, (int, float)):
            heat_missing = True
            continue
        s = ticker_group(p["ticker"], strategy["sectors"])
        sector_value[s] = sector_value.get(s, 0.0) + last * p["shares"]
        heat += position_heat(p, last)
    cash = ctx.cash
    orders = ctx.orders_today
    verdicts: list[Verdict] = []
    defensive_cluster, defensive_half = below_both_rule(strategy) if a.defensive_only else (None, None)

    for prop in proposals:
        ticker, side, intent = prop["ticker"], prop["side"], prop["intent"]
        requested = int(prop.get("shares", 0))
        limit_px = prop.get("limit_price")

        def out(decision: str, rule: str | None, shares: int = 0) -> Verdict:
            v = Verdict(ticker, intent, side, decision, shares, requested, limit_px, prop.get("stop"), rule,
                        approval_id(ctx, prop, shares) if decision != "REJECT" else None, prop)
            verdicts.append(v)
            return v

        if ctx.account_id != config.account_id or ctx.account_id in PROHIBITED_ACCOUNTS:
            out("REJECT", "competition_rules.account"); continue
        if intent in ("RESET", "FUND_RESTORE"):
            out("REJECT", "competition_rules.never"); continue
        if a.control_state == "FROZEN":
            out("REJECT", "control_states.FROZEN"); continue
        if ticker not in strategy["universe"]:
            out("REJECT", "competition_rules.instruments"); continue
        quote = ctx.quotes.get(ticker) or {}
        last = quote.get("last_price")
        if not isinstance(last, (int, float)) or not isinstance(limit_px, (int, float)):
            out("REJECT", "missing: quote or limit price"); continue
        if orders >= limits["max_orders_per_day"]:
            out("REJECT", "limits.max_orders_per_day"); continue
        if abs(limit_px / last - 1) * 100 > limits["max_price_deviation_pct"]:
            out("REJECT", "limits.max_price_deviation_pct"); continue
        if requested <= 0:
            out("REJECT", "missing: shares"); continue

        if side == "SELL":
            have = held_qty.get(ticker, 0)
            if have <= 0:
                out("REJECT", "long_only: nothing to sell"); continue
            shares = min(requested, int(have))
            v = out("APPROVE" if shares == requested else "RESIZE", None if shares == requested else "position_size", shares)
            held_qty[ticker] = have - v.shares
            cash += v.shares * limit_px - order_fee(config, "SELL", v.shares)
            orders += 1
            continue

        mcap = quote.get("total_market_val")
        if last < min_price or not isinstance(mcap, (int, float)) or mcap < min_mcap or quote.get("sec_status") != "NORMAL":
            out("REJECT", "competition_rules.instruments"); continue
        if not a.entries_allowed:
            out("REJECT", a.entry_block_rule); continue
        if a.defensive_only and ticker_group(ticker, strategy["clusters"]) != defensive_cluster:
            out("REJECT", a.defensive_rule); continue
        if ctx.stale.get(ticker, True):
            out("REJECT", "data.max_quote_age_min"); continue
        if heat_missing:
            out("REJECT", "missing: quote for an open position"); continue
        if ticker in open_tickers:
            out("REJECT", "already_held"); continue
        if len(open_tickers) >= limits["max_positions"]:
            out("REJECT", "limits.max_positions"); continue
        cluster = ticker_group(ticker, strategy["clusters"])
        if cluster_count.get(cluster, 0) >= limits["max_cluster_positions"]:
            out("REJECT", "limits.max_cluster_positions"); continue
        stop = prop["stop"]
        per_share_risk = limit_px - stop
        if per_share_risk <= 0:
            out("REJECT", "missing: stop below entry"); continue
        sector = ticker_group(ticker, strategy["sectors"])
        fee = order_fee(config, "BUY", requested)
        caps = []
        if a.defensive_only:
            applied = prop.get("regime_multiplier")
            applied = float(applied) if isinstance(applied, (int, float)) and applied > 0 else 1.0
            caps.append((a.defensive_rule, math.floor(requested * defensive_half / applied)))
        caps += [
            ("limits.max_position_pct", math.floor(equity * limits["max_position_pct"] / 100 / limit_px)),
            ("limits.max_order_notional_usd", math.floor(limits["max_order_notional_usd"] / limit_px)),
            ("limits.max_sector_pct", math.floor((equity * limits["max_sector_pct"] / 100 - sector_value.get(sector, 0.0)) / limit_px)),
            ("limits.max_portfolio_heat_pct", math.floor((equity * limits["max_portfolio_heat_pct"] / 100 - heat) / per_share_risk)),
            ("limits.min_cash_pct", math.floor((cash - fee - equity * limits["min_cash_pct"] / 100) / limit_px)),
        ]
        shares, rule = requested, None
        for name, cap in caps:
            if cap < shares:
                shares, rule = max(cap, 0), name
        if shares * limit_px < limits["min_order_notional_usd"]:
            out("REJECT", "limits.min_order_notional_usd" if rule is None else f"limits.min_order_notional_usd after {rule}")
            continue
        out("APPROVE" if rule is None else "RESIZE", rule, shares)
        open_tickers.add(ticker)
        cluster_count[cluster] = cluster_count.get(cluster, 0) + 1
        sector_value[sector] = sector_value.get(sector, 0.0) + shares * limit_px
        heat += shares * per_share_risk
        cash -= shares * limit_px + order_fee(config, "BUY", shares)
        orders += 1
    return a, verdicts
