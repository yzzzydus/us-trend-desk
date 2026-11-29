"""Synthetic stop and exit management (the paper API has no stop orders).

Evaluated at us_open, us_mid and us_close. Stops only ratchet up. Exit limit prices
sit entry.order.offset_pct below the last quote so they are marketable.
"""

from __future__ import annotations

import math
from datetime import date

from desk_common import sessions_between, ticker_group
from signal_engine import below_both_rule


def r_multiple(pos: dict, price: float) -> float:
    risk = pos["entry_price"] - pos["initial_stop"]
    return (price - pos["entry_price"]) / risk if risk > 0 else 0.0


def exit_limit(last: float, strategy: dict) -> float:
    return round(last * (1 - strategy["entry"]["order"]["offset_pct"] / 100), 2)


def entry_limit(last: float, strategy: dict) -> float:
    return round(last * (1 + strategy["entry"]["order"]["offset_pct"] / 100), 2)


def update_stop(pos: dict, last: float, highest_close: float, atr: float, strategy: dict,
                stop_atr_override: float | None) -> float:
    ex = strategy["exit"]
    stop = pos["stop"]
    if r_multiple(pos, last) >= ex["breakeven_at_r"]:
        stop = max(stop, pos["entry_price"])
    stop = max(stop, highest_close - ex["trail_atr_multiple"] * atr)
    if stop_atr_override is not None and stop_atr_override < ex["stop_atr_multiple"]:
        stop = max(stop, last - stop_atr_override * atr)
    return round(stop, 4)


def plan_exits(positions: list[dict], quotes: dict, signals: dict, bars: dict, catalysts: dict | None,
               regime_state: str, strategy: dict, today: date, *, flatten: bool,
               stop_atr_override: float | None) -> tuple[list[dict], list[dict]]:
    """Return (sell proposals, positions with updated stops). Missing quotes produce no order."""
    ex = strategy["exit"]
    defensive, _ = below_both_rule(strategy)
    proposals, updated = [], []
    for pos in positions:
        pos = dict(pos)
        ticker = pos["ticker"]
        last = (quotes.get(ticker) or {}).get("last_price")
        if not isinstance(last, (int, float)):
            pos["note"] = "missing: quote"
            updated.append(pos)
            continue
        sig = signals.get(ticker) or {}
        atr = sig.get("atr") or pos["atr"]
        closes = [b["close"] for b in bars.get(ticker, []) if b["date"] >= pos["entry_date"]]
        highest = max([pos.get("highest_close", pos["entry_price"])] + closes)
        prior_stop = pos["stop"]
        pos["highest_close"] = highest
        pos["stop"] = update_stop(pos, last, highest, atr, strategy, stop_atr_override)
        r_now = r_multiple(pos, last)
        held = sessions_between(date.fromisoformat(pos["entry_date"]), today, strategy)
        cat = (catalysts or {}).get(ticker) or {}
        reason, qty = None, pos["shares"]
        if flatten:
            reason = "flatten_all"
        elif last <= prior_stop:
            reason = "stop"
        elif isinstance(cat.get("score"), (int, float)) and cat["score"] < 0:
            reason = "negative_catalyst"
        elif regime_state == "below_both" and ticker_group(ticker, strategy["clusters"]) != defensive:
            reason = "regime_off"
        elif held >= ex["time_stop"]["sessions"] and r_now < ex["time_stop"]["min_r"]:
            reason = "time_stop"
        elif r_now >= ex["partial"]["at_r"] and not pos.get("partial_done"):
            reason, qty = "partial", math.floor(pos["shares"] * ex["partial"]["fraction"])
        if reason and qty > 0:
            proposals.append({"ticker": ticker, "side": "SELL", "intent": "EXIT", "shares": int(qty),
                              "limit_price": exit_limit(last, strategy), "stop": pos["stop"],
                              "exit_type": reason, "trade_id": pos["trade_id"], "r_now": r_now})
        updated.append(pos)
    return proposals, updated
