from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
import tempfile
from dataclasses import asdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import desk_common as dc
import market_data as md
import order_executor as oe
import risk_guard as rg
import run_cycle as rc
import signal_engine as se
from equity import account_equity
from exits import entry_limit, exit_limit
from load_config import load_config
from trade_journal import daily_closes, daily_returns_pct

SGT = ZoneInfo("Asia/Singapore")
ACCOUNT_TITLE = "Moomoo x Qoder AI Paper Trading Agent Challenge"
SCOPE = "supervised_test_fire_round_trip"
WAIVED = ["entry.min_technical_score", "entry.min_catalyst_score", "skeptic.vote"]


def deadlines(expires_at: datetime) -> tuple[datetime, datetime]:
    if expires_at.utcoffset() is None:
        raise ValueError("authorization timestamps need timezones")
    day = expires_at.astimezone(SGT).date()
    return (datetime.combine(day, time(1, 30), SGT), datetime.combine(day, time(3), SGT))


def atomic_json(path: Path, value: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".test-fire-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def audit(root: Path, auth: dict, event: str, now: datetime, **details) -> None:
    record = {"ts_sgt": dc.ts_sgt(now), "event": event, "run": SCOPE,
              "test_fire": True, "acc_id": auth["acc_id"], "round_trip_id": auth["round_trip_id"],
              "approval_text": auth["approval_text"], "reason": auth["reason"],
              "waived_gates": auth["waived_gates"], "expires_at": auth["expires_at"], **details}
    with (root / "logs" / "decisions.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    with (root / "memory" / "CHANGELOG.md").open("a", encoding="utf-8") as stream:
        stream.write(f"\n{record['ts_sgt']} {event} ({auth['round_trip_id']})\n"
                     f"- Account: {auth['acc_id']}; supervised TEST_FIRE only; expiry: {auth['expires_at']}.\n"
                     f"- Approval: {json.dumps(auth['approval_text'])}\n"
                     f"- Reason: {auth['reason']}. Waived gates: {', '.join(auth['waived_gates'])}.\n"
                     "- All risk/account guards remain mandatory; no strategy or scheduled-run permission.\n"
                     f"- Details: {json.dumps(details, allow_nan=False)}\n")
        stream.flush()
        os.fsync(stream.fileno())


def create_authorization(root: Path, config, approval_text: str, reason: str,
                         priority: list[str], now: datetime, *, expires_at: datetime) -> dict:
    deadline, expiry = deadlines(expires_at)
    if expires_at != expiry or now.utcoffset() is None:
        raise ValueError("authorization requires an explicit 03:00 SGT expiry and aware timestamps")
    if now >= deadline:
        raise ValueError("preparation deadline reached; remain dry-run")
    if dc.session_date(now, config.strategy) != dc.session_date(deadline, config.strategy):
        raise ValueError("authorization is not for this NY session")
    if not approval_text.strip() or not reason.strip() or not config.account_confirmed:
        raise ValueError("missing: explicit approval, reason or confirmed account")
    defensive, _ = se.below_both_rule(config.strategy)
    if len(priority) != len(set(priority)) or set(priority) != set(config.strategy["clusters"][defensive]):
        raise ValueError("priority must contain exactly the configured defensive assets")
    nonce = secrets.token_hex(32)
    auth = {"schema": 1, "scope": SCOPE, "status": "unused", "nonce": nonce,
            "round_trip_id": "TEST_FIRE-" + hashlib.sha256(nonce.encode()).hexdigest()[:16],
            "acc_id": config.account_id, "account_title": ACCOUNT_TITLE,
            "session_date": dc.session_date(now, config.strategy).isoformat(),
            "issued_at": now.isoformat(), "prepare_before": deadline.isoformat(),
            "expires_at": expiry.isoformat(), "approval_text": approval_text,
            "reason": reason, "defensive_priority": priority, "waived_gates": WAIVED,
            "sell_scope": "only the reconciled filled position from this prepared BUY; separate owner go required"}
    path = root / "state" / "test_fire_auth.json"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(auth, stream, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    audit(root, auth, "TEST_FIRE_EXCEPTION_AUTHORIZED", now)
    return auth


def read_authorization(path: Path, config, now: datetime) -> dict:
    auth = json.loads(path.read_text(encoding="utf-8"))
    if auth.get("scope") != SCOPE or auth.get("schema") != 1:
        raise ValueError("invalid TEST_FIRE authorization scope")
    if auth.get("status") != "unused" or path.with_suffix(".claim").exists():
        raise ValueError("TEST_FIRE authorization already used or claimed")
    if (auth.get("acc_id") != config.account_id or auth.get("account_title") != ACCOUNT_TITLE
            or not config.account_confirmed):
        raise ValueError("TEST_FIRE authorization account mismatch")
    if auth.get("waived_gates") != WAIVED or not auth.get("approval_text") or not auth.get("reason"):
        raise ValueError("invalid approval or exception scope")
    nonce = auth.get("nonce")
    if not isinstance(nonce, str) or len(nonce) != 64 or any(c not in "0123456789abcdef" for c in nonce):
        raise ValueError("invalid authorization nonce")
    if auth.get("round_trip_id") != "TEST_FIRE-" + hashlib.sha256(nonce.encode()).hexdigest()[:16]:
        raise ValueError("invalid round-trip binding")
    issued, deadline, expiry = (datetime.fromisoformat(auth[k]) for k in
                                 ("issued_at", "prepare_before", "expires_at"))
    if any(t.utcoffset() is None for t in (issued, deadline, expiry, now)):
        raise ValueError("authorization timestamps need timezones")
    if (deadline, expiry) != deadlines(expiry):
        raise ValueError("authorization deadline or expiry changed")
    if now >= expiry:
        raise ValueError("TEST_FIRE authorization expired")
    if now >= deadline:
        raise ValueError("preparation deadline reached; remain dry-run")
    if now < issued or auth.get("session_date") != dc.session_date(now, config.strategy).isoformat():
        raise ValueError("authorization is not for this NY session")
    defensive, _ = se.below_both_rule(config.strategy)
    priority = auth.get("defensive_priority", [])
    if len(priority) != len(set(priority)) or set(priority) != set(config.strategy["clusters"][defensive]):
        raise ValueError("invalid defensive priority")
    return auth


def broker_state(doc: dict, config, now: datetime) -> tuple[dict, dict, list]:
    if type(doc.get("mcp_errors")) is not int or doc["mcp_errors"] < 0:
        raise ValueError("missing: MCP error count for this supervised capture")
    stamp = datetime.fromisoformat(doc["fetched_at"])
    if stamp.utcoffset() is None or not 0 <= (now - stamp).total_seconds() <= config.strategy["data"]["max_quote_age_min"] * 60:
        raise ValueError("missing: fresh broker observations")
    replies = {}
    for name in ("accounts", "cash", "positions", "orders"):
        capture = doc[name]
        if name != "accounts" and capture["request"].get("acc_id") != config.account_id:
            raise ValueError("broker request account mismatch")
        if name in ("positions", "orders") and capture["request"].get("market") != oe.US_ACCOUNT_MARKET:
            raise ValueError("broker request market mismatch")
        reply = capture["response"]
        if reply.get("ret_code") != 0:
            raise ValueError(f"missing: successful broker {name}")
        replies[name] = reply
    accounts = [a for a in replies["accounts"]["data"]["accounts"] if a["account_id"] == config.account_id]
    if len(accounts) != 1 or accounts[0]["account_title"] != ACCOUNT_TITLE or accounts[0]["market_id"] != oe.US_ACCOUNT_MARKET:
        raise ValueError("competition paper account identity mismatch")
    positions = replies["positions"]["data"]["positions"]
    orders = replies["orders"]["data"]["orders"]
    if not isinstance(positions, list) or not isinstance(orders, list):
        raise ValueError("missing: broker positions or orders list")
    if replies["orders"].get("pagination", {}).get("has_more") is not False:
        raise ValueError("missing: complete broker order history")
    if positions or orders:
        raise ValueError("TEST_FIRE requires a flat account and empty order history; inspect broker state")
    data = replies["cash"]["data"]
    if any(isinstance(data.get(field), bool) for field in ("balance", "total_asset")):
        raise ValueError("missing: valid broker cash and assets")
    cash, total = float(data["balance"]), float(data["total_asset"])
    if not math.isfinite(cash) or not math.isfinite(total) or cash < 0 or total <= 0:
        raise ValueError("missing: valid broker cash and assets")
    return {"acc_id": config.account_id, "cash": cash, "total_asset": total}, {}, orders


def propose_buy(root: Path, config, auth: dict, broker: dict, snapshot: dict,
                bars_dir: Path, now: datetime) -> dict:
    strategy = config.strategy
    today = dc.session_date(now, strategy)
    cal = rc.calendar_today(strategy, today)
    if not dc.in_regular_session(now, strategy) or not cal["in_window"] or not cal["trading_day"] or cal["flatten"]:
        raise ValueError("calendar/session does not permit a TEST_FIRE entry")
    control = rc.read_control(root / "state" / "CONTROL.md")
    if control != "RUN":
        raise ValueError(f"control_states.{control}")
    cash, positions, orders = broker_state(broker, config, now)
    ledger = rc.load_ledger(root / "state" / "ledger.json", config)
    if ledger["positions"] or ledger["pending_orders"]:
        raise ValueError("TEST_FIRE requires a flat reconciled ledger")
    quotes = md.parse_snapshot(snapshot, strategy["universe"])
    ages = md.quote_ages(quotes, strategy["universe"], now, strategy["data"]["max_quote_age_min"])
    previous = today - timedelta(days=1)
    while not dc.is_trading_day(previous, strategy):
        previous -= timedelta(days=1)
    bars = {}
    for ticker in strategy["universe"]:
        if ticker not in quotes or quotes[ticker].get("update_time_ms") is None:
            raise ValueError(f"missing: {ticker} quote")
        if datetime.fromtimestamp(quotes[ticker]["update_time_ms"] / 1000, timezone.utc) > now:
            raise ValueError(f"missing: {ticker} quote timestamp is in the future")
        raw = json.loads((bars_dir / f"{ticker}.json").read_text(encoding="utf-8"))
        bars[ticker] = md.completed_bars(md.parse_klines(raw, quotes[ticker]["name"]), today)
        if not bars[ticker] or bars[ticker][-1]["date"] != previous.isoformat():
            raise ValueError(f"missing: {ticker} latest completed session bar")
    params = se.parse_params(strategy, config.risk)
    reg = se.regime(bars[strategy["gauge"]], strategy, params)
    signals = se.score_all(bars, strategy["universe"], params)
    if any(s.get("missing") for s in signals.values()):
        raise ValueError("missing: completed signal/ATR inputs")
    eq = account_equity(config, ledger, quotes, cash)
    if eq["diff"] != 0:
        raise ValueError("broker assets do not reconcile with ledger")
    closes = [(d, v) for d, v in daily_closes(root / "logs") if d < today.isoformat()]
    prev = closes[-1][1] if closes else (ledger.get("session_open") or {}).get(today.isoformat())
    ctx = rg.Context(run="supervised_test_fire", session_date=today, account_id=config.account_id,
                     quotes=quotes, stale={t: a["stale"] for t, a in ages.items()}, control_state=control,
                     regime_state=reg["state"], cash=eq["cash"], prev_close_equity=eq["equity"] if prev is None else prev,
                     daily_returns_pct=daily_returns_pct([("start", strategy["accounts"]["starting_equity_usd"])] + closes),
                     broker_positions=positions, mcp_errors=broker["mcp_errors"], probation_multiplier=cal["probation"],
                     orders_today=max(len(orders), ledger["orders_by_date"].get(today.isoformat(), 0)),
                     check_staleness=True)
    assessment = rg.assess(ledger, eq["equity"], config, ctx)
    if not assessment.entries_allowed or assessment.flatten_all or assessment.cancel_entries or assessment.escalate:
        raise ValueError("risk assessment blocks TEST_FIRE: " + str(assessment.entry_block_rule or assessment.rules_fired))
    _, half = se.below_both_rule(strategy)
    priority = auth["defensive_priority"] if reg["state"] == "below_both" else [strategy["gauge"]]
    raw_quotes = {r["code"].split(".")[-1]: r for r in snapshot["data"]["snapshot_list"]}
    catalysts = se.load_catalysts(root / "state" / "catalysts.json", today)
    rejected = []
    for ticker in priority:
        q, sig = quotes[ticker], signals[ticker]
        try:
            if ages[ticker]["stale"]:
                raise ValueError("data.max_quote_age_min")
            if dc.ticker_group(ticker, strategy["clusters"]) in cal["blocked_clusters"]:
                raise ValueError("calendar.event_blocks")
            last_exit = ledger["last_exit_dates"].get(ticker)
            if last_exit and dc.sessions_between(datetime.fromisoformat(last_exit).date(), today, strategy) < strategy["entry"]["reentry_cooldown_sessions"]:
                raise ValueError("entry.reentry_cooldown_sessions")
            cat = (catalysts or {}).get(ticker)
            if cat and se.catalyst_rule(cat):
                raise ValueError(se.catalyst_rule(cat))
            if raw_quotes[ticker].get("trust_valid") is not True:
                if not cat or "next_earnings_sessions" not in cat:
                    raise ValueError("missing: earnings date or confirmed ETF classification")
                nxt = cat["next_earnings_sessions"]
                if nxt is not None and nxt <= strategy["entry"]["earnings_blackout_sessions"]:
                    raise ValueError("entry.earnings_blackout_sessions")
            if not isinstance(q["open_price"], (int, float)) or q["open_price"] <= 0:
                raise ValueError("missing: session open")
            if (q["open_price"] - sig["close"]) / sig["atr"] > strategy["entry"]["max_gap_atr"]:
                raise ValueError("entry.max_gap_atr")
            remaining = half if reg["state"] == "below_both" else 1.0
            qty = rg.minimum_order_shares(q["last_price"], config, remaining_multiplier=remaining)
            budget = rg.size_entry(eq["equity"], sig["atr"], assessment.risk_multiplier, reg["multiplier"] if reg["state"] != "below_both" else half, assessment.stop_atr_multiple, config)
            unscaled = rg.size_entry(eq["equity"], sig["atr"], assessment.risk_multiplier, 1.0, assessment.stop_atr_multiple, config)
            if qty > unscaled:
                raise ValueError("minimum TEST_FIRE request exceeds normal per-trade risk budget")
            limit = entry_limit(q["last_price"], strategy)
            proposal = {"ticker": ticker, "side": "BUY", "intent": "ENTER", "shares": qty,
                        "limit_price": limit, "stop": round(limit - assessment.stop_atr_multiple * sig["atr"], 2),
                        "atr": sig["atr"], "stop_atr_multiple": assessment.stop_atr_multiple,
                        "regime_multiplier": 1.0, "test_fire": True, "technical_score": sig["score"],
                        "components": sig["components"], "round_trip_id": auth["round_trip_id"]}
            _, verdicts = rg.evaluate([proposal], ledger, eq["equity"], config, ctx, assessment)
            verdict = verdicts[0]
            if verdict.decision not in ("APPROVE", "RESIZE"):
                raise ValueError(verdict.rule)
            if verdict.shares > budget or verdict.shares * q["last_price"] < config.risk["limits"]["min_order_notional_usd"]:
                raise ValueError("final quantity violates risk budget or minimum quoted value")
            order = {**proposal, "shares": verdict.shares, "approval_id": verdict.approval_id}
            ticket = oe.build_tickets([order], config, quotes, now, dry_run=False)[0]
            if ticket["status"] != "ready":
                raise ValueError(ticket["reason"])
            value = Decimal(str(limit)) * verdict.shares
            quote_time = datetime.fromtimestamp(q["update_time_ms"] / 1000, timezone.utc).astimezone(SGT).isoformat()
            return {"status": "prepared_not_submitted", "acc_id": config.account_id, "ticker": ticker,
                    "side": "BUY", "quantity": verdict.shares, "limit_price": f"{limit:.2f}",
                    "estimated_value": str(value), "quote_time": quote_time, "prepared_at": now.isoformat(),
                    "regime": reg, "risk_assessment": asdict(assessment), "risk_verdict": asdict(verdict),
                    "normal_size_budget": budget, "rejected_assets": rejected, "order": order, "ticket": ticket,
                    "round_trip_id": auth["round_trip_id"], "waived_gates": auth["waived_gates"],
                    "earnings_check": "ETF classification" if raw_quotes[ticker].get("trust_valid") else "catalyst calendar",
                    "requires_owner_go": True}
        except ValueError as exc:
            rejected.append({"ticker": ticker, "reason": str(exc)})
    raise ValueError("no eligible TEST_FIRE asset: " + json.dumps(rejected))


def round_trip_result(buy: dict, sell: dict, opening_cash: str, closing_cash: str, config) -> dict:
    if (buy["status"] != "FILLED_ALL" or sell["status"] != "FILLED_ALL"
            or buy["filled_qty"] != sell["filled_qty"] or buy["filled_qty"] <= 0):
        raise ValueError("missing: matching fully filled round-trip reports")
    opening, closing = Decimal(opening_cash), Decimal(closing_cash)
    if not opening.is_finite() or not closing.is_finite() or opening <= 0 or closing < 0:
        raise ValueError("missing: valid round-trip cash observations")
    gross = (Decimal(str(sell["avg_fill_price"])) - Decimal(str(buy["avg_fill_price"]))) * buy["filled_qty"]
    estimated_fees = (Decimal(str(oe.fee_for(config, "BUY", buy["filled_qty"])))
                      + Decimal(str(oe.fee_for(config, "SELL", sell["filled_qty"]))))
    net_cash = closing - opening
    estimated_net = gross - estimated_fees
    return {"gross_usd": str(gross), "configured_fees_usd": str(estimated_fees),
            "configured_net_usd": str(estimated_net), "broker_cash_result_usd": str(net_cash),
            "broker_implied_deductions_usd": str(gross - net_cash),
            "cash_difference_usd": str(net_cash - estimated_net),
            "cash_reconciled": net_cash == estimated_net}


def reconciled_cash(ledger: dict, config, broker_balance: str) -> float:
    cost = sum(Decimal(str(p["entry_price"])) * p["shares"] for p in ledger["positions"])
    cash = (Decimal(str(config.strategy["accounts"]["starting_equity_usd"]))
            + Decimal(str(ledger.get("realized_pnl", 0)))
            - Decimal(str(ledger.get("fees_paid", 0))) - cost)
    if cash != Decimal(broker_balance):
        raise ValueError("missing: broker cash does not reconcile with ledger")
    return float(cash)


def propose_exit(ledger: dict, config, ctx: rg.Context, equity: float, trade_id: str,
                 available_qty: int, now: datetime) -> dict:
    if ledger.get("pending_orders"):
        raise ValueError("missing: reconcile pending orders before preparing an exit")
    held = [p for p in ledger["positions"] if p["trade_id"] == trade_id]
    if len(held) != 1:
        raise ValueError("missing: unique reconciled position")
    pos = held[0]
    if type(available_qty) is not int or available_qty != pos["shares"] or available_qty <= 0:
        raise ValueError("missing: broker available quantity must match the reconciled position")
    if ctx.broker_positions is None or not ctx.check_staleness:
        raise ValueError("missing: broker positions and quote freshness checks")
    if now.utcoffset() is None or ctx.session_date != dc.session_date(now, config.strategy):
        raise ValueError("missing: current exchange session")
    ticker = pos["ticker"]
    q = ctx.quotes.get(ticker) or {}
    last, stamp = q.get("last_price"), q.get("update_time_ms")
    if (isinstance(last, bool) or not isinstance(last, (int, float)) or not math.isfinite(last)
            or last <= 0 or isinstance(stamp, bool) or not isinstance(stamp, (int, float))
            or not math.isfinite(stamp)):
        raise ValueError("missing: fresh exit quote")
    quoted = datetime.fromtimestamp(stamp / 1000, timezone.utc)
    if (quoted > now or (now - quoted).total_seconds() / 60 > config.strategy["data"]["max_quote_age_min"]
            or ctx.stale.get(ticker, True)):
        raise ValueError("missing: fresh exit quote")
    proposal = {"ticker": ticker, "side": "SELL", "intent": "EXIT", "shares": pos["shares"],
                "limit_price": exit_limit(last, config.strategy), "trade_id": trade_id,
                "exit_type": "supervised_close", "test_fire": bool(pos.get("test_fire"))}
    assessment, verdicts = rg.evaluate([proposal], ledger, equity, config, ctx)
    verdict = verdicts[0]
    if verdict.decision != "APPROVE" or verdict.shares != pos["shares"]:
        raise ValueError("exit refused: " + str(verdict.rule))
    order = {**proposal, "approval_id": verdict.approval_id}
    ticket = oe.build_tickets([order], config, ctx.quotes, now, dry_run=False)[0]
    if ticket["status"] != "ready":
        raise ValueError(ticket["reason"])
    return {"status": "prepared_not_submitted", "acc_id": config.account_id, "ticker": ticker,
            "side": "SELL", "quantity": verdict.shares, "limit_price": f"{verdict.limit_price:.2f}",
            "estimated_value": str(Decimal(str(verdict.limit_price)) * verdict.shares),
            "quote_time": quoted.astimezone(SGT).isoformat(), "prepared_at": now.isoformat(),
            "order": order, "ticket": ticket, "risk_assessment": asdict(assessment),
            "risk_verdict": asdict(verdict), "requires_owner_go": True}


def prepare_buy(root: Path, config, broker: dict, snapshot: dict, bars_dir: Path,
                now: datetime | None = None) -> dict:
    if os.environ.get("FTSD_VALIDATION") or os.environ.get("FTSD_SESSION_DATE"):
        raise ValueError("supervised preparer refuses automation/validation session overrides")
    started_at = now or dc.utc_now()
    path = root / "state" / "test_fire_auth.json"
    auth = read_authorization(path, config, started_at)
    result = propose_buy(root, config, auth, broker, snapshot, bars_dir, started_at)
    checked_at = now or dc.utc_now()
    current = read_authorization(path, config, checked_at)
    if current != auth:
        raise ValueError("authorization changed during preparation")
    # Exclusive admission survives a crash; atomic replacement persists the consumed ticket together.
    with path.with_suffix(".claim").open("x", encoding="utf-8") as stream:
        json.dump({"round_trip_id": auth["round_trip_id"], "claimed_at": checked_at.isoformat()}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    current = json.loads(path.read_text(encoding="utf-8"))
    if current != auth:
        raise ValueError("authorization changed during preparation")
    consumed_at = now or dc.utc_now()
    if consumed_at >= datetime.fromisoformat(auth["expires_at"]):
        raise ValueError("TEST_FIRE authorization expired")
    if consumed_at >= datetime.fromisoformat(auth["prepare_before"]):
        raise ValueError("preparation deadline reached; remain dry-run")
    atomic_json(path, {**auth, "status": "consumed", "consumed_at": consumed_at.isoformat(), "prepared_buy": result})
    audit(root, auth, "TEST_FIRE_BUY_PREPARED", consumed_at, ticker=result["ticker"],
          quantity=result["quantity"], limit_price=result["limit_price"],
          approval_id=result["order"]["approval_id"], submitted=False)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Prepare a single supervised TEST_FIRE BUY; never submit.")
    parser.add_argument("action", choices=["prepare-buy"])
    parser.add_argument("--broker", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--bars-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = prepare_buy(dc.ROOT, load_config(), json.loads(args.broker.read_text(encoding="utf-8")),
                             json.loads(args.snapshot.read_text(encoding="utf-8")), args.bars_dir)
    except (OSError, ValueError, KeyError, TypeError, dc.MissingData) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc), "tickets": []}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
