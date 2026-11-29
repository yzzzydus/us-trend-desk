"""Final-flatten retry ladder and market fallback, driven through the real relay code.

The test is the agent: it answers each queued request with synthetic Moomoo replies, moves a
fake clock when the runner waits, and lets `finish` run the real broker completion.
"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import flatten_ladder
import local_ops
import order_completion as completion
import order_executor as executor
import order_phase
import scheduled_run as runner
import trade_journal
from conftest import confirmed, position
from desk_common import MissingData, ts_sgt

SESSION = "2026-11-27"
TICKER = "MSFT"
LAST = 340.0
LEG1_LIMIT = round(LAST * (1 - 0.2 / 100), 2)
EXECUTED = datetime(2026, 11, 27, 17, 30, 0, tzinfo=timezone.utc)      # 12:30 ET
START = datetime(2026, 11, 27, 17, 31, 0, tzinfo=timezone.utc)         # 12:31 ET
CLOSE = datetime(2026, 11, 27, 18, 0, 0, tzinfo=timezone.utc)          # 13:00 ET half day
FAST = {"run": "us_mid", "check_after_seconds": 30, "market_minutes_before_close": 2,
        "aggress_step_pct": 0.15, "max_attempts": 5}
MARKET_ONLY = {**FAST, "max_attempts": 1}


def identity(run):
    return {"run": run, "session_date": SESSION, "mode": "live"}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=float(seconds))


class Broker:
    """Rows, holdings and a fresh last price; `fills(args, nth_place)` decides each send."""

    def __init__(self, clock, qty=10, fills=None):
        self.clock = clock
        self.qty = {TICKER: qty}
        self.last = {TICKER: LAST}
        self.rows = []
        self.sent = []
        self.cancels = {}
        self.next_id = 5000
        self.fills = fills or (lambda args, nth: (2, 0))
        self.placed = 0

    def positions_doc(self):
        return {"ret_code": 0, "ret_msg": "success", "data": {"positions": [
            {"symbol": f"US.{t}", "market": executor.US_ACCOUNT_MARKET, "qty": str(q)}
            for t, q in self.qty.items() if q]}}

    def snapshot_doc(self, tickers):
        return {"ret_code": 0, "ret_msg": "success", "data": {"snapshot_list": [
            {"code": f"US.{t}", "name": f"{t} Name", "last_price": self.last[t]}
            for t in tickers if t in self.last]}}

    def place(self, args):
        self.placed += 1
        status, cum = self.fills(args, self.placed)
        total = int(args["qty"])
        cum = total if status == 4 and not cum else cum
        oid = str(self.next_id)
        self.next_id += 1
        now = str(int(self.clock.now.timestamp() * 1_000_000))
        price = args.get("price") or f"{self.last[args['symbol'][3:]]:.2f}"
        self.rows.append({
            "order_id": oid, "status": status, "qty": str(total), "cum_qty": str(cum),
            "price": price, "avg_fill_price": price if cum else "0", "side": args["order_side"],
            "symbol": args["symbol"], "text": args["text"], "order_type": args["order_type"],
            "order_trade_time_type": args["order_trade_time_type"],
            "create_time": now, "update_time": now, "market": 2})
        if cum:
            self.qty[args["symbol"][3:]] -= cum
        return oid

    def cancel(self, oid):
        row = next(r for r in self.rows if r["order_id"] == str(oid))
        row["status"] = 7 if int(row["cum_qty"]) else 5
        row["update_time"] = str(int(self.clock.now.timestamp() * 1_000_000))
        self.cancels[str(oid)] = True


def put(path, doc):
    runner.automation_run.atomic_json(Path(path), doc)


def build(tmp_path, monkeypatch, config, *, run="us_mid", start=START, settings=FAST,
          fills=None, qty=10, supervised=False):
    clock = Clock(start)
    confirmed_config = confirmed(config)
    monkeypatch.setenv("FTSD_SESSION_DATE", SESSION)
    monkeypatch.setattr(runner, "utc_now", clock)
    monkeypatch.setattr(runner, "_pause", lambda seconds: clock.advance(seconds))
    monkeypatch.setattr(local_ops, "flatten_settings", lambda schedule=None: dict(settings))
    slack = Mock(return_value={"posted": True, "error": None})
    monkeypatch.setattr(local_ops, "slack", slack)

    state, logs, raw = tmp_path / "state", tmp_path / "logs", tmp_path / "raw"
    for folder in (state, logs, raw):
        folder.mkdir()
    ident = identity(run)
    folder = state / "run_records" / SESSION / run / "live"
    folder.mkdir(parents=True)
    (state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
    (raw / "klines").mkdir()
    monkeypatch.setattr(runner, "STATE_DIR", state)

    broker = Broker(clock, qty=qty, fills=fills)
    pos = position(TICKER, shares=qty, entry=330.0, stop=320.0, trade_id="T-MSFT")
    aid = f"{SESSION}-{run}-{TICKER}-flatten-a1"
    order = {"approval_id": aid, "ticker": TICKER, "side": "SELL", "intent": "EXIT", "shares": qty,
             "limit_price": LEG1_LIMIT, "session_date": SESSION, "run": run, "trade_id": "T-MSFT",
             "exit_type": "flatten_all", "atr": 3.0, "stop_atr_multiple": 2.5}
    ticket = {"approval_id": aid, "ticker": TICKER, "side": "SELL", "shares": qty,
              "limit_price": LEG1_LIMIT, "status": "ready", "reason": None, "test_fire": False,
              "ticket": executor.order_ticket(order, confirmed_config)}
    ledger = {"positions": [pos], "closed_trades": [], "last_exit_dates": {},
              "pending_orders": executor.pending_from_tickets([ticket], [order], date.fromisoformat(SESSION), run),
              "realized_pnl": 0.0, "fees_paid": 0.0, "flatten_pending": True}
    artifact = {"session_date": SESSION, "run": run, "ts_sgt": ts_sgt(EXECUTED), "dry_run": False,
                "orders_allowed": True, "flatten": True, "cancel_working_entries": True,
                "tickets": [ticket], "cancels": []}
    put(state / "ledger.json", ledger)
    put(state / "approved_orders.json", artifact)
    output = {"run": run, "session_date": SESSION, "dry_run": False, "status": "done",
              "exit_code": 0, "tickets": copy.deepcopy([ticket]), "cancels": []}
    put(folder / "result.json", {**ident, "status": "done", "exit_code": 0, "output": output,
                                 "executed_at": ts_sgt(EXECUTED), "finished_at": ts_sgt(EXECUTED),
                                 "order_artifact": copy.deepcopy(artifact),
                                 "ledger_sha256": completion.ledger_digest(state)})
    put(folder / "started.json", {**ident, "status": "started", "started_at": EXECUTED.isoformat()})
    put(folder / "work_started.json", {**ident, "actual_sgt": EXECUTED.isoformat()})
    positions_path = folder / "positions-1.json"
    put(positions_path, broker.positions_doc())
    plan = {"identity": ident, "raw_dir": str(raw), "supervised": supervised,
            "responses": {"positions": {"path": str(positions_path), "issued_at": EXECUTED.isoformat()}},
            "account": {"account_id": confirmed_config.account_id,
                        "account_title": runner.ACCOUNT_TITLE, "account_type": 2,
                        "market_id": executor.US_ACCOUNT_MARKET},
            "requests": [], "phase": "orders", "order_phase": {}}
    put(folder / "capture_plan.json", plan)

    def fake_invoke(action, ident_):
        assert action == "finish" and ident_ == ident
        out = completion.complete(folder, state, logs, ident_, confirmed_config, clock.now)
        return (0 if out["status"] == "reconciled" else 1), out

    monkeypatch.setattr(runner, "invoke", Mock(side_effect=fake_invoke))

    def answer(request):
        name, tool, args = request["name"], request["tool"], request["arguments"]
        if request.get("send"):
            broker.sent.append(dict(args))
            if tool.endswith("cancel_order"):
                broker.cancel(args["order_id"])
                doc = {"ret_code": 0, "ret_msg": "success", "data": {}}
            else:
                oid = broker.place(args)
                doc = {"ret_code": 0, "ret_msg": "success", "data": {"order_id": oid}}
        elif name.startswith("order_history"):
            doc = {"ret_code": 0, "ret_msg": "success", "data": {"orders": broker.rows},
                   "pagination": {"has_more": False, "next_key": "0"}}
        elif name == "order_positions":
            doc = broker.positions_doc()
        elif name.startswith("flatten_quote"):
            doc = broker.snapshot_doc([code[3:] for code in args["code_list"]])
        else:
            raise AssertionError(name)
        put(request["save_to"], doc)

    relay = SimpleNamespace(clock=clock, state=state, logs=logs, folder=folder,
                            config=confirmed_config, broker=broker, slack=slack,
                            answer=answer, ident=ident, aid=aid)
    return relay


def start(relay):
    plan = json.loads((relay.folder / "capture_plan.json").read_text())
    return runner.orders_phase(relay.ident, plan, relay.folder, relay.config, relay.clock.now)[1]


def pump(relay, out, limit=150):
    steps = []
    for _ in range(limit):
        for request in out.get("requests") or []:
            relay.answer(request)
        if out.get("finish") or out.get("phase") == "finished":
            return steps, out
        out = runner.advance(relay.ident, relay.folder, relay.config, relay.clock.now)[1]
        steps.append(out)
    raise AssertionError(f"relay did not finish: {json.dumps(out, default=str)[:400]}")


def ledger(relay):
    return json.loads((relay.state / "ledger.json").read_text())


def lines(relay):
    return [call.args[0] for call in relay.slack.call_args_list]


def test_limit_retry_cancels_the_remainder_and_sells_the_broker_quantity(tmp_path, monkeypatch, config):
    relay = build(tmp_path, monkeypatch, config, fills=lambda args, nth: (3, 6) if nth == 1 else (4, 0))
    _, out = pump(relay, start(relay))
    assert out["status"] == "reconciled", out["finish"]
    places = [a for a in relay.broker.sent if "order_type" in a]
    assert [a["order_type"] for a in places] == [1, 1]
    assert "price" in places[1]
    assert float(places[1]["price"]) < float(places[0]["price"])
    assert places[1]["qty"] == "4"
    assert ledger(relay)["positions"] == []
    assert ledger(relay)["pending_orders"] == []
    assert [int(f["filled_qty"]) for f in trade_journal.read_fills(relay.logs)] == [6, 4]
    assert "US Trend Desk FLAT 2026-11-27 final positions: none" in lines(relay)
    legs = json.loads((relay.folder / "flatten_legs.json").read_text())
    assert [(leg["shares"], leg["order_type"]) for leg in legs["legs"]] == [(4, "limit")]


def test_working_sell_is_cancelled_then_the_market_order_ends_flat(tmp_path, monkeypatch, config):
    relay = build(tmp_path, monkeypatch, config, settings=MARKET_ONLY,
                  fills=lambda args, nth: (2, 0) if nth == 1 else (4, 0))
    _, out = pump(relay, start(relay))
    assert out["status"] == "reconciled", out["finish"]
    market = [a for a in relay.broker.sent if a.get("order_type") == 3]
    assert len(market) == 1 and "price" not in market[0] and market[0]["qty"] == "10"
    assert relay.broker.sent[-1] is market[0]
    assert relay.clock.now == CLOSE - timedelta(minutes=2)
    retry_aid = relay.aid[:-1] + "2"
    claims = sorted(p.name for p in order_phase.claims_dir(relay.state, relay.ident).glob("*.json"))
    assert claims == [f"cancel-5000.json", f"place-{relay.aid}.json", f"place-{retry_aid}.json"]
    assert "US Trend Desk FLAT 2026-11-27 final positions: none" in lines(relay)


def test_unfilled_market_orders_end_with_a_final_positions_line_and_halt(tmp_path, monkeypatch, config):
    relay = build(tmp_path, monkeypatch, config, settings=MARKET_ONLY,
                  fills=lambda args, nth: (2, 0) if nth == 1 else ((3, 4) if nth == 2 else (2, 0)))
    with pytest.raises(MissingData, match="flatten incomplete"):
        pump(relay, start(relay))
    assert "US Trend Desk FLAT 2026-11-27 final positions: MSFT 6" in lines(relay)
    assert (relay.state / "CONTROL.md").read_text(encoding="utf-8").strip() == "HALT"
    assert any(a.get("order_type") == 3 for a in relay.broker.sent)


def test_supervised_flatten_sends_every_leg_without_an_approval_pause(tmp_path, monkeypatch, config):
    relay = build(tmp_path, monkeypatch, config, settings=MARKET_ONLY, supervised=True,
                  fills=lambda args, nth: (2, 0) if nth == 1 else (4, 0))
    _, out = pump(relay, start(relay))
    assert out["status"] == "reconciled", out["finish"]
    assert [a["order_type"] for a in relay.broker.sent if "order_type" in a] == [1, 3]
    assert not (relay.folder / "supervised.json").exists(), "exits never pause for a code"
    assert any(line.startswith("US Trend Desk EXIT SENT MSFT SELL") for line in lines(relay))


def test_the_ladder_is_inactive_for_runs_it_is_not_configured_for(tmp_path, monkeypatch, config):
    relay = build(tmp_path, monkeypatch, config, run="us_open")
    _, out = pump(relay, start(relay))
    assert out["status"] == "reconciled", out["finish"]
    assert len(relay.broker.sent) == 1
    assert [p["shares"] for p in ledger(relay)["positions"]] == [10]
    assert not (relay.folder / "flatten_legs.json").exists()


def test_a_missing_retry_quote_stops_without_sending(tmp_path, monkeypatch, config):
    relay = build(tmp_path, monkeypatch, config)
    relay.broker.last = {}
    out = start(relay)
    with pytest.raises(MissingData, match="flatten quote for MSFT"):
        pump(relay, out)
    assert [a["order_type"] for a in relay.broker.sent if "order_type" in a] == [1]
    assert (relay.state / "CONTROL.md").read_text(encoding="utf-8").strip() == "RUN"


def test_next_leg_timing_across_the_close():
    settings = {"check_after_seconds": 180, "market_minutes_before_close": 10, "max_attempts": 8}
    assert flatten_ladder.next_leg(START, CLOSE, settings, 1) == {
        "kind": "limit", "retry_after": START + timedelta(seconds=180)}
    late = CLOSE - timedelta(minutes=12)
    assert flatten_ladder.next_leg(late, CLOSE, settings, 1) == {
        "kind": "market", "retry_after": CLOSE - timedelta(minutes=10)}
    assert flatten_ladder.next_leg(CLOSE - timedelta(minutes=9), CLOSE, settings, 2) == {
        "kind": "market", "retry_after": None}
    assert flatten_ladder.next_leg(CLOSE, CLOSE, settings, 2) is None
    assert flatten_ladder.next_leg(START, CLOSE, settings, 8)["kind"] == "market"


def test_leg_limit_deepens_but_stays_inside_the_deviation_guard(config):
    settings = {"aggress_step_pct": 0.15}
    prices = [flatten_ladder.leg_limit(100.0, config, settings, n) for n in (2, 3, 40)]
    assert prices[0] == 99.65 and prices[1] == 99.5
    assert prices[2] == round(100.0 * (1 - config.risk["limits"]["max_price_deviation_pct"] * 0.9 / 100), 2)
    assert prices[0] > prices[1] > prices[2]


def test_holdings_reads_nonzero_rows():
    doc = {"data": {"positions": [
        {"symbol": "US.MSFT", "qty": "3"}, {"symbol": "US.XOM", "qty": 0}, {"symbol": "US.GLD", "qty": 2}]}}
    assert flatten_ladder.holdings(doc, "9900001") == {"MSFT": 3, "GLD": 2}
    with pytest.raises(MissingData, match="US broker position symbol"):
        flatten_ladder.holdings({"data": {"positions": [{"symbol": "HK.00700", "qty": 1}]}}, "9900001")


def test_load_schedule_validates_the_ladder(tmp_path, monkeypatch):
    doc = local_ops.SCHEDULE_PATH.read_text(encoding="utf-8")
    broken = tmp_path / "schedule.yaml"
    broken.write_text(doc.replace("market_minutes_before_close: 10", "market_minutes_before_close: -1"),
                      encoding="utf-8")
    monkeypatch.setattr(local_ops, "SCHEDULE_PATH", broken)
    with pytest.raises(ValueError, match="market_minutes_before_close"):
        local_ops.load_schedule()
