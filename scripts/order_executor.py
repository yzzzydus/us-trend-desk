"""order-executor skill: guarded paper-order tickets, cancels and fill reconciliation.

Python never talks to the broker. It emits `sim_trade_*` tickets that the trader agent
submits through the Moomoo MCP, then reconciles the order reports the trader saved
(status read once, never waited on). Live orders are refused while
accounts.competition_account_id is "unconfirmed". Only the competition paper account,
only the regular session, only limit orders. Stops are synthetic (see exits.py).
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_CEILING
from typing import Any

from desk_common import in_regular_session, ticker_group
from load_config import PROHIBITED_ACCOUNTS, RISK_PATH, STRATEGY_PATH, Config, ConfigError, load_config

LIVE_REFUSED = (
    'accounts.competition_account_id is "unconfirmed": live orders are refused; '
    "market data and dry runs only"
)
# API enums from docs/CAPABILITIES.md section 4; not trading parameters.
US_ACCOUNT_MARKET = 100
ORDER_TYPE_LIMIT = 1
ORDER_TYPE_MARKET = 3
SIDE = {"BUY": 1, "SELL": 2}
INTRADAY_ONLY = 1
# instruments.session -> order_trade_time_type. Only the configured regular session is
# mapped; 2 (pre/after) exists in the API and must never be emitted.
SESSION_TRADE_TIME_TYPE = {"regular": INTRADAY_ONLY}
FINAL_STATUSES = {"FILLED_ALL", "CANCELLED_ALL", "CANCELLED_PART", "FAILED", "DELETED"}


def trade_time_type(strategy: dict) -> int:
    session = strategy["instruments"]["session"]
    if session not in SESSION_TRADE_TIME_TYPE:
        raise ValueError(f"instruments.session {session!r} has no intraday-only mapping")
    return SESSION_TRADE_TIME_TYPE[session]


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    mode: str
    reason: str | None = None


def review_order(order: dict[str, Any], config: Config, *, dry_run: bool) -> Verdict:
    mode = "dry_run" if dry_run else "live"
    account_id = order.get("account_id")
    if account_id != config.account_id or account_id in PROHIBITED_ACCOUNTS:
        return Verdict(
            False,
            mode,
            f"order targets account {account_id!r}, not accounts.competition_account_id "
            f"{config.account_id!r}",
        )
    if dry_run:
        return Verdict(True, mode)
    if not config.account_confirmed:
        return Verdict(False, mode, LIVE_REFUSED)
    return Verdict(True, mode)


def check_order(order: dict[str, Any], config: Config, last_price: float | None, now: datetime,
                *, dry_run: bool, allow_market: bool = False) -> Verdict:
    """Every guard an order must pass before a ticket is emitted."""
    base = review_order(order, config, dry_run=dry_run)
    if not base.allowed:
        return base
    if not order.get("approval_id"):
        return Verdict(False, base.mode, "no approval id")
    if not isinstance(last_price, (int, float)) or last_price <= 0:
        return Verdict(False, base.mode, "missing: last quote")
    order_type = order.get("order_type", "limit")
    if order_type == "market":
        if not allow_market:
            return Verdict(False, base.mode, "only limit orders")
    elif order_type == "limit":
        limit = config.risk["limits"]["max_price_deviation_pct"]
        deviation = abs(order["limit_price"] / last_price - 1) * 100
        if deviation > limit:
            return Verdict(False, base.mode, f"limit price {deviation:.3f}% from last quote > {limit}%")
    else:
        return Verdict(False, base.mode, "only limit or market orders")
    try:
        trade_time_type(config.strategy)
    except ValueError as exc:
        return Verdict(False, base.mode, str(exc))
    if not in_regular_session(now, config.strategy):
        if dry_run:
            return Verdict(True, base.mode, "outside the regular session: a live run would refuse")
        return Verdict(False, base.mode, "outside the regular session")
    return base


def order_ticket(order: dict[str, Any], config: Config, *, remark: str | None = None) -> dict:
    text = remark if remark is not None else order["approval_id"]
    order_type = ORDER_TYPE_MARKET if order.get("order_type") == "market" else ORDER_TYPE_LIMIT
    args = {
        "acc_id": config.account_id,
        "market": US_ACCOUNT_MARKET,
        "symbol": f"US.{order['ticker']}",
        "order_type": order_type,
        "order_side": SIDE[order["side"]],
        "qty": str(int(order["shares"])),
        "order_trade_time_type": trade_time_type(config.strategy),
        "text": ("TEST_FIRE " + text if order.get("test_fire") else text)[:100],
    }
    if order_type == ORDER_TYPE_LIMIT:
        args["price"] = f"{order['limit_price']:.2f}"
    return {"tool": "mcp__moomoo__sim_trade_input_order", "args": args}


def cancel_ticket(order_id: str, config: Config) -> dict:
    return {
        "tool": "mcp__moomoo__sim_trade_cancel_order",
        "args": {"acc_id": config.account_id, "market": US_ACCOUNT_MARKET, "order_id": str(order_id)},
    }


def build_tickets(orders: list[dict], config: Config, quotes: dict, now: datetime, *, dry_run: bool) -> list[dict]:
    out = []
    for order in orders:
        last = (quotes.get(order["ticker"]) or {}).get("last_price")
        v = check_order({**order, "account_id": config.account_id}, config, last, now, dry_run=dry_run)
        row = {"approval_id": order.get("approval_id"), "ticker": order["ticker"], "side": order["side"],
               "shares": order["shares"], "limit_price": order["limit_price"], "status": "refused",
               "reason": v.reason, "test_fire": bool(order.get("test_fire"))}
        if v.allowed:
            row["status"] = "dry_run" if dry_run else "ready"
            row["ticket"] = order_ticket(order, config)
        out.append(row)
    return out


def fee_for(config: Config, side: str, qty: float) -> float:
    fees = config.strategy["fees"]
    if side != "SELL":
        return fees["per_order_usd"] + 0.0
    activity = (Decimal(str(fees["sell_per_share_usd"])) * Decimal(str(qty))).quantize(
        Decimal("0.01"), rounding=ROUND_CEILING)
    return float(Decimal(str(fees["per_order_usd"])) + activity)


def pending_from_tickets(tickets: list[dict], orders: list[dict], session: date, run: str) -> list[dict]:
    by_id = {o["approval_id"]: o for o in orders}
    out = []
    for t in tickets:
        if t["status"] != "ready":
            continue
        o = by_id[t["approval_id"]]
        out.append({"approval_id": o["approval_id"], "ticker": o["ticker"], "side": o["side"],
                    "intent": o["intent"], "shares": o["shares"], "limit_price": o["limit_price"],
                    "atr": o.get("atr"), "stop_atr_multiple": o.get("stop_atr_multiple"),
                    "components": o.get("components"), "technical_score": o.get("technical_score"),
                    "exit_type": o.get("exit_type"), "trade_id": o.get("trade_id"),
                    "session_date": session.isoformat(), "run": run,
                    "test_fire": bool(o.get("test_fire"))})
    return out


def reconcile(ledger: dict, reports: dict[str, dict], config: Config, today: date) -> dict:
    """Fold once-read order reports into the ledger.

    Fills open or reduce positions; the synthetic stop is sized on the quantity that
    actually filled. A working order stays pending with its folded fill recorded, so the next
    run folds only the delta. Cancelling remainders belongs to the relay order phase.
    Fees: per_order_usd once per order that filled at all, plus sell_per_share_usd per share sold.
    """
    led = {**ledger, "positions": [dict(p) for p in ledger.get("positions", [])],
           "closed_trades": list(ledger.get("closed_trades", [])),
           "last_exit_dates": dict(ledger.get("last_exit_dates", {}))}
    led.setdefault("realized_pnl", 0.0)
    led.setdefault("fees_paid", 0.0)
    fills, errors, still_pending = [], [], []
    strategy = config.strategy
    for original in ledger.get("pending_orders", []):
        order = dict(original)
        if order.get("refused"):
            # Refused before any send: no broker report exists; keep it flagged for re-check.
            still_pending.append(order)
            continue
        rep = reports.get(order["approval_id"])
        if rep is None:
            errors.append(f"missing: order report for {order['approval_id']}")
            still_pending.append(order)
            continue
        status = str(rep.get("status") or "").upper()
        filled_now = int(rep.get("filled_qty") or 0)
        ordered = int(order["shares"])
        already = int(order.get("filled_qty") or 0)
        if filled_now < already or filled_now > ordered:
            errors.append(f"missing: filled quantity moved backwards for {order['approval_id']}")
            still_pending.append(order)
            continue
        contradiction = ((status == "FILLED_ALL" and filled_now != ordered)
                         or (status == "FILLED_PART" and not 0 < filled_now < ordered)
                         or (status == "CANCELLED_PART" and not 0 < filled_now < ordered)
                         or (status in ("CANCELLED_ALL", "FAILED", "DELETED") and filled_now != 0)
                         or (status not in FINAL_STATUSES and filled_now == ordered))
        if contradiction:
            errors.append(f"missing: contradictory status for {order['approval_id']}")
            still_pending.append(order)
            continue
        delta = filled_now - already
        if delta > 0:
            px = rep.get("avg_fill_price")
            if not isinstance(px, (int, float)) or px <= 0:
                errors.append(f"missing: fill price for {order['approval_id']}")
                still_pending.append(order)
                continue
            fee = fee_for(config, order["side"], delta)
            if order.get("fee_booked"):
                fee = (fee - config.strategy["fees"]["per_order_usd"]) if order["side"] == "SELL" else 0.0
            led["fees_paid"] += fee
            fill = {"session_date": today.isoformat(), "approval_id": order["approval_id"],
                    "order_id": rep.get("order_id"), "ticker": order["ticker"], "side": order["side"],
                    "filled_qty": delta, "ordered_qty": ordered, "fill_price": px, "fee_usd": fee,
                    "trade_id": order.get("trade_id") or order["approval_id"],
                    "exit_type": order.get("exit_type"), "test_fire": bool(order.get("test_fire"))}
            if order["side"] == "BUY":
                stop = round(px - order["stop_atr_multiple"] * order["atr"], 4)
                pos = next((p for p in led["positions"] if p["trade_id"] == order["approval_id"]), None)
                if pos is None:
                    led["positions"].append({
                        "trade_id": order["approval_id"], "ticker": order["ticker"], "shares": delta,
                        "initial_shares": delta, "entry_price": px, "entry_date": order["session_date"],
                        "initial_stop": stop, "stop": stop, "atr": order["atr"], "highest_close": px,
                        "partial_done": False, "entry_fees": fee, "exit_fees": 0.0, "realized_pnl": 0.0,
                        "components": order.get("components"),
                        "technical_score": order.get("technical_score"),
                        "market": "US", "cluster": ticker_group(order["ticker"], strategy["clusters"]),
                        "sector": ticker_group(order["ticker"], strategy["sectors"]),
                        "initial_risk_usd": (px - stop) * delta, "test_fire": fill["test_fire"],
                    })
                else:
                    total = pos["shares"] + delta
                    pos["entry_price"] = round((pos["entry_price"] * pos["shares"] + px * delta) / total, 6)
                    pos["shares"] = total
                    pos["initial_shares"] += delta
                    pos["initial_risk_usd"] += (px - pos["initial_stop"]) * delta
                    pos["entry_fees"] += fee
                fill["stop"] = stop
            else:
                pos = next((p for p in led["positions"] if p["trade_id"] == order["trade_id"]), None)
                if pos is None or delta > pos["shares"]:
                    errors.append(f"missing: position {order['trade_id']} for sell fill")
                    still_pending.append(order)
                    continue
                fill["test_fire"] = bool(pos.get("test_fire") or order.get("test_fire"))
                pnl = (px - pos["entry_price"]) * delta
                led["realized_pnl"] += pnl
                pos["shares"] -= delta
                pos["realized_pnl"] += pnl
                pos["exit_fees"] += fee
                if order.get("exit_type") == "partial":
                    pos["partial_done"] = True
                fill["pnl_usd"] = pnl
                if pos["shares"] <= 0:
                    led["positions"].remove(pos)
                    fees_total = pos["entry_fees"] + pos["exit_fees"]
                    net = pos["realized_pnl"] - fees_total
                    led["closed_trades"].append({
                        "trade_id": pos["trade_id"], "ticker": pos["ticker"], "market": pos["market"],
                        "entry_date": pos["entry_date"], "exit_date": today.isoformat(),
                        "entry_price": pos["entry_price"], "last_exit_price": px,
                        "shares": pos["initial_shares"], "pnl_gross": pos["realized_pnl"],
                        "fees": fees_total, "pnl_net": net,
                        "r_multiple": net / pos["initial_risk_usd"] if pos["initial_risk_usd"] > 0 else 0.0,
                        "exit_type": order.get("exit_type"), "components": pos.get("components"),
                        "technical_score": pos.get("technical_score"), "partial_done": pos["partial_done"],
                        "test_fire": fill["test_fire"],
                    })
                    led["last_exit_dates"][pos["ticker"]] = today.isoformat()
            fills.append(fill)
            order["fee_booked"] = True
        order["filled_qty"] = filled_now
        if status in FINAL_STATUSES:
            continue
        still_pending.append(order)
    led["pending_orders"] = still_pending
    return {"ledger": led, "fills": fills, "cancels": [], "errors": errors}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", default=None)
    parser.add_argument("--risk", default=None)
    args = parser.parse_args(argv)

    try:
        config = load_config(args.strategy or STRATEGY_PATH, args.risk or RISK_PATH)
    except ConfigError as exc:
        print(f"FAIL: {len(exc.errors)} config error(s)")
        for error in exc.errors:
            print(f" - {error}")
        return 1

    live = review_order({"account_id": config.account_id}, config, dry_run=False)
    dry = review_order({"account_id": config.account_id}, config, dry_run=True)
    print(f"account: {config.account_id}")
    print(f"live: {'ALLOWED' if live.allowed else 'REFUSED'}" + _reason(live))
    print(f"dry_run: {'ALLOWED' if dry.allowed else 'REFUSED'}" + _reason(dry))
    return 0


def _reason(verdict: Verdict) -> str:
    return f" ({verdict.reason})" if verdict.reason else ""


if __name__ == "__main__":
    sys.exit(main())
