"""Supervised runs: exits send on their own, entries wait for the owner's code.

The ledger must not move at the pause, an over-held exit is clamped to the broker quantity,
and the exit leaves before the entry pause.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

import automation_run
import local_ops
import order_executor as executor
import order_phase
import scheduled_run as runner
from conftest import confirmed

SESSION = "2026-11-25"
RUN = "us_open"
EXECUTED = datetime(2026, 11, 25, 17, 30, tzinfo=timezone.utc)
NOW = EXECUTED + timedelta(minutes=1)
SETTINGS = {"run": "us_mid", "check_after_seconds": 30, "market_minutes_before_close": 2,
            "aggress_step_pct": 0.15, "max_attempts": 5}


def identity():
    return {"run": RUN, "session_date": SESSION, "mode": "live"}


def put(path, doc):
    automation_run.atomic_json(Path(path), doc)


def order(aid, ticker, side, shares, limit, *, intent, trade_id=None):
    return {"approval_id": aid, "ticker": ticker, "side": side, "intent": intent,
            "shares": shares, "limit_price": limit, "atr": 3.0, "stop_atr_multiple": 2.5,
            "trade_id": trade_id or aid, "exit_type": "stop" if intent == "EXIT" else None,
            "session_date": SESSION, "run": RUN, "test_fire": False}


def ticket(entry, config):
    base = {k: entry[k] for k in ("approval_id", "ticker", "side", "shares", "limit_price")}
    base.update(status="ready", reason=None, test_fire=False,
                ticket=executor.order_ticket(entry, config))
    return base


def build(tmp_path, monkeypatch, config, orders, *, supervised=True, holdings=(("MSFT", 5),)):
    ident = identity()
    state = tmp_path / "state"
    folder = state / "run_records" / SESSION / RUN / "live"
    folder.mkdir(parents=True)
    raw = tmp_path / "raw"
    raw.mkdir()
    monkeypatch.setattr(runner, "STATE_DIR", state)
    monkeypatch.setenv("FTSD_SESSION_DATE", SESSION)
    monkeypatch.setattr(local_ops, "flatten_settings", lambda schedule=None: dict(SETTINGS))
    slack = Mock(return_value={"posted": True, "error": None})
    monkeypatch.setattr(local_ops, "slack", slack)

    confirmed_config = confirmed(config)
    (state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
    positions = folder / "positions-1.json"
    put(positions, {"ret_code": 0, "ret_msg": "success", "data": {"positions": [
        {"symbol": f"US.{t}", "market": executor.US_ACCOUNT_MARKET, "qty": str(q)}
        for t, q in holdings]}})
    ledger = {"positions": [{
        "trade_id": "T-MSFT", "ticker": "MSFT", "shares": 6, "initial_shares": 6,
        "entry_price": 330.0, "entry_date": "2026-11-24", "initial_stop": 320.0, "stop": 320.0,
        "atr": 3.0, "highest_close": 340.0, "partial_done": False, "entry_fees": 0.0,
        "exit_fees": 0.0, "realized_pnl": 0.0, "market": "US", "cluster": [], "sector": [],
        "initial_risk_usd": 60.0, "test_fire": False}],
        "closed_trades": [], "last_exit_dates": {}, "pending_orders": orders,
        "realized_pnl": 0.0, "fees_paid": 0.0}
    put(state / "ledger.json", ledger)
    put(state / "approved_orders.json",
        {"run": RUN, "session_date": SESSION, "dry_run": False, "orders_allowed": True,
         "tickets": [ticket(o, confirmed_config) for o in orders], "cancels": []})
    plan = {"identity": ident, "raw_dir": str(raw), "supervised": supervised,
            "responses": {"positions": {"path": str(positions), "issued_at": EXECUTED.isoformat()}},
            "account": {"account_id": confirmed_config.account_id, "account_title": runner.ACCOUNT_TITLE,
                        "account_type": 2, "market_id": executor.US_ACCOUNT_MARKET},
            "requests": [], "phase": "executing"}
    put(folder / "capture_plan.json", plan)
    return {"ident": ident, "state": state, "folder": folder, "config": confirmed_config,
            "slack": slack, "plan": plan}


def start(relay):
    plan = json.loads((relay["folder"] / "capture_plan.json").read_text())
    return runner.orders_phase(relay["ident"], plan, relay["folder"], relay["config"], NOW)[1]


def lines(relay):
    return [call.args[0] for call in relay["slack"].call_args_list]


def ledger_bytes(relay):
    return (relay["state"] / "ledger.json").read_bytes()


def test_a_supervised_exit_sends_without_a_code_and_clamps_to_the_holding(tmp_path, monkeypatch, config):
    exit_order = order("20261125-us_open-MSFT-aaaaaaaaaa", "MSFT", "SELL", 6, 339.4, intent="EXIT",
                       trade_id="T-MSFT")
    relay = build(tmp_path, monkeypatch, config, [exit_order])
    before = ledger_bytes(relay)
    out = start(relay)
    assert out["status"] == "capture_required"
    assert [r["name"] for r in out["requests"]] == ["send-20261125-us_open-MSFT-aaaaaaaaaa"]
    assert out["requests"][0]["arguments"]["qty"] == "5"
    assert not (relay["folder"] / "supervised.json").exists()
    claim = json.loads((order_phase.claim_path(relay["state"], relay["ident"], "place",
                                               exit_order["approval_id"])).read_text())
    assert (claim["shares"], claim["clamped_from"], claim["intent"]) == (5, 6, "EXIT")
    assert ledger_bytes(relay) == before
    assert "clamped from 6 to 5" in " | ".join(lines(relay))
    assert any(line.startswith("US Trend Desk EXIT SENT MSFT SELL 5") for line in lines(relay))


def test_a_supervised_entry_pauses_without_writing_a_claim(tmp_path, monkeypatch, config):
    entry = order("20261125-us_open-NVDA-bbbbbbbbbb", "NVDA", "BUY", 4, 100.0, intent="ENTER")
    relay = build(tmp_path, monkeypatch, config, [entry])
    before = ledger_bytes(relay)
    out = start(relay)
    assert out["status"] == "approval_required"
    assert [t["approval_id"] for t in out["tickets"]] == [entry["approval_id"]]
    assert out["tickets"][0]["code"] == order_phase.approval_code(relay["ident"], entry["approval_id"])
    doc = json.loads((relay["folder"] / "supervised.json").read_text())
    assert [t["approval_id"] for t in doc["tickets"]] == [entry["approval_id"]]
    # The replay guard is written at plan time (as before); nothing was queued for sending.
    plan = json.loads((relay["folder"] / "capture_plan.json").read_text())
    assert plan["phase"] == "approval" and plan["requests"] == []
    assert ledger_bytes(relay) == before


def test_the_exit_leaves_before_the_entry_pause_and_the_ledger_holds_still(tmp_path, monkeypatch, config):
    exit_order = order("20261125-us_open-MSFT-aaaaaaaaaa", "MSFT", "SELL", 6, 339.4, intent="EXIT",
                       trade_id="T-MSFT")
    entry = order("20261125-us_open-NVDA-bbbbbbbbbb", "NVDA", "BUY", 4, 100.0, intent="ENTER")
    relay = build(tmp_path, monkeypatch, config, [exit_order, entry])
    before = ledger_bytes(relay)
    out = start(relay)
    assert out["status"] == "capture_required"
    assert [r["name"] for r in out["requests"]] == ["send-20261125-us_open-MSFT-aaaaaaaaaa"]
    assert ledger_bytes(relay) == before
    for request in out["requests"]:
        put(request["save_to"], {"ret_code": 0, "ret_msg": "success",
                                 "data": {"order_id": "9001"}})
    code, paused = runner.advance(relay["ident"], relay["folder"], relay["config"], NOW)
    assert code == 0 and paused["status"] == "approval_required"
    assert [t["approval_id"] for t in paused["tickets"]] == [entry["approval_id"]]
    claims = sorted(p.name for p in order_phase.claims_dir(relay["state"], relay["ident"]).glob("*.json"))
    assert claims == sorted([f"place-{exit_order['approval_id']}.json",
                             f"place-{entry['approval_id']}.json"])
    assert ledger_bytes(relay) == before
