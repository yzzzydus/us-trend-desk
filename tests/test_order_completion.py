"""Offline completion contracts: synthetic evidence, real reconciliation, temp roots only.

The two paper rows below are explicit regression fixtures, never loaded from the
production ledger or broker artifacts. No worker, broker, Slack, git, or network
call is permitted. Only the finalizer subprocess boundary is explicitly mocked.
"""

from __future__ import annotations

import copy
import json
import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import automation_run as automation
import desk_common as dc
import load_config
import local_ops
import order_completion as completion
import order_executor as executor
import order_phase
import run_cycle
import run_lifecycle
import sync_memory
import trade_journal
from conftest import confirmed, position
from test_automation_run import read_json, snapshot, write_json


DAY = date(2026, 11, 19)
NAMESPACE = "order-completion-contract-tests"
ACCOUNT_TITLE = "Moomoo x Qoder AI Paper Trading Agent Challenge"
ABSENT = object()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Block subprocess entry points as well as both high/low-level networking."""
    process = Mock(side_effect=AssertionError("unexpected subprocess (including git/broker)"))
    network = Mock(side_effect=AssertionError("unexpected network access"))
    slack = Mock(return_value={"posted": True, "error": None})
    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, process)
    monkeypatch.setattr(os, "system", process)
    monkeypatch.setattr(local_ops.urllib.request, "urlopen", network)
    monkeypatch.setattr(socket, "create_connection", network)
    monkeypatch.setattr(socket.socket, "connect", network)
    monkeypatch.setattr(socket.socket, "connect_ex", network)
    monkeypatch.setattr(local_ops, "slack", slack)
    monkeypatch.setattr(sync_memory, "sync_from_env", network)
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("FTSD_MEMORY_STORE", raising=False)
    monkeypatch.setenv("FTSD_VALIDATION", NAMESPACE)
    monkeypatch.setenv("FTSD_SESSION_DATE", DAY.isoformat())
    yield SimpleNamespace(process=process, network=network, slack=slack)
    network.assert_not_called()
    for call in slack.call_args_list:
        assert "SLACK_WEBHOOK_URL" not in json.dumps(call.args), "the webhook must never be passed"


@pytest.fixture
def paper_rows():
    buy = {
        "aux_price": None, "avg_fill_price": "337.026", "create_time": "1795105025000000",
        "cum_qty": "6", "market": 2, "order_id": "3118276", "order_trade_time_type": 1,
        "order_type": 1, "price": "337.6", "qty": "6", "side": 1, "status": 4,
        "stock_name": "SPDR Gold ETF", "symbol": "GLD",
        "text": "TEST_FIRE 20261119-supervised_test_fire-GLD-b53acda313",
        "time_in_force": 0, "update_time": "1795105035000000",
    }
    sell = {**buy, "order_id": "3118411", "side": 2, "price": "337.16",
            "avg_fill_price": "337.46", "create_time": "1795107600000000",
            "update_time": "1795107603000000",
            "text": "TEST_FIRE 20261119-supervised_close-GLD-e3b10d943f"}
    return {"BUY": buy, "SELL": sell}


def micros(stamp):
    return str(int(stamp.timestamp() * 1_000_000))


def from_micros(value):
    return datetime.fromtimestamp(int(value) / 1_000_000, timezone.utc)


def put(doc, key, value):
    if value is ABSENT:
        doc.pop(key, None)
    else:
        doc[key] = copy.deepcopy(value)


class Case:
    """Persist independent input snapshots; drift tests intentionally bypass save()."""

    def save(self):
        write_json(self.state / "ledger.json", self.ledger)
        write_json(self.state / "approved_orders.json", self.artifact)
        self.evidence.update(order_artifact=copy.deepcopy(self.artifact),
                             ledger_sha256=completion.ledger_digest(self.state))
        write_json(self.record / "result.json", self.evidence)
        write_json(self.record / "broker_evidence.json", self.bundle)

    def plan(self, now=None):
        return completion.plan(self.record, self.state, self.logs, self.identity,
                               self.config, now or self.now)

    def complete(self):
        return completion.complete(self.record, self.state, self.logs, self.identity,
                                   self.config, self.now)

    def set_positions(self, quantity):
        self.bundle["positions"]["data"]["positions"] = (
            [{"symbol": self.row["symbol"], "market": executor.US_ACCOUNT_MARKET,
              "qty": str(quantity)}] if quantity else [])

    def set_actions(self, *, tickets=None, cancels=None):
        for key, value in (("tickets", tickets), ("cancels", cancels)):
            if value is not None:
                self.artifact[key] = copy.deepcopy(value)
                self.evidence["output"][key] = copy.deepcopy(
                    [ticket for ticket in value if ticket.get("status") == "ready"]
                    if key == "tickets" else value)


@pytest.fixture
def make_case(tmp_path, config, paper_rows):
    roots = []

    def make(side="BUY", run="us_mid"):
        case = Case()
        case.config = copy.deepcopy(config)
        assert case.config.account_confirmed
        assert case.config.account_id == case.config.strategy["accounts"]["competition_account_id"]
        case.root = tmp_path / f"project-{len(roots)}"
        roots.append(case.root)
        case.runtime = case.root / "data" / "validation" / NAMESPACE
        case.state, case.logs = case.runtime / "state", case.runtime / "logs"
        case.state.mkdir(parents=True)
        case.logs.mkdir()
        case.identity = {"run": run, "session_date": DAY.isoformat(), "mode": "live"}
        case.record = case.state / "run_records" / DAY.isoformat() / run / "live"
        case.row = copy.deepcopy(paper_rows[side or "BUY"])
        created = from_micros(case.row["create_time"])
        executed = created - timedelta(seconds=1)
        finished = from_micros(case.row["update_time"])
        case.now = finished + timedelta(seconds=1)
        case.ledger = copy.deepcopy(run_cycle.LEDGER_DEFAULTS)
        case.ledger["peak_equity"] = case.config.strategy["accounts"]["starting_equity_usd"]
        shares = int(case.row["qty"])
        ticker = case.row["symbol"]
        assert ticker in case.config.strategy["universe"]
        case.aid = case.row["text"].removeprefix("TEST_FIRE ")
        case.order = {"approval_id": case.aid, "ticker": ticker, "side": side or "BUY",
                      "shares": shares, "limit_price": float(case.row["price"]),
                      "intent": "EXIT" if side == "SELL" else "ENTER", "atr": 6.956520163696077,
                      "stop_atr_multiple": case.config.strategy["exit"]["stop_atr_multiple"],
                      "test_fire": True}
        if side == "SELL":
            entry = float(paper_rows["BUY"]["avg_fill_price"])
            stop = entry - case.order["atr"] * case.order["stop_atr_multiple"]
            pos = position(ticker, shares=shares, entry=entry, stop=stop, atr=case.order["atr"],
                           entry_date=DAY.isoformat(), test_fire=True,
                           entry_fees=case.config.strategy["fees"]["per_order_usd"])
            case.ledger["positions"] = [pos]
            case.order.update(trade_id=pos["trade_id"], exit_type="supervised_close")
        ticket = {k: case.order[k] for k in ("approval_id", "ticker", "side", "shares", "limit_price")}
        ticket.update(status="ready", test_fire=True, ticket=executor.order_ticket(case.order, case.config))
        tickets = [ticket] if side else []
        case.ledger["pending_orders"] = executor.pending_from_tickets(tickets, [case.order], DAY, run)
        case.artifact = {"run": run, "session_date": DAY.isoformat(), "ts_sgt": dc.ts_sgt(executed),
                         "dry_run": False, "orders_allowed": True, "tickets": tickets, "cancels": []}
        output = {"run": run, "session_date": DAY.isoformat(), "dry_run": False, "status": "done",
                  "exit_code": 0, "tickets": copy.deepcopy(tickets), "cancels": []}
        case.evidence = {**case.identity, "status": "done", "exit_code": 0, "output": output,
                         "executed_at": dc.ts_sgt(executed), "finished_at": dc.ts_sgt(finished)}
        account = {"account_id": case.config.account_id, "account_title": ACCOUNT_TITLE,
                   "account_type": 2, "market_id": executor.US_ACCOUNT_MARKET}
        case.bundle = {
            **case.identity, "acc_id": case.config.account_id, "market": executor.US_ACCOUNT_MARKET,
            "account": account,
            "fetched_at": case.now.isoformat(),
            "orders_query": {"acc_id": case.config.account_id, "market": executor.US_ACCOUNT_MARKET},
            "orders": {"ret_code": 0, "ret_msg": "success",
                       "data": {"orders": [case.row] if side else []},
                       "pagination": {"has_more": False, "next_key": "0"}},
            "positions": {"ret_code": 0, "ret_msg": "success",
                          "data": {"positions": []}},
        }
        case.set_positions(shares if side == "BUY" else 0)
        (case.state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
        write_json(case.record / "started.json", {**case.identity, "status": "started", "retry": False,
                                                  "started_at": executed.isoformat()})
        write_json(case.record / "work_started.json", {**case.identity, "actual_sgt": executed.isoformat()})
        case.save()
        return case

    return make


def assert_refused(case, match=None):
    """Both the pure plan and the durable fail-closed API must reject the evidence."""
    before = snapshot(case.runtime)
    with pytest.raises(completion.ERRORS, match=match):
        case.plan()
    assert snapshot(case.runtime) == before, "plan must not mutate any bytes or mtimes"
    ledger_before, logs_before = snapshot(case.state), snapshot(case.logs)
    result = case.complete()
    assert result["status"] == "UNRESOLVED", result
    assert result["tickets"] == result["cancels"] == []
    assert result["reason"]
    assert (case.state / "CONTROL.md").read_text(encoding="utf-8").strip() == "HALT"
    assert (case.record / "completion_started.json").exists()
    assert read_json(case.record / "reconciliation.json")["status"] == "UNRESOLVED"
    assert not (case.record / "completed.json").exists()
    after = snapshot(case.state)
    for name, value in ledger_before.items():
        if name != "CONTROL.md":
            assert after[name] == value, f"refusal changed {name}"
    assert snapshot(case.logs) == logs_before
    return result


@pytest.mark.parametrize("side,oid,price", [("BUY", "3118276", 337.026), ("SELL", "3118411", 337.46)])
def test_actual_paper_payload_plan_is_pure_and_complete_records_one_fill(make_case, side, oid, price):
    case = make_case(side)
    before = snapshot(case.runtime)
    inputs = copy.deepcopy((case.identity, case.config, case.bundle, case.evidence))
    planned = case.plan()
    assert snapshot(case.runtime) == before
    assert (case.identity, case.config, case.bundle, case.evidence) == inputs
    assert planned["reports"][case.aid] == {
        "order_id": oid, "status": "FILLED_ALL", "raw_status": 4,
        "filled_qty": 6, "avg_fill_price": price,
    }
    assert len(planned["fills"]) == 1
    assert planned["fills"][0]["test_fire"] is True
    assert case.complete()["status"] == "reconciled"
    assert read_json(case.state / "ledger.json") == planned["ledger"]
    fills, decisions = trade_journal.read_fills(case.logs), trade_journal.read_decisions(case.logs)
    assert len(fills) == len(decisions) == 1
    assert fills[0]["order_id"] == oid and int(fills[0]["filled_qty"]) == 6
    assert float(fills[0]["fill_price"]) == price
    assert decisions[0]["action"] == ("ENTER" if side == "BUY" else "EXIT")
    assert decisions[0]["rule_fired"] == "broker_completion"
    assert read_json(case.record / "reconciliation.json")["status"] == "reconciled"
    assert read_json(case.record / "completion_started.json")["status"] == "UNRESOLVED"
    assert not (case.record / "completed.json").exists(), "only the lifecycle finalizer completes a run"
    assert (case.state / "CONTROL.md").read_text(encoding="utf-8").strip() == "RUN"


@pytest.mark.parametrize("run", automation.ORDER_RUNS)
@pytest.mark.parametrize("refused_ticket", [False, True])
def test_no_order_success_requires_complete_empty_history_and_flat_positions(make_case, run, refused_ticket):
    case = make_case(None, run)
    if refused_ticket:
        case.set_actions(tickets=[{"status": "refused", "reason": "synthetic veto"}])
        case.save()
    before = snapshot(case.runtime)
    plan = case.plan()
    assert plan["fills"] == [] and plan["reports"] == {}
    assert plan["ledger"] == case.ledger
    assert snapshot(case.runtime) == before
    assert case.complete()["status"] == "reconciled"
    assert trade_journal.read_fills(case.logs) == trade_journal.read_decisions(case.logs) == []


@pytest.mark.parametrize("as_string", [False, True])
@pytest.mark.parametrize("status,filled,terminal", [
    (1, 0, False), (2, 0, False), (3, 3, False), (4, 6, True),
    (5, 0, True), (6, 0, True), (7, 3, True),
])
def test_all_documented_sim_statuses(make_case, as_string, status, filled, terminal):
    case = make_case()
    case.row.update(status=str(status) if as_string else status, cum_qty=str(filled),
                    avg_fill_price=case.row["avg_fill_price"] if filled else "0")
    case.set_positions(filled)
    case.save()
    plan = case.plan()
    report = plan["reports"][case.aid]
    assert report["raw_status"] == case.row["status"]
    assert report["status"] == completion.SIM_STATUS_MAP[str(status)]
    assert report["filled_qty"] == filled
    assert [f["filled_qty"] for f in plan["fills"]] == ([filled] if filled else [])
    if terminal:
        assert plan["ledger"]["pending_orders"] == []
        assert plan["pending"] == []
    else:
        assert [o["approval_id"] for o in plan["ledger"]["pending_orders"]] == [case.aid]
        assert plan["ledger"]["pending_orders"][0]["filled_qty"] == filled
        assert [p["status"] for p in plan["pending"]] == [report["status"]]
    assert case.complete()["status"] == "reconciled"
    assert len(trade_journal.read_fills(case.logs)) == (1 if filled else 0)


def test_partial_fill_keeps_position_and_pending_is_not_a_halt(make_case):
    case = make_case()
    case.row.update(status=3, cum_qty="3")
    case.set_positions(3)
    case.save()
    result = case.complete()
    assert result["status"] == "reconciled"
    ledger = read_json(case.state / "ledger.json")
    assert [p["shares"] for p in ledger["positions"]] == [3]
    assert ledger["positions"][0]["stop"] == pytest.approx(
        337.026 - case.order["atr"] * case.order["stop_atr_multiple"])
    assert [(o["approval_id"], o["filled_qty"]) for o in ledger["pending_orders"]] == [(case.aid, 3)]
    assert result["pending"] == [{"approval_id": case.aid, "order_id": "3118276",
                                  "status": "FILLED_PART", "filled_qty": 3, "shares": 6}]
    assert (case.state / "CONTROL.md").read_text(encoding="utf-8").strip() == "RUN"


def test_working_order_is_pending_and_reported_on_slack(make_case, offline):
    case = make_case()
    case.row.update(status=2, cum_qty="0", avg_fill_price="0")
    case.set_positions(0)
    case.save()
    result = case.complete()
    assert result["status"] == "reconciled" and result["pending"][0]["status"] == "SUBMITTED"
    assert trade_journal.read_fills(case.logs) == []
    lines = [call.args[0] for call in offline.slack.call_args_list]
    assert any(line.startswith(f"US Trend Desk WORKING {case.aid} filled 0/6") for line in lines)


def test_relay_bundle_leaves_slack_to_the_order_phase(make_case, offline):
    case = make_case()
    case.bundle["relay"] = True
    case.save()
    result = case.complete()
    assert result["status"] == "reconciled" and result["slack"] == []
    offline.slack.assert_not_called()


def prior_working_order(case, *, filled=3, journal_filled=3, **row_overrides):
    prior = (DAY - timedelta(days=1)).isoformat()
    aid = "20261118-us_open-GLD-prior1"
    order = {"approval_id": aid, "ticker": "GLD", "side": "BUY", "intent": "ENTER", "shares": 6,
             "limit_price": 337.6, "atr": 6.956520163696077,
             "stop_atr_multiple": case.config.strategy["exit"]["stop_atr_multiple"],
             "session_date": prior, "run": "us_open", "trade_id": None, "exit_type": None,
             "filled_qty": filled, "fee_booked": True}
    case.ledger["pending_orders"].append(order)
    case.ledger["positions"] = [position(
        "GLD", shares=filled, entry=337.026, entry_date=prior, trade_id=aid,
        stop=337.026 - order["atr"] * order["stop_atr_multiple"])]
    case.ledger["fees_paid"] = case.config.strategy["fees"]["per_order_usd"]
    trade_journal.append_fills([{
        "ts_sgt": dc.ts_sgt(from_micros(case.row["update_time"])), "session_date": prior,
        "approval_id": aid, "order_id": "3118000", "ticker": "GLD", "side": "BUY",
        "filled_qty": journal_filled, "ordered_qty": 6, "fill_price": 337.026, "test_fire": True}],
        case.logs)
    case.set_positions(filled)
    row = {**case.row, "order_id": "3118000", "status": 3, "cum_qty": str(filled),
           "avg_fill_price": "337.026",
           "text": completion.order_phase.remark({"session_date": prior, "run": "us_open"}, aid)}
    row.update(row_overrides)
    case.bundle["orders"]["data"]["orders"] = [row]
    case.save()
    return aid, row


def test_prior_working_order_matches_exact_remark_and_stays_pending(make_case):
    case = make_case(None)
    aid, _ = prior_working_order(case)
    before = snapshot(case.logs)
    plan = case.plan()
    assert plan["reports"][aid]["filled_qty"] == 3 and plan["fills"] == []
    assert [(p["approval_id"], p["status"]) for p in plan["pending"]] == [(aid, "FILLED_PART")]
    assert plan["ledger"]["pending_orders"][0]["filled_qty"] == 3
    assert case.complete()["status"] == "reconciled"
    assert snapshot(case.logs) == before
    assert read_json(case.record / "reconciliation.json")["pending"] == plan["pending"]


@pytest.mark.parametrize("field,value", [("symbol", "QQQ"), ("qty", "5"), ("side", 2),
                                        ("price", "337.7"), ("order_type", 3)])
def test_prior_working_order_must_match_its_saved_intent(make_case, field, value):
    case = make_case(None)
    prior_working_order(case, **{field: value})
    assert_refused(case, "prior working order")


def test_prior_working_order_journal_must_equal_the_folded_fill(make_case):
    case = make_case(None)
    prior_working_order(case, journal_filled=2)
    assert_refused(case, "historical fill")


@pytest.mark.parametrize("kind", ["missing", "ambiguous"])
def test_prior_working_order_must_appear_exactly_once(make_case, kind):
    case = make_case(None)
    aid, row = prior_working_order(case)
    case.bundle["orders"]["data"]["orders"] = [] if kind == "missing" else [row, {**row, "order_id": "3118001"}]
    case.save()
    assert_refused(case, "prior order")


def nest_pagination(case):
    case.bundle["orders"]["data"]["pagination"] = case.bundle["orders"].pop("pagination")


def test_nested_pagination_page_is_accepted(make_case):
    case = make_case()
    nest_pagination(case)
    case.save()
    assert case.plan()["reports"][case.aid]["order_id"] == "3118276"


@pytest.mark.parametrize("key,value", [("qty", "7"), ("side", 2), ("symbol", "US.AMD")])
def test_nested_pagination_does_not_loosen_row_checks(make_case, key, value):
    case = make_case()
    nest_pagination(case)
    case.bundle["orders"]["data"]["orders"][0][key] = value
    case.save()
    assert_refused(case)


def clamped_exit(case, *, claim_over=ABSENT, row_over=ABSENT, ledger_over=ABSENT):
    """The one accepted divergence: a SELL exit sent at 4 because the broker held 4 of 6."""
    case.row.update(qty="4", cum_qty="4", status=4, avg_fill_price="337.46")
    if row_over is not ABSENT:
        case.row.update(row_over)
    case.bundle["orders"]["data"]["orders"] = [case.row]
    case.set_positions(2)
    if ledger_over is not ABSENT:
        case.ledger["pending_orders"][0].update(ledger_over)
    case.save()
    claim = {"kind": "place", "approval_id": case.aid, "ticker": "GLD", "side": "SELL",
             "shares": 4, "clamped_from": 6, "limit_price": case.row["price"],
             "session_date": DAY.isoformat(), "run": case.identity["run"],
             "issued_at": case.now.isoformat(),
             "remark": order_phase.remark(case.identity, case.aid)}
    if claim_over is not ABSENT:
        for key, value in claim_over.items():
            if value is ABSENT:
                claim.pop(key, None)
            else:
                claim[key] = value
    order_phase.write_claim(order_phase.claim_path(case.state, case.identity, "place", case.aid),
                            claim)
    return case


def test_clamped_exit_fill_at_the_broker_holding_reconciles(make_case):
    case = clamped_exit(make_case("SELL"))
    planned = case.plan()
    assert planned["reports"][case.aid]["filled_qty"] == 4
    assert planned["submissions"][0]["shares"] == 4
    assert case.complete()["status"] == "reconciled"
    ledger = read_json(case.state / "ledger.json")
    assert [p["shares"] for p in ledger["positions"]] == [2]
    assert ledger["pending_orders"] == []
    assert [int(f["filled_qty"]) for f in trade_journal.read_fills(case.logs)] == [4]


@pytest.mark.parametrize("claim_over,row_over,ledger_over", [
    ({"shares": 3}, ABSENT, ABSENT),
    ({"clamped_from": 5}, ABSENT, ABSENT),
    ({"clamped_from": ABSENT}, ABSENT, ABSENT),
    ({"shares": 6}, ABSENT, ABSENT),
    ({"side": "BUY"}, ABSENT, ABSENT),
    (ABSENT, {"price": "300.0"}, ABSENT),
    (ABSENT, {"symbol": "US.AMD"}, ABSENT),
    (ABSENT, ABSENT, {"intent": "ENTER"}),
])
def test_any_other_qty_divergence_still_halts(make_case, claim_over, row_over, ledger_over):
    case = clamped_exit(make_case("SELL"), claim_over=claim_over, row_over=row_over,
                        ledger_over=ledger_over)
    assert_refused(case)


def test_refused_exit_stays_flagged_in_the_ledger(make_case):
    case = make_case()
    case.bundle["orders"]["data"]["orders"] = []
    case.set_positions(0)
    case.save()
    write_json(case.record / "order_phase.json",
               {**case.identity, "status": "confirmed",
                "refused": [{"approval_id": case.aid, "reason": "not held: broker shows no shares",
                             "ticker": "GLD", "side": "BUY", "shares": 6, "limit_price": 337.6,
                             "session_date": DAY.isoformat(), "run": case.identity["run"]}]})
    planned = case.plan()
    assert planned["reports"] == {} and planned["fills"] == []
    flag = planned["ledger"]["pending_orders"]
    assert len(flag) == 1 and flag[0]["approval_id"] == case.aid
    assert flag[0]["refused"] == "not held: broker shows no shares"
    assert case.complete()["status"] == "reconciled"
    assert read_json(case.state / "ledger.json")["pending_orders"] == flag


def test_prior_refused_order_is_dropped_only_after_a_clean_recheck(make_case):
    case = make_case()
    prior = {"approval_id": "20261119-us_open-GLD-dddddddddd", "ticker": "GLD", "side": "BUY",
             "intent": "ENTER", "shares": 2, "limit_price": 330.0, "session_date": DAY.isoformat(),
             "run": "us_open", "refused": "not held: broker shows no shares"}
    case.ledger["pending_orders"].append(prior)
    case.save()
    planned = case.plan()
    assert all(o["approval_id"] != prior["approval_id"]
               for o in planned["ledger"]["pending_orders"])
    ghost = copy.deepcopy(case.row)
    ghost.update(order_id="7777777", text=order_phase.remark(
        {"session_date": DAY.isoformat(), "run": "us_open"}, prior["approval_id"]))
    case.bundle["orders"]["data"]["orders"] = [case.row, ghost]
    case.save()
    assert_refused(case, match="refused order")


def test_paged_order_history_requires_an_exact_chain(make_case):
    case = make_case()
    first = {"ret_code": 0, "ret_msg": "success", "pagination": {"has_more": True, "next_key": "abc"},
             "data": {"orders": []}}
    case.bundle["order_pages"] = [first, case.bundle["orders"]]
    case.save()
    assert case.plan()["reports"][case.aid]["order_id"] == "3118276"


@pytest.mark.parametrize("kind", ["first-not-more", "last-has-more", "missing-pagination", "non-bool",
                                  "duplicate-row", "malformed-data"])
def test_incomplete_or_malformed_page_chain_is_unresolved(make_case, kind):
    case = make_case()
    first = {"ret_code": 0, "ret_msg": "success", "pagination": {"has_more": True, "next_key": "abc"},
             "data": {"orders": []}}
    last = copy.deepcopy(case.bundle["orders"])
    if kind == "first-not-more":
        first["pagination"]["has_more"] = False
    elif kind == "last-has-more":
        last["pagination"]["has_more"] = True
    elif kind == "missing-pagination":
        first.pop("pagination")
    elif kind == "non-bool":
        first["pagination"]["has_more"] = 1
    elif kind == "duplicate-row":
        first["data"]["orders"] = [copy.deepcopy(case.row)]
    else:
        first["data"] = {"orders": "nope"}
    case.bundle["order_pages"] = [first, last]
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("status", [ABSENT, None, True, False, 0, 8, -1, 4.0, "", "04", "8",
                                    "FILLED_ALL", "FILLED", "DELETED", {}, []])
def test_undocumented_or_malformed_status_never_uses_alias(make_case, status):
    case = make_case()
    put(case.row, "status", status)
    case.row["order_status"] = 4
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("filled", [ABSENT, None, True, False, -1, "", "missing", "NaN", "Infinity",
                                    "-Infinity", "-1", "0.5", [], {}])
def test_cum_qty_is_required_and_invalid_value_never_falls_back(make_case, filled):
    case = make_case()
    put(case.row, "cum_qty", filled)
    case.row.update(dealt_qty="6", filled_qty="6", filled_quantity="6")
    case.save()
    assert_refused(case)


def test_authoritative_status_and_cum_qty_ignore_conflicting_aliases(make_case):
    case = make_case()
    case.row.update(order_status="FILLED_PART", dealt_qty="0", filled_qty="0", dealt_avg_price="1")
    case.save()
    report = case.plan()["reports"][case.aid]
    assert report["raw_status"] == 4 and report["filled_qty"] == 6
    assert report["avg_fill_price"] == float(case.row["avg_fill_price"])


@pytest.mark.parametrize("status,qty,filled", [
    (4, "6", "0"), (4, "6", "3"), (4, "6", "7"), (4, "0", "0"),
    (5, "6", "1"), (6, "6", "1"), (7, "6", "0"), (7, "6", "6"), (7, "6", "7"),
    (4, None, "6"), (4, True, "1"), (4, "-6", "6"), (4, "6.5", "6"),
])
def test_contradictory_quantity_status_is_unresolved(make_case, status, qty, filled):
    case = make_case()
    case.row.update(status=status, qty=qty, cum_qty=filled)
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("price", [ABSENT, None, True, 0, "0", "-1", "NaN", "Infinity", "", {}])
def test_terminal_fill_requires_valid_average_fill_price(make_case, price):
    case = make_case()
    put(case.row, "avg_fill_price", price)
    case.row["dealt_avg_price"] = "337.026"
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("field,value", [
    ("account_id", ABSENT), ("account_id", None), ("account_id", "other-paper-account"),
    ("account_id", "9900002"), ("account_id", "9900003"), ("account_id", "9900004"),
    ("account_title", ABSENT), ("account_title", "Other Paper Account"),
    ("account_type", ABSENT), ("account_type", None), ("account_type", 1), ("account_type", "2"),
    ("market_id", ABSENT), ("market_id", 1), ("market_id", 14), ("market_id", 2),
])
def test_account_identity_must_match_exact_competition_paper_account(make_case, field, value):
    case = make_case(None)
    put(case.bundle["account"], field, value)
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("response", ["orders", "positions"])
@pytest.mark.parametrize("field", ["acc_id", "account_id"])
def test_conflicting_row_account_cannot_override_competition_identity(make_case, response, field):
    case = make_case()
    case.bundle[response]["data"][response][0][field] = "other-paper-account"
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("field,value", [
    ("account", ABSENT), ("account", None), ("acc_id", ABSENT), ("acc_id", "other"),
    ("market", ABSENT), ("market", 2), ("market", 1),
])
def test_bundle_account_binding_is_required(make_case, field, value):
    case = make_case(None)
    put(case.bundle, field, value)
    case.save()
    assert_refused(case)


def test_unconfirmed_account_refuses_even_in_no_order_completion(make_case):
    case = make_case(None)
    case.config = confirmed(case.config, "unconfirmed")
    case.save()
    assert_refused(case, "competition paper account")


@pytest.mark.parametrize("response", ["orders", "positions"])
@pytest.mark.parametrize("field,value", [("ret_code", ABSENT), ("ret_code", 1), ("ret_code", "0"),
                                       ("ret_code", False), ("error", "broker failed"), ("data", None)])
def test_broker_response_must_be_successful(make_case, response, field, value):
    case = make_case(None)
    put(case.bundle[response], field, value)
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("response", ["orders", "positions"])
@pytest.mark.parametrize("level", ["envelope", "data"])
@pytest.mark.parametrize("field", ["acc_id", "account_id"])
def test_conflicting_response_account_fails_closed(make_case, response, level, field):
    case = make_case(None)
    target = case.bundle[response] if level == "envelope" else case.bundle[response]["data"]
    target[field] = "other-account"
    case.save()
    assert_refused(case, "conflicting broker account")


@pytest.mark.parametrize("value", [ABSENT, None, {}, {"has_more": True}, {"has_more": 0},
                                  {"has_more": "false"}, {"next_key": "0"}])
def test_no_order_completion_requires_explicit_unpaginated_history(make_case, value):
    case = make_case(None)
    put(case.bundle["orders"], "pagination", value)
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("rows", [ABSENT, None, {}, "orders", [None], ["bad-row"], [{}]])
def test_malformed_order_history_cannot_be_treated_as_empty(make_case, rows):
    case = make_case(None)
    put(case.bundle["orders"]["data"], "orders", rows)
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("key,value", [("symbol", "US.GLD"), ("status", 4), ("start", "2026-11-19"),
                                     ("page", 2), ("next_key", "0"), ("market", 2), ("acc_id", "other")])
def test_history_query_must_be_exact_unfiltered_first_page(make_case, key, value):
    case = make_case(None)
    case.bundle["orders_query"][key] = value
    case.save()
    assert_refused(case, "unfiltered first-page")


@pytest.mark.parametrize("kind", ["stale", "future", "pre-execution", "naive", "absent", "invalid"])
def test_broker_observation_must_be_fresh_timezone_aware_and_after_execution(make_case, kind):
    case = make_case(None)
    if kind == "stale":
        case.now += timedelta(minutes=case.config.strategy["data"]["max_quote_age_min"], seconds=1)
    elif kind == "future":
        case.bundle["fetched_at"] = (case.now + timedelta(seconds=1)).isoformat()
    elif kind == "pre-execution":
        case.bundle["fetched_at"] = case.evidence["executed_at"]
    elif kind == "naive":
        case.bundle["fetched_at"] = case.now.replace(tzinfo=None).isoformat()
    else:
        put(case.bundle, "fetched_at", ABSENT if kind == "absent" else "not-a-time")
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("kind", ["created-before-execute", "updated-before-created", "updated-in-future",
                                 "created-in-future", "missing-create", "missing-update", "invalid-create"])
def test_new_broker_order_time_must_fall_within_execution_and_observation(make_case, kind):
    case = make_case()
    if kind == "created-before-execute":
        case.row["create_time"] = micros(datetime.fromisoformat(case.evidence["executed_at"]) - timedelta(seconds=1))
    elif kind == "updated-before-created":
        case.row["update_time"] = micros(from_micros(case.row["create_time"]) - timedelta(seconds=1))
    elif kind == "updated-in-future":
        case.row["update_time"] = micros(case.now + timedelta(seconds=1))
    elif kind == "created-in-future":
        case.row["create_time"] = case.row["update_time"] = micros(case.now + timedelta(seconds=1))
    elif kind == "missing-create":
        del case.row["create_time"]
    elif kind == "missing-update":
        del case.row["update_time"]
    else:
        case.row["create_time"] = "NaN"
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("text", [None, "", "prefix {text}", "{text} suffix", " {text}", "{text} ", "{aid}", "TEST_FIRE wrong"])
def test_approval_text_must_match_exactly_not_as_substring_or_alias(make_case, text):
    case = make_case()
    original = case.row["text"]
    case.row["text"] = text.format(text=original, aid=case.aid) if text is not None else None
    case.row["remark"] = original
    case.save()
    assert_refused(case, "missing or ambiguous broker order")


@pytest.mark.parametrize("duplicate_id", [False, True])
def test_duplicate_id_or_ambiguous_exact_text_is_unresolved(make_case, duplicate_id):
    case = make_case()
    second = copy.deepcopy(case.row)
    if not duplicate_id:
        second["order_id"] = "synthetic-other-id"
    case.bundle["orders"]["data"]["orders"].append(second)
    case.save()
    assert_refused(case, "duplicate|ambiguous")


@pytest.mark.parametrize("field,value", [
    ("symbol", "US.QQQ"), ("symbol", "HK.GLD"), ("symbol", ""), ("symbol", None),
    ("side", 2), ("side", 3), ("side", "1"), ("market", 100), ("market", 1),
    ("price", "338.60"), ("order_type", 3), ("order_trade_time_type", 2),
    ("order_id", None), ("order_id", 3118276.0),
])
def test_broker_order_must_match_symbol_side_limit_session_and_type(make_case, field, value):
    case = make_case()
    case.row[field] = value
    case.save()
    assert_refused(case)


def test_broker_quantity_must_match_intent_even_when_status_is_consistent(make_case):
    case = make_case()
    case.row.update(qty="7", cum_qty="7")
    case.set_positions(7)
    case.save()
    assert_refused(case, "differs from intent")


def test_us_prefixed_symbol_matches_the_same_ticker(make_case):
    case = make_case()
    case.row["symbol"] = "US." + case.row["symbol"]
    case.save()
    assert case.plan()["fills"][0]["ticker"] == case.order["ticker"]


@pytest.mark.parametrize("location", ["bundle", "evidence"])
@pytest.mark.parametrize("field,value", [("session_date", "2026-11-18"), ("run", "us_open"), ("mode", "dry")])
def test_evidence_must_be_bound_to_exact_run_identity(make_case, location, field, value):
    case = make_case()
    getattr(case, location)[field] = value
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("field,value", [("status", "failed"), ("exit_code", 1), ("output", None),
                                       ("finished_at", None), ("executed_at", "2026-11-18T22:50:00+08:00")])
def test_execution_snapshot_must_be_successful_and_complete(make_case, field, value):
    case = make_case()
    case.evidence[field] = value
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("drift", ["ledger-bytes", "ledger-data", "snapshot-identity", "saved-artifact", "hash", "output-actions"])
def test_ledger_and_artifact_drift_refuse_before_reconciliation(make_case, drift):
    case = make_case()
    if drift == "ledger-bytes":
        path = case.state / "ledger.json"
        path.write_bytes(path.read_bytes() + b" ")
    elif drift == "ledger-data":
        write_json(case.state / "ledger.json", {**case.ledger, "fees_paid": 123})
    else:
        evidence = read_json(case.record / "result.json")
        if drift == "snapshot-identity":
            evidence["order_artifact"]["run"] = "us_open"
        elif drift == "saved-artifact":
            evidence["order_artifact"]["tickets"][0]["shares"] = 7
        elif drift == "hash":
            evidence["ledger_sha256"] = "not-the-ledger-digest"
        else:
            evidence["output"]["tickets"] = []
        write_json(case.record / "result.json", evidence)
    assert_refused(case, "changed since execute|differ from saved intent|fresh order artifact")


def test_plan_uses_saved_run_intent_not_a_later_shared_dry_preview(make_case):
    case = make_case()
    expected = case.plan()
    write_json(case.state / "approved_orders.json", {"run": "us_close", "dry_run": True, "tickets": []})
    before = snapshot(case.runtime)
    assert case.plan() == expected
    assert snapshot(case.runtime) == before


@pytest.mark.parametrize("field", ["order_artifact", "ledger_sha256"])
def test_missing_execute_snapshot_is_not_reconstructed_at_finish(make_case, field):
    case = make_case()
    evidence = read_json(case.record / "result.json")
    del evidence[field]
    write_json(case.record / "result.json", evidence)
    assert_refused(case)


def test_artifact_must_explicitly_allow_orders(make_case):
    case = make_case(None)
    case.artifact["orders_allowed"] = False
    case.save()
    assert_refused(case, "not an order run")


@pytest.mark.parametrize("mismatch", ["missing", "extra", "duplicate", "different-approval", "ticket-duplicate", "ticket-state"])
def test_pending_set_must_match_ready_tickets_exactly(make_case, mismatch):
    case = make_case()
    pending = case.ledger["pending_orders"]
    if mismatch == "missing":
        pending.clear()
    elif mismatch == "extra":
        pending.append({**pending[0], "approval_id": "unexpected"})
    elif mismatch == "duplicate":
        pending.append(copy.deepcopy(pending[0]))
    elif mismatch == "different-approval":
        pending[0]["approval_id"] = "different"
    else:
        tickets = copy.deepcopy(case.artifact["tickets"])
        if mismatch == "ticket-duplicate":
            tickets.append(copy.deepcopy(tickets[0]))
        else:
            tickets[0]["status"] = "dry_run"
        case.set_actions(tickets=tickets)
    case.save()
    assert_refused(case, "pending orders differ|invalid live ticket")


@pytest.mark.parametrize("field,value", [("ticker", "QQQ"), ("side", "SELL"), ("shares", 7),
                                       ("limit_price", 338.60), ("run", "us_open"),
                                       ("session_date", "2026-11-18"), ("test_fire", False)])
def test_pending_order_identity_must_match_saved_ticket(make_case, field, value):
    case = make_case()
    case.ledger["pending_orders"][0][field] = value
    case.save()
    assert_refused(case, "ticket identity mismatch")


@pytest.mark.parametrize("field,value", [("acc_id", "other"), ("market", 2), ("symbol", "US.QQQ"),
                                       ("order_side", 2), ("qty", "7"), ("price", "338.60"),
                                       ("text", "substring-only")])
def test_ticket_args_must_match_pending_order(make_case, field, value):
    case = make_case()
    tickets = copy.deepcopy(case.artifact["tickets"])
    tickets[0]["ticket"]["args"][field] = value
    case.set_actions(tickets=tickets)
    case.save()
    assert_refused(case, "ticket identity mismatch")


def seed_known_history(case, paper_rows, *, flat=False):
    """Historical fills are journaled explicitly, never inferred from broker history."""
    rows = [copy.deepcopy(paper_rows["BUY"])]
    if flat:
        rows.append(copy.deepcopy(paper_rows["SELL"]))
    case.bundle["orders"]["data"]["orders"] = rows
    case.evidence["executed_at"] = dc.ts_sgt(from_micros(rows[-1]["update_time"]) + timedelta(seconds=1))
    case.evidence["finished_at"] = case.evidence["executed_at"]
    case.artifact["ts_sgt"] = case.evidence["executed_at"]
    case.now = datetime.fromisoformat(case.evidence["finished_at"]) + timedelta(seconds=1)
    case.bundle["fetched_at"] = case.now.isoformat()
    historical = [{"ts_sgt": from_micros(row["update_time"]).isoformat(), "session_date": DAY.isoformat(),
                   "approval_id": row["text"].removeprefix("TEST_FIRE "), "order_id": row["order_id"],
                   "ticker": row["symbol"], "side": "BUY" if row["side"] == 1 else "SELL",
                   "filled_qty": int(row["cum_qty"]), "ordered_qty": int(row["qty"]),
                   "fill_price": float(row["avg_fill_price"]), "test_fire": True} for row in rows]
    trade_journal.append_fills(historical, case.logs)
    if not flat:
        case.ledger["positions"] = [position(rows[0]["symbol"], shares=int(rows[0]["cum_qty"]),
                                             entry=float(rows[0]["avg_fill_price"]), test_fire=True)]
        case.set_positions(int(rows[0]["cum_qty"]))
    case.save()
    return historical


@pytest.mark.parametrize("flat", [False, True])
def test_no_order_accepts_known_historical_filled_journal_without_reappending(make_case, paper_rows, flat):
    case = make_case(None)
    seed_known_history(case, paper_rows, flat=flat)
    before = snapshot(case.logs)
    assert case.plan()["fills"] == []
    assert case.complete()["status"] == "reconciled"
    assert snapshot(case.logs) == before


@pytest.mark.parametrize("status,filled", [(1, "0"), (2, "0"), (3, "3"), (4, "6"), (7, "3")])
def test_no_order_does_not_ignore_unexpected_historical_pending_or_filled_orders(make_case, status, filled):
    case = make_case(None)
    row = {**case.row, "status": status, "cum_qty": filled}
    case.bundle["orders"]["data"]["orders"] = [row]
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("field,value", [("qty", "7"), ("avg_fill_price", "338.60"),
                                       ("symbol", "QQQ"), ("side", 2), ("order_id", "unknown")])
def test_known_historical_fill_must_still_match_journal(make_case, paper_rows, field, value):
    case = make_case(None)
    seed_known_history(case, paper_rows)
    row = case.bundle["orders"]["data"]["orders"][0]
    row[field] = value
    if field == "qty":
        row["cum_qty"] = value
    case.save()
    assert_refused(case, "historical fill")


def test_historical_fill_cannot_disappear_from_broker_cumulative_quantity(make_case, paper_rows):
    case = make_case(None)
    seed_known_history(case, paper_rows)
    case.bundle["orders"]["data"]["orders"][0].update(status=5, cum_qty="0", avg_fill_price="0")
    case.save()
    assert_refused(case, "historical fill")


def test_duplicate_historical_journal_rows_are_ambiguous(make_case, paper_rows):
    case = make_case(None)
    historical = seed_known_history(case, paper_rows)
    trade_journal.append_fills(historical, case.logs)
    assert_refused(case, "historical fill")


def test_current_fill_already_in_journal_is_not_applied_twice(make_case):
    case = make_case()
    fills = [{**row, "ts_sgt": case.now.isoformat()} for row in case.plan()["fills"]]
    trade_journal.append_fills(fills, case.logs)
    assert_refused(case, "already appears in journal")


@pytest.mark.parametrize("side", [None, "BUY", "SELL"])
def test_position_mismatch_refuses_without_applying_fills(make_case, side):
    case = make_case(side)
    case.set_positions(1)
    case.save()
    assert_refused(case, "positions do not match")


@pytest.mark.parametrize("rows", [ABSENT, None, {}, [None], [{"symbol": "GLD", "qty": "6", "market": 2}],
                                  [{"symbol": "GLD", "qty": "-1", "market": 100}]])
def test_position_response_must_be_well_formed_us_quantities(make_case, rows):
    case = make_case()
    put(case.bundle["positions"]["data"], "positions", rows)
    case.save()
    assert_refused(case)


def test_duplicate_position_symbol_is_unresolved(make_case):
    case = make_case()
    rows = case.bundle["positions"]["data"]["positions"]
    rows.append(copy.deepcopy(rows[0]))
    case.save()
    assert_refused(case, "invalid broker position")


def test_zero_quantity_broker_positions_do_not_invent_holdings(make_case):
    case = make_case(None)
    case.bundle["positions"]["data"]["positions"] = [{"symbol": "GLD", "market": 100, "qty": "0"}]
    case.save()
    assert case.plan()["ledger"]["positions"] == []


@pytest.mark.parametrize("kind", ["missing", "duplicate", "too-small"])
def test_sell_fill_must_have_one_sufficient_known_position(make_case, kind):
    case = make_case("SELL")
    positions = case.ledger["positions"]
    if kind == "missing":
        positions.clear()
    elif kind == "duplicate":
        positions.append(copy.deepcopy(positions[0]))
    else:
        positions[0]["shares"] = 1
    case.save()
    assert_refused(case, "sell fill exceeds")


def test_combined_confirmed_sells_cannot_exceed_one_position(make_case):
    case = make_case("SELL")
    ticket = copy.deepcopy(case.artifact["tickets"][0])
    ticket["approval_id"] += "-second"
    ticket["ticket"]["args"]["text"] = "TEST_FIRE " + ticket["approval_id"]
    case.set_actions(tickets=[case.artifact["tickets"][0], ticket])
    case.ledger["pending_orders"].append({**case.ledger["pending_orders"][0], "approval_id": ticket["approval_id"]})
    case.bundle["orders"]["data"]["orders"].append({**case.row, "order_id": "synthetic-second-sell",
                                                    "text": ticket["ticket"]["args"]["text"]})
    case.save()
    assert_refused(case, "sell fill exceeds")


@pytest.mark.parametrize("status", [5, 6])
def test_cancel_target_is_verified_terminal_in_complete_history(make_case, status):
    case = make_case(None)
    case.bundle["orders"]["data"]["orders"] = [{**case.row, "status": status, "cum_qty": "0", "avg_fill_price": "0"}]
    case.set_actions(cancels=[executor.cancel_ticket(case.row["order_id"], case.config)])
    case.save()
    result = case.complete()
    assert result["status"] == "reconciled" and result["cancels"] == []
    assert trade_journal.read_fills(case.logs) == []


@pytest.mark.parametrize("kind", ["missing", "account", "market", "nonterminal", "unknown-filled"])
def test_cancel_target_must_be_present_correct_account_and_reconciled_terminal(make_case, kind):
    case = make_case(None)
    row = {**case.row, "status": 5, "cum_qty": "0", "avg_fill_price": "0"}
    case.bundle["orders"]["data"]["orders"] = [] if kind == "missing" else [row]
    cancel = executor.cancel_ticket(row["order_id"], case.config)
    if kind == "account":
        cancel["args"]["acc_id"] = "other"
    elif kind == "market":
        cancel["args"]["market"] = 1
    elif kind == "nonterminal":
        row["status"] = 2
    elif kind == "unknown-filled":
        row.update(status=4, cum_qty="6", avg_fill_price="337.026")
    case.set_actions(cancels=[cancel])
    case.save()
    assert_refused(case)


@pytest.mark.parametrize("side", [None, "BUY", "SELL"])
@pytest.mark.parametrize("fail", [False, True])
def test_double_completion_is_byte_and_mtime_noop_for_all_state_and_journals(make_case, monkeypatch, side, fail):
    case = make_case(side)
    if fail:
        case.bundle["orders"]["pagination"]["has_more"] = True
        case.save()
    first = case.complete()
    assert first["status"] == ("UNRESOLVED" if fail else "reconciled")
    before = snapshot(case.runtime)
    blocked = Mock(side_effect=AssertionError("second completion must not plan or write"))
    for name in ("plan", "atomic_json", "append_fills", "append_decisions", "unresolved"):
        monkeypatch.setattr(completion, name, blocked)
    again = case.complete()
    assert again["status"] == "UNRESOLVED" and "no replay" in again["reason"]
    assert again["tickets"] == again["cancels"] == []
    assert snapshot(case.runtime) == before
    blocked.assert_not_called()


@pytest.mark.parametrize("contents", ["", "{", "{}", '{"status":"UNRESOLVED"}'])
def test_even_partial_completion_claim_blocks_replay_without_repair(make_case, monkeypatch, contents):
    case = make_case()
    (case.record / "completion_started.json").write_text(contents, encoding="utf-8")
    before = snapshot(case.runtime)
    plan = Mock(side_effect=AssertionError("claimed run must never plan again"))
    monkeypatch.setattr(completion, "plan", plan)
    assert case.complete()["status"] == "UNRESOLVED"
    assert snapshot(case.runtime) == before
    plan.assert_not_called()


def test_exclusive_claim_allows_only_one_concurrent_completion(make_case, monkeypatch):
    case = make_case()
    barrier = Barrier(2)
    real_plan = completion.plan
    plan = Mock(wraps=real_plan)
    monkeypatch.setattr(completion, "plan", plan)

    def attempt():
        barrier.wait(timeout=10)
        return case.complete()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(result["status"] for result in results) == ["UNRESOLVED", "reconciled"]
    plan.assert_called_once()
    assert len(trade_journal.read_fills(case.logs)) == 1
    assert len(trade_journal.read_decisions(case.logs)) == 1


@pytest.mark.parametrize("name", ["result.json", "broker_evidence.json"])
@pytest.mark.parametrize("contents", [None, "{", "[]", "null"])
def test_missing_or_malformed_completion_inputs_halt_without_changing_ledger(make_case, name, contents):
    case = make_case()
    path = case.record / name
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents, encoding="utf-8")
    assert_refused(case)


@pytest.mark.parametrize("control", ["HALT", "FROZEN"])
def test_unresolved_completion_never_relaxes_existing_control(make_case, control):
    case = make_case(None)
    path = case.state / "CONTROL.md"
    path.write_text(control + "\n", encoding="utf-8")
    case.bundle["orders"]["pagination"]["has_more"] = True
    case.save()
    before = snapshot(case.state)["CONTROL.md"]
    assert case.complete()["status"] == "UNRESOLVED"
    assert snapshot(case.state)["CONTROL.md"] == before


def test_journal_failure_after_ledger_write_is_not_replayed(make_case, monkeypatch):
    case = make_case()
    expected = case.plan()["ledger"]
    failed = Mock(side_effect=OSError("synthetic decision journal write failure"))
    monkeypatch.setattr(completion, "append_decisions", failed)
    assert case.complete()["status"] == "UNRESOLVED"
    assert read_json(case.state / "ledger.json") == expected
    assert len(trade_journal.read_fills(case.logs)) == 1
    assert trade_journal.read_decisions(case.logs) == []
    assert not (case.record / "completed.json").exists()
    before = snapshot(case.runtime)
    failed.reset_mock()
    assert case.complete()["status"] == "UNRESOLVED"
    assert snapshot(case.runtime) == before
    failed.assert_not_called()


@pytest.fixture
def live_cli(monkeypatch, capsys, offline):
    def configure(case, *, validation=True):
        paths = {"ROOT": case.root, "RUNTIME_ROOT": case.runtime, "STATE_DIR": case.state,
                 "LOGS_DIR": case.logs, "DATA_DIR": case.runtime / "data",
                 "DASHBOARD_DIR": case.runtime / "dashboard"}
        for name, value in paths.items():
            monkeypatch.setattr(dc, name, value)
            if hasattr(local_ops, name):
                monkeypatch.setattr(local_ops, name, value)
        monkeypatch.setattr(dc, "VALIDATION", NAMESPACE if validation else "")
        monkeypatch.setattr(dc, "utc_now", lambda: case.now)
        monkeypatch.setattr(local_ops, "STARTS_DIR", case.logs / "run_starts")
        monkeypatch.setattr(local_ops, "RUNS_DIR", case.logs / "runs")
        schedule = copy.deepcopy(local_ops.load_schedule())
        for run in automation.ORDER_RUNS:
            schedule["runs"][run]["mode"] = "live"  # In-memory only; never write production config.
        monkeypatch.setattr(local_ops, "load_schedule", lambda: schedule)
        monkeypatch.setattr(load_config, "load_config", lambda: case.config)
        missed = Mock(return_value=[])
        monkeypatch.setattr(run_lifecycle, "missed", missed)

        def invoke(action="finish"):
            code = automation.main([action, "--run", case.identity["run"], "--mode", "live",
                                    "--session-date", DAY.isoformat()])
            return code, json.loads(capsys.readouterr().out)

        return SimpleNamespace(invoke=invoke, missed=missed, **vars(offline))

    return configure


def assert_finish_noop(case, cli, monkeypatch, *, completed):
    before = snapshot(case.runtime)
    blocked = Mock(side_effect=AssertionError("finish replay must not reconcile, write, finalize, or commit"))
    for name in ("plan", "atomic_json", "append_fills", "append_decisions", "unresolved"):
        monkeypatch.setattr(completion, name, blocked)
    monkeypatch.setattr(run_lifecycle, "complete", blocked)
    monkeypatch.setattr(automation, "atomic_json", blocked)
    cli.process.reset_mock()
    cli.process.side_effect = AssertionError("second finish must not spawn any subprocess or git")
    cli.missed.reset_mock()
    cli.slack.reset_mock()
    code, result = cli.invoke()
    assert code == (0 if completed else 1)
    assert result["status"] == ("completed" if completed else "UNRESOLVED")
    assert result["tickets"] == result["cancels"] == []
    assert snapshot(case.runtime) == before
    blocked.assert_not_called()
    cli.process.assert_not_called()
    cli.slack.assert_not_called()
    cli.missed.assert_not_called()


@pytest.mark.parametrize("run", automation.ORDER_RUNS)
@pytest.mark.parametrize("side", [None, "BUY", "SELL"])
def test_main_live_finish_validation_records_reconciliation_then_lifecycle_once(make_case, live_cli, monkeypatch, run, side):
    case = make_case(side, run)
    cli = live_cli(case)
    expected = case.plan()
    evidence_before = snapshot(case.record)["result.json"]
    real_complete = run_lifecycle.complete

    def finish_lifecycle(*args, **kwargs):
        assert read_json(case.record / "reconciliation.json")["status"] == "reconciled"
        assert read_json(case.state / "ledger.json") == expected["ledger"]
        assert len(trade_journal.read_fills(case.logs)) == len(expected["fills"])
        return real_complete(*args, **kwargs)

    lifecycle = Mock(side_effect=finish_lifecycle)
    monkeypatch.setattr(run_lifecycle, "complete", lifecycle)
    code, result = cli.invoke()
    assert code == 0 and result["status"] == "completed"
    saved = read_json(case.record / "completed.json")
    assert saved["evidence"]["reconciliation"]["status"] == "reconciled"
    assert saved["evidence"]["order_artifact"] == case.artifact
    assert saved["evidence"]["ledger_sha256"] == case.evidence["ledger_sha256"]
    assert snapshot(case.record)["result.json"] == evidence_before
    lifecycle.assert_called_once()
    cli.process.assert_not_called()  # VALIDATION never launches finalization.
    assert completion.unfinished(case.state) == []
    assert_finish_noop(case, cli, monkeypatch, completed=True)


def mock_finalizer(case, cli, monkeypatch, *, returncode=0, raises=None):
    """Only this exact finalizer boundary may replace the subprocess blocker."""
    real_complete = run_lifecycle.complete
    events = []

    def finalizer(command, **kwargs):
        assert command == [sys.executable, str(case.root / "scripts" / "finalize_run.py"),
                           "--run", case.identity["run"]]
        assert kwargs["cwd"] == case.root
        assert case.runtime.is_relative_to(case.root)
        assert case.root.resolve() != Path(__file__).resolve().parents[1]
        assert os.environ["FTSD_VALIDATION"] == NAMESPACE
        assert read_json(case.record / "reconciliation.json")["status"] == "reconciled"
        assert (case.record / "completion_started.json").exists()
        assert not (case.record / "completed.json").exists()
        assert len(trade_journal.read_fills(case.logs)) == 1
        events.append("finalizer")
        if raises:
            raise raises
        return subprocess.CompletedProcess(command, returncode, "synthetic finalizer\n", "")

    def lifecycle(*args, **kwargs):
        events.append("lifecycle")
        assert events == ["finalizer", "lifecycle"]
        return real_complete(*args, **kwargs)

    cli.process.side_effect = finalizer
    guard = Mock(side_effect=lifecycle)
    monkeypatch.setattr(run_lifecycle, "complete", guard)
    return events, guard


def test_main_live_finish_finalizer_precedes_lifecycle_and_is_never_repeated(make_case, live_cli, monkeypatch):
    case = make_case()
    cli = live_cli(case, validation=False)  # Production branch, but all paths remain under tmp_path.
    events, lifecycle = mock_finalizer(case, cli, monkeypatch)
    code, result = cli.invoke()
    assert code == 0 and result["status"] == "completed"
    assert events == ["finalizer", "lifecycle"]
    cli.process.assert_called_once()
    lifecycle.assert_called_once()
    assert_finish_noop(case, cli, monkeypatch, completed=True)


@pytest.mark.parametrize("failure", ["exit", "spawn-error"])
def test_finalizer_failure_halts_and_second_finish_cannot_rewrite_or_repeat(make_case, live_cli, monkeypatch, failure):
    case = make_case()
    cli = live_cli(case, validation=False)
    events, lifecycle = mock_finalizer(case, cli, monkeypatch, returncode=7,
                                      raises=OSError("synthetic finalizer failure") if failure == "spawn-error" else None)
    code, result = cli.invoke()
    assert code != 0 and result["status"] == "UNRESOLVED"
    assert events == ["finalizer"]
    lifecycle.assert_not_called()
    cli.process.assert_called_once()
    assert len(trade_journal.read_fills(case.logs)) == 1
    assert (case.state / "CONTROL.md").read_text(encoding="utf-8").strip() == "HALT"
    assert not (case.record / "completed.json").exists()
    assert completion.unfinished(case.state)
    assert_finish_noop(case, cli, monkeypatch, completed=False)


def test_crash_after_exclusive_claim_leaves_guard_and_second_finish_is_no_write(make_case, live_cli, monkeypatch):
    case = make_case()
    cli = live_cli(case)
    ledger_before, logs_before = snapshot(case.state)["ledger.json"], snapshot(case.logs)

    def crash(*args, **kwargs):
        assert (case.record / "completion_started.json").exists()
        raise RuntimeError("synthetic crash after exclusive claim")

    monkeypatch.setattr(completion, "plan", crash)
    with pytest.raises(RuntimeError, match="crash after exclusive claim"):
        cli.invoke()
    assert snapshot(case.state)["ledger.json"] == ledger_before
    assert snapshot(case.logs) == logs_before
    assert completion.unfinished(case.state)
    assert not (case.record / "completed.json").exists()
    assert_finish_noop(case, cli, monkeypatch, completed=False)


def test_lifecycle_write_failure_keeps_completion_guard_and_never_reapplies_fill(make_case, live_cli, monkeypatch):
    case = make_case()
    cli = live_cli(case)
    monkeypatch.setattr(run_lifecycle, "complete", Mock(side_effect=OSError("synthetic lifecycle write failure")))
    code, result = cli.invoke()
    assert code == 1 and result["status"] == "UNRESOLVED"
    assert len(trade_journal.read_fills(case.logs)) == 1
    assert not (case.record / "completed.json").exists()
    assert (case.state / "CONTROL.md").read_text(encoding="utf-8").strip() == "HALT"
    assert_finish_noop(case, cli, monkeypatch, completed=False)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("run", run_cycle.RUNS)
def test_actual_cycle_gate_stops_unfinished_completion_before_ingest_or_reconcile(make_case, monkeypatch, dry_run, run):
    case = make_case()
    (case.record / "completion_started.json").write_text("{", encoding="utf-8")
    blocked = Mock(side_effect=AssertionError("unfinished completion must stop before ingestion/reconciliation"))
    monkeypatch.setattr(run_cycle, "ingest", blocked)
    monkeypatch.setattr(run_cycle, "reconcile", blocked)
    monkeypatch.setattr(run_cycle, "_commit_live", blocked)
    paths = run_cycle.Paths(state=case.state, logs=case.logs, raw=case.runtime / "raw",
                            dashboard=case.runtime / "dashboard", sync=False)
    before = snapshot(case.runtime)
    messages = []
    code = run_cycle.cycle(run, dry_run=dry_run, config=case.config, now=case.now,
                           tickers=list(case.config.strategy["universe"]), paths=paths, log=messages.append)
    assert code == 1
    assert any("UNRESOLVED: unfinished broker completion" in line for line in messages)
    assert snapshot(case.runtime) == before
    blocked.assert_not_called()


@pytest.mark.parametrize("marker", ["started.json", "work_started.json", "result.json", "completion_started.json"])
def test_unfinished_live_execution_blocks_even_before_completion_attempt(make_case, marker):
    case = make_case(None)
    for path in case.record.iterdir():
        path.unlink()
    write_json(case.record / marker, {})
    before = snapshot(case.runtime)
    assert completion.unfinished(case.state) == [str(case.record.relative_to(case.state))]
    assert snapshot(case.runtime) == before


@pytest.mark.parametrize("mismatch", [None, "date", "run", "timestamp", "result", "claim", "corrupt-work"])
def test_only_current_admitted_child_may_cross_unfinished_gate(make_case, mismatch):
    case = make_case(None)
    (case.record / "result.json").unlink()
    stamp = case.evidence["executed_at"]
    write_json(case.record / "work_started.json", {**case.identity, "actual_sgt": stamp})
    current = (DAY.isoformat(), case.identity["run"], stamp)
    if mismatch == "date":
        current = ("2026-11-18", current[1], stamp)
    elif mismatch == "run":
        current = (current[0], "us_open", stamp)
    elif mismatch == "timestamp":
        current = (current[0], current[1], case.now.isoformat())
    elif mismatch in ("result", "claim"):
        write_json(case.record / ("result.json" if mismatch == "result" else "completion_started.json"), {})
    elif mismatch == "corrupt-work":
        (case.record / "work_started.json").write_text("{", encoding="utf-8")
    before = snapshot(case.runtime)
    assert completion.unfinished(case.state, current) == (
        [] if mismatch is None else [str(case.record.relative_to(case.state))])
    assert snapshot(case.runtime) == before


@pytest.mark.parametrize("invalid", ["corrupt", "identity", "reconciliation", "timestamp"])
@pytest.mark.parametrize("action", ["begin", "execute", "finish"])
def test_invalid_completed_record_never_releases_gate_or_permits_work(make_case, live_cli, invalid, action):
    case = make_case(None)
    cli = live_cli(case)
    evidence = {**case.evidence, "reconciliation": {**case.identity, "status": "reconciled",
                                                   "reports": {}, "broker_statuses": {}}}
    record = run_lifecycle.complete(case.state / "run_records", case.identity["run"], DAY, "live", case.now, evidence)
    path = case.record / "completed.json"
    if invalid == "corrupt":
        path.write_text("{", encoding="utf-8")
    else:
        if invalid == "identity":
            record["session_date"] = "2026-11-18"
        elif invalid == "reconciliation":
            record["evidence"]["reconciliation"]["status"] = "UNRESOLVED"
        else:
            record["completed_at"] = "missing"
        write_json(path, record)
    before = snapshot(case.runtime)
    assert not completion.confirmed_completion(case.record)
    assert completion.unfinished(case.state) == [str(case.record.relative_to(case.state))]
    code, result = cli.invoke(action)
    assert code == 1 and result["status"] == "UNRESOLVED"
    assert result["tickets"] == result["cancels"] == []
    assert snapshot(case.runtime) == before
    cli.process.assert_not_called()


def test_unfinished_scans_all_live_occurrences_but_not_dry_or_completed(make_case):
    case = make_case(None)
    records = case.state / "run_records"
    for day, run, mode, completed in [("2026-11-18", "us_open", "live", False),
                                      ("2026-11-19", "us_close", "live", False),
                                      ("2026-11-19", "us_open", "dry", False),
                                      ("2026-11-19", "us_mid", "live", True)]:
        folder = records / day / run / mode
        write_json(folder / "completion_started.json", {})
        if completed:
            evidence = {**case.evidence, "reconciliation": {**case.identity, "status": "reconciled",
                                                          "reports": {}, "broker_statuses": {}}}
            run_lifecycle.complete(records, run, DAY, mode, case.now, evidence)
    before = snapshot(case.runtime)
    expected = sorted(str(Path("run_records") / day / run / "live")
                      for day, run in [("2026-11-18", "us_open"), ("2026-11-19", "us_close")])
    assert completion.unfinished(case.state) == expected
    assert snapshot(case.runtime) == before


def test_completion_posts_one_line_per_order_and_per_fill(make_case, offline):
    case = make_case("BUY")
    result = case.complete()
    assert result["status"] == "reconciled"
    texts = [call.args[0] for call in offline.slack.call_args_list]
    assert texts == [
        "US Trend Desk ORDER GLD BUY 6 limit @ 337.60 id 3118276 status FILLED_ALL",
        "US Trend Desk FILL GLD BUY 6 @ 337.026 id 3118276 status FILLED_ALL",
    ]
    assert [row["posted"] for row in result["slack"]] == [True, True]


def test_completion_without_execution_posts_nothing(make_case, offline):
    case = make_case(None)
    assert case.complete()["status"] == "reconciled"
    offline.slack.assert_not_called()


def test_second_completion_attempt_posts_nothing(make_case, offline):
    case = make_case("BUY")
    assert case.complete()["status"] == "reconciled"
    calls = offline.slack.call_count
    assert calls == 2
    assert case.complete()["status"] == "UNRESOLVED"
    assert offline.slack.call_count == calls


def test_slack_failure_never_blocks_or_retries_an_order(make_case, offline, monkeypatch):
    case = make_case("BUY")
    boom = Mock(side_effect=RuntimeError("webhook down"))
    monkeypatch.setattr(local_ops, "slack", boom)
    result = case.complete()
    assert result["status"] == "reconciled"
    assert boom.call_count == 2
    assert [row["posted"] for row in result["slack"]] == [False, False]
    assert (case.state / "CONTROL.md").read_text(encoding="utf-8").strip() == "RUN"
    assert len(trade_journal.read_fills(case.logs)) == 1


def test_order_lines_never_describe_dry_tickets():
    dry = {"submissions": [], "fills": [], "reports": {}}
    assert completion.order_lines(dry) == []
