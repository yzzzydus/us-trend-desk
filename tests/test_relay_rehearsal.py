"""End-to-end relay rehearsal: plan, relay, confirm, finish, completion — offline.

The "agent" here is the test: it answers each queued request with a synthetic Moomoo reply
(or deliberately fails to), never touching a broker. `finish` runs the real completion.
"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import local_ops
import order_completion as completion
import order_executor as executor
import order_phase
import scheduled_run as runner
import trade_journal
from desk_common import MissingData, ts_sgt

SESSION = "2026-11-20"
IDENTITY = {"run": "us_open", "session_date": SESSION, "mode": "live"}
NOW = datetime.fromisoformat("2026-11-20T14:46:00+00:00")
EXECUTED = NOW - timedelta(minutes=1)
FINISHED = NOW - timedelta(seconds=10)
TICKER = "GLD"
STARTED = EXECUTED + timedelta(seconds=20)


def put(path, doc):
    runner.automation_run.atomic_json(Path(path), doc)


def row_from(sent: dict, *, oid="5001", status=4, qty=None, cum=None, ticker=None, market=2, **kw):
    args = sent["arguments"]
    total = int(args["qty"]) if qty is None else qty
    row = {"order_id": oid, "status": status, "qty": str(total),
           "cum_qty": str(total if cum is None else cum), "price": args["price"],
           "avg_fill_price": args["price"] if (total if cum is None else cum) else "0",
           "side": args["order_side"], "symbol": args["symbol"], "text": args["text"],
           "order_type": args["order_type"], "order_trade_time_type": args["order_trade_time_type"],
           "create_time": str(int(STARTED.timestamp() * 1_000_000)),
           "update_time": str(int((STARTED + timedelta(seconds=10)).timestamp() * 1_000_000)),
           "market": market, "time_in_force": 0}
    row.update(kw)
    return row


def page(rows, *, has_more=False, next_key="0"):
    return {"ret_code": 0, "ret_msg": "success", "data": {"orders": rows},
            "pagination": {"has_more": has_more, "next_key": next_key}}


def positions(*rows):
    return {"ret_code": 0, "ret_msg": "success",
            "data": {"positions": list(rows)}}


def holding(qty):
    return {"symbol": TICKER, "market": runner.US_ACCOUNT_MARKET, "qty": str(qty)}


@pytest.fixture
def relay(tmp_path, monkeypatch, config):
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    raw = tmp_path / "raw"
    for folder in (state, logs, raw):
        folder.mkdir()
    folder = state / "run_records" / SESSION / IDENTITY["run"] / IDENTITY["mode"]
    folder.mkdir(parents=True)
    (state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
    (raw / "klines").mkdir()
    monkeypatch.setattr(runner, "STATE_DIR", state)
    monkeypatch.setattr(runner, "utc_now", lambda: NOW)
    monkeypatch.setattr(runner.time, "sleep", Mock())
    slack = Mock(return_value={"posted": True, "error": None})
    monkeypatch.setattr(local_ops, "slack", slack)

    account = {"account_id": config.account_id, "account_title": runner.ACCOUNT_TITLE,
               "account_type": 2, "market_id": runner.US_ACCOUNT_MARKET}
    aid = f"{SESSION}-us_open-{TICKER}-relaytest"
    order = {"approval_id": aid, "ticker": TICKER, "side": "BUY", "intent": "ENTER", "shares": 6,
             "limit_price": 337.6, "atr": 6.9565, "stop_atr_multiple": 2.5, "session_date": SESSION,
             "run": "us_open", "trade_id": None, "exit_type": None}
    ticket = {"approval_id": aid, "ticker": TICKER, "side": "BUY", "shares": 6, "limit_price": 337.6,
              "status": "ready", "reason": None, "test_fire": False,
              "ticket": executor.order_ticket(order, config)}
    ledger = {"positions": [], "pending_orders": executor.pending_from_tickets([ticket], [order], date.fromisoformat(SESSION), IDENTITY["run"]),
              "closed_trades": [], "realized_losses": 0, "peak_equity": 100000.0, "risk_multiplier": 1.0,
              "fees_paid": 0.0, "realized_pnl": 0.0, "orders_by_date": {}, "last_exit_dates": {},
              "flatten_pending": False}
    plan = {"identity": IDENTITY, "raw_dir": str(raw), "supervised": False, "account": account,
            "requests": []}
    plan["order_phase"] = {}
    plan["phase"] = "orders"
    put(state / "ledger.json", ledger)
    artifact = {"session_date": SESSION, "run": IDENTITY["run"], "ts_sgt": ts_sgt(EXECUTED),
                "dry_run": False, "orders_allowed": True, "tickets": [ticket], "cancels": []}
    put(state / "approved_orders.json", artifact)
    put(folder / "started.json", {**IDENTITY, "status": "started", "started_at": EXECUTED.isoformat()})
    put(folder / "work_started.json", {**IDENTITY, "actual_sgt": EXECUTED.isoformat()})
    output = {"run": IDENTITY["run"], "session_date": SESSION, "dry_run": False, "status": "done",
              "exit_code": 0, "tickets": copy.deepcopy([ticket]), "cancels": []}
    result = {**IDENTITY, "status": "done", "exit_code": 0, "output": output,
              "executed_at": ts_sgt(EXECUTED), "finished_at": ts_sgt(FINISHED),
              "order_artifact": copy.deepcopy(artifact),
              "ledger_sha256": completion.ledger_digest(state)}
    put(folder / "result.json", result)
    put(folder / "capture_plan.json", plan)

    def fake_invoke(action, identity):
        assert identity == IDENTITY, action
        if action == "finish":
            out = completion.complete(folder, state, logs, identity, config, NOW)
            return (0 if out["status"] == "reconciled" else 1), out
        raise AssertionError(f"unexpected lifecycle call: {action}")

    monkeypatch.setattr(runner, "invoke", Mock(side_effect=fake_invoke))
    broker = SimpleNamespace(rows=[], positions=positions(), cancels={}, sent=[])
    return SimpleNamespace(state=state, logs=logs, folder=folder, config=config, plan=plan,
                           account=account, aid=aid, ticket=ticket, broker=broker, slack=slack)


def start(relay):
    plan = json.loads((relay.folder / "capture_plan.json").read_text())
    return runner.orders_phase(IDENTITY, plan, relay.folder, relay.config, NOW)[1]


def adjust_positions(relay, row):
    """Mirror a recorded fill into the synthetic position list."""
    filled = int(row["cum_qty"])
    if not filled:
        return
    ticker = row["symbol"].removeprefix("US.")
    delta = filled if row["side"] == 1 else -filled
    rows = relay.broker.positions["data"]["positions"]
    current = next((r for r in rows if r["symbol"] == ticker), None)
    if current is None:
        rows.append(holding(delta))
    else:
        current["qty"] = str(int(current["qty"]) + delta)


def answer(relay, request, row_builder=None, reply=None):
    """The agent saves a raw reply for one request; `row_builder` shapes broker rows."""
    name, tool = request["name"], request["tool"]
    if request.get("send"):
        relay.broker.sent.append(request["arguments"])
        oid = "5001" if tool.endswith("input_order") else str(request["arguments"].get("order_id"))
        if tool.endswith("cancel_order"):
            relay.broker.cancels[oid] = True
            for row in relay.broker.rows:
                if row["order_id"] == oid:
                    filled = int(row["cum_qty"])
                    row.update(status=7 if filled else 5)
            doc = {"ret_code": 0, "ret_msg": "success", "data": {}}
        else:
            row = row_from(request, oid=oid, **(row_builder or {}))
            relay.broker.rows.append(row)
            adjust_positions(relay, row)
            doc = {"ret_code": 0, "ret_msg": "success", "data": {"order_id": oid}}
    elif name.startswith("order_history"):
        doc = page(relay.broker.rows)
    elif name == "order_positions":
        doc = relay.broker.positions
    else:
        raise AssertionError(name)
    put(request["save_to"], doc if reply is None else reply)
    return doc


def drive(relay, out, row_builder=None, *, skip=()):
    """Answer every queued request except `skip` names, then advance until finished."""
    steps, out = [], out
    for _ in range(20):
        for request in out.get("requests") or []:
            if request["name"] not in skip:
                answer(relay, request, row_builder)
        if not out.get("requests"):
            return steps
        out = runner.advance(IDENTITY, relay.folder, relay.config, NOW)[1]
        steps.append(out)
    raise AssertionError("relay did not finish")


def run_until_halt(relay, out, match):
    """Answer each queued request, advancing, until the runner refuses."""
    with pytest.raises(MissingData, match=match):
        for _ in range(20):
            for request in out.get("requests") or []:
                answer(relay, request)
            out = runner.advance(IDENTITY, relay.folder, relay.config, NOW)[1]
    return out


def ledger(relay):
    return json.loads((relay.state / "ledger.json").read_text())


def control(relay):
    return (relay.state / "CONTROL.md").read_text(encoding="utf-8").strip()


def test_filled_entry_relays_orders_confirms_and_reconciles(relay):
    out = drive(relay, start(relay))
    assert out[-1]["finish"]["status"] == "reconciled", out[-1]["finish"]
    assert [args["text"] for args in relay.broker.sent] == [order_phase.remark(IDENTITY, relay.aid)]
    assert relay.broker.sent[0]["symbol"] == "US.GLD" and relay.broker.sent[0]["qty"] == "6"
    assert [(p["ticker"], p["shares"]) for p in ledger(relay)["positions"]] == [(TICKER, 6)]
    assert ledger(relay)["pending_orders"] == []
    assert [int(f["filled_qty"]) for f in trade_journal.read_fills(relay.logs)] == [6]
    lines = [call.args[0] for call in relay.slack.call_args_list]
    assert any(line.startswith("US Trend Desk ORDER GLD BUY 6") for line in lines)
    assert any(line.startswith("US Trend Desk FILL GLD BUY 6") for line in lines)
    assert control(relay) == "RUN"
    claim = json.loads((order_phase.claim_path(relay.state, IDENTITY, "place", relay.aid)).read_text())
    assert claim["reply_order_id"] == "5001"


def test_working_order_is_pending_and_the_next_run_reconciles_it(relay):
    out = drive(relay, start(relay), {"status": 2, "cum": 0})
    assert out[-1]["finish"]["status"] == "reconciled"
    assert [(o["approval_id"], o["filled_qty"]) for o in ledger(relay)["pending_orders"]] == [(relay.aid, 0)]
    assert out[-1]["finish"]["pending"][0]["status"] == "SUBMITTED"
    assert not list((relay.state / "orders" / "claims" / SESSION / IDENTITY["run"]).glob("cancel-*.json"))
    assert control(relay) == "RUN"


def test_partial_fill_keeps_the_position_and_cancels_the_remainder_once(relay):
    out = drive(relay, start(relay), {"status": 3, "cum": 3})
    assert out[-1]["finish"]["status"] == "reconciled"
    assert [(p["ticker"], p["shares"]) for p in ledger(relay)["positions"]] == [(TICKER, 3)]
    assert ledger(relay)["pending_orders"] == []
    assert relay.broker.cancels == {"5001": True}
    sent_cancels = [args for args in relay.broker.sent if "order_id" in args]
    assert [c["order_id"] for c in sent_cancels] == ["5001"]
    claims = sorted(p.name for p in (relay.state / "orders" / "claims" / SESSION / IDENTITY["run"]).glob("cancel-*.json"))
    assert claims == ["cancel-5001.json"]
    assert out[-1].get("finish_exit_code") == 0


def test_missing_relayed_reply_stops_without_a_second_send(relay):
    out = start(relay)
    with pytest.raises(MissingData, match="no resend"):
        runner.advance(IDENTITY, relay.folder, relay.config, NOW)
    assert relay.broker.sent == []
    plan = json.loads((relay.folder / "capture_plan.json").read_text())
    assert [r["name"] for r in plan["requests"]] == [f"send-{relay.aid}"]


def test_rewritten_saved_reply_is_rejected(relay):
    out = start(relay)
    put(out["requests"][0]["save_to"], {"ret_code": 0, "data": {"order_id": "5001", "order_id_str": "5001"}})
    with pytest.raises(MissingData, match="rewritten"):
        runner.advance(IDENTITY, relay.folder, relay.config, NOW)
    assert not list((relay.state / "orders" / "claims" / SESSION).glob("*/cancel-*.json"))


def test_altered_relayed_order_argument_is_a_halt(relay):
    out = start(relay)
    answer(relay, out["requests"][0], {"qty": 7, "cum": 7})
    run_until_halt(relay, runner.advance(IDENTITY, relay.folder, relay.config, NOW)[1],
                   "differs from intent")
    assert control(relay) == "HALT"
    assert ledger(relay)["positions"] == []


def test_rows_from_another_account_are_a_halt(relay):
    out = start(relay)
    answer(relay, out["requests"][0], {"acc_id": "9900002"})
    run_until_halt(relay, runner.advance(IDENTITY, relay.folder, relay.config, NOW)[1],
                   "another account")
    assert control(relay) == "HALT"


def test_ambiguous_history_rows_are_a_halt(relay):
    out = start(relay)
    answer(relay, out["requests"][0])
    duplicate = copy.deepcopy(relay.broker.rows[0])
    duplicate["order_id"] = "5002"
    relay.broker.rows.append(duplicate)
    run_until_halt(relay, runner.advance(IDENTITY, relay.folder, relay.config, NOW)[1],
                   "ambiguous")
    assert control(relay) == "HALT"


def test_incomplete_history_pagination_is_a_halt(relay):
    out = start(relay)
    answer(relay, out["requests"][0])
    history = runner.advance(IDENTITY, relay.folder, relay.config, NOW)[1]
    assert history["requests"][0]["name"] == "order_history_1"
    put(history["requests"][0]["save_to"], page(relay.broker.rows, has_more=True, next_key="0"))
    with pytest.raises(MissingData, match="pagination is incomplete"):
        runner.advance(IDENTITY, relay.folder, relay.config, NOW)
    assert control(relay) == "HALT"


def test_position_mismatch_halts_instead_of_applying_the_fill(relay):
    out = start(relay)
    relay.broker.positions = positions(holding(5))
    out = drive(relay, out)
    assert out[-1]["finish"]["status"] == "UNRESOLVED"
    assert ledger(relay)["positions"] == []
    assert control(relay) == "HALT"
