"""Isolated supervised exception contracts; synthetic observations, never broker calls."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from conftest import write_raw, write_skeptic, write_state
import desk_common as dc
import market_data as md
import order_executor as oe
import risk_guard as rg
import run_cycle as rc
import signal_engine as se
import supervised_test_fire as stf
from test_run_cycle import setup as cycle_setup

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime.fromisoformat("2026-11-20T00:30:00+08:00")
DEADLINE = datetime.fromisoformat("2026-11-20T01:30:00+08:00")
EXPIRY = datetime.fromisoformat("2026-11-20T03:00:00+08:00")
AUTH_NAME = "test_fire_auth.json"
# Synthetic approval text tests lossless storage, not an actual owner authorization.
APPROVAL = 'Synthetic test approval only: "one supervised round trip".\nNo automation permission.'
REASON = "Synthetic integration test: exercise the isolated entry-signal exception."
WAIVED = ["entry.min_technical_score", "entry.min_catalyst_score", "skeptic.vote"]
REAL_SUBPROCESS_RUN = subprocess.run


def dump(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    blocked = Mock(side_effect=AssertionError("external calls forbidden in TEST_FIRE tests"))
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(urllib.request, "urlopen", blocked)
    monkeypatch.setattr(subprocess, "run", blocked)
    for name in ("FTSD_VALIDATION", "FTSD_SESSION_DATE", "SLACK_WEBHOOK_URL"):
        monkeypatch.delenv(name, raising=False)
    yield
    blocked.assert_not_called()


def synthetic_bars(fx, *, tickers=None, rising=False, spread=None):
    """Generate completed, aligned OHLC bars with ATR derived from configured risk."""
    params = se.parse_params(fx.config.strategy, fx.config.risk)
    days = []
    day = fx.day - timedelta(days=1)
    while len(days) < params.min_bars + params.ma_slow:
        if dc.is_trading_day(day, fx.config.strategy):
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()
    width = fx.spread if spread is None else spread
    for ticker in tickers or fx.config.strategy["universe"]:
        rows = []
        for i, day in enumerate(days):
            offset = (len(days) - i - 1) * fx.spread / len(days)
            close = fx.price - offset if rising else fx.price + offset
            rows.append({"name": f"{ticker} Name", "date": int(day.strftime("%Y%m%d")),
                         "time_key": f"{day.isoformat()} 00:00:00",
                         "open_price": close, "close_price": close, "high_price": close + width / 2,
                         "low_price": close - width / 2, "volume": 1e6})
        dump(fx.bars_dir / f"{ticker}.json", {"ret_code": 0, "data": {"kline_list": rows}})


@pytest.fixture
def desk(tmp_path, config):
    assert config.account_confirmed, "This contract must use the configured competition identity"
    assert config.account_id == config.strategy["accounts"]["competition_account_id"]
    day = dc.session_date(NOW, config.strategy)
    cluster, half = se.below_both_rule(config.strategy)
    defensive = list(config.strategy["clusters"][cluster])
    assert "GLD" in defensive
    priority = ["GLD", *(ticker for ticker in defensive if ticker != "GLD")]
    equity = config.strategy["accounts"]["starting_equity_usd"]
    price = config.risk["limits"]["min_order_notional_usd"] / 20
    required = rg.minimum_order_shares(price, config, remaining_multiplier=half)
    probation = rc.calendar_today(config.strategy, day)["probation"] or 1.0
    risk_usd = equity * config.risk["per_trade"]["risk_pct"] / 100 * probation
    spread = risk_usd / (config.strategy["exit"]["stop_atr_multiple"] * required * 4)
    raw = tmp_path / "raw"
    write_raw(raw, config, NOW, day, overrides={t: {"trust_valid": True, "last_price": price,
              "open_price": price, "prev_close_price": price} for t in config.strategy["universe"]})
    write_state(tmp_path / "state", ledger={"positions": [], "peak_equity": equity,
                "risk_multiplier": 1.0}, catalysts_date=day.isoformat(), config=config)
    (tmp_path / "logs").mkdir()
    (tmp_path / "memory").mkdir()
    catalysts = load(tmp_path / "state" / "catalysts.json")
    for cat in catalysts["scores"].values():
        cat.update(score=config.strategy["entry"]["min_catalyst_score"] - 1,
                   label="HARD", sources=["synthetic fixture"], as_of=NOW.isoformat())
    dump(tmp_path / "state" / "catalysts.json", catalysts)
    write_skeptic(tmp_path / "state", day.isoformat(),
                  {t: {"vote": "WAIT", "reason": "synthetic veto"} for t in priority})
    snapshot_path = md.latest_snapshot(raw)
    broker = {"fetched_at": NOW.isoformat(), "mcp_errors": 0,
              "accounts": {"request": {}, "response": {"ret_code": 0, "data": {"accounts": [
                  {"account_id": config.account_id, "account_title": stf.ACCOUNT_TITLE,
                   "market_id": oe.US_ACCOUNT_MARKET}]}}},
              "cash": {"request": {"acc_id": config.account_id},
                       "response": {"ret_code": 0, "data": {"balance": equity, "total_asset": equity}}},
              "positions": {"request": {"acc_id": config.account_id, "market": oe.US_ACCOUNT_MARKET},
                            "response": {"ret_code": 0, "data": {"positions": []}}},
              "orders": {"request": {"acc_id": config.account_id, "market": oe.US_ACCOUNT_MARKET},
                         "response": {"ret_code": 0, "data": {"orders": []},
                                      "pagination": {"has_more": False}}}}
    fx = SimpleNamespace(root=tmp_path, config=config, now=NOW, day=day, priority=priority,
                         equity=equity, price=price, spread=spread, half=half, broker=broker,
                         raw=raw, bars_dir=raw / "klines", snapshot_path=snapshot_path,
                         snapshot=load(snapshot_path), auth_path=tmp_path / "state" / AUTH_NAME)
    synthetic_bars(fx)
    return fx


def authorize(fx, now=None):
    return stf.create_authorization(fx.root, fx.config, APPROVAL, REASON, fx.priority, now or fx.now,
                                    expires_at=EXPIRY)


@pytest.fixture
def authorized(desk):
    desk.auth = authorize(desk)
    return desk


def prepare(fx, now=None):
    return stf.prepare_buy(fx.root, fx.config, fx.broker, fx.snapshot, fx.bars_dir, now or fx.now)


def propose(fx):
    return stf.propose_buy(fx.root, fx.config, fx.auth, fx.broker, fx.snapshot, fx.bars_dir, fx.now)


def quote_rows(fx, tickers=None):
    tickers = fx.priority if tickers is None else tickers
    return [row for row in fx.snapshot["data"]["snapshot_list"] if row["code"].split(".")[-1] in tickers]


def assert_blocked(fx, reason):
    before = fx.auth_path.read_bytes()
    with pytest.raises(ValueError, match=reason):
        prepare(fx)
    assert fx.auth_path.read_bytes() == before
    assert not fx.auth_path.with_suffix(".claim").exists()


def test_create_preserves_exact_approval_reason_scope_deadlines_and_random_nonce(desk):
    auth = authorize(desk)
    assert load(desk.auth_path) == auth
    assert auth["approval_text"] == APPROVAL and auth["reason"] == REASON
    assert auth["acc_id"] == desk.config.account_id and auth["account_title"] == stf.ACCOUNT_TITLE
    assert auth["status"] == "unused" and auth["scope"] == "supervised_test_fire_round_trip"
    assert auth["waived_gates"] == WAIVED
    assert auth["session_date"] == desk.day.isoformat()
    assert datetime.fromisoformat(auth["prepare_before"]) == DEADLINE
    assert datetime.fromisoformat(auth["expires_at"]) == EXPIRY
    assert len(bytes.fromhex(auth["nonce"])) == 32
    assert auth["round_trip_id"] == "TEST_FIRE-" + hashlib.sha256(auth["nonce"].encode()).hexdigest()[:16]
    other = desk.root / "independent"
    for name in ("state", "logs", "memory"):
        (other / name).mkdir(parents=True)
    second = stf.create_authorization(other, desk.config, APPROVAL, REASON, desk.priority, desk.now, expires_at=EXPIRY)
    assert second["nonce"] != auth["nonce"] and second["round_trip_id"] != auth["round_trip_id"]
    audit = [json.loads(line) for line in (desk.root / "logs" / "decisions.jsonl").read_text().splitlines()]
    assert audit[0]["event"] == "TEST_FIRE_EXCEPTION_AUTHORIZED"
    assert audit[0]["approval_text"] == APPROVAL and audit[0]["reason"] == REASON


def test_create_never_overwrites_an_existing_authorization(authorized):
    before = authorized.auth_path.read_bytes()
    with pytest.raises(FileExistsError):
        authorize(authorized)
    assert authorized.auth_path.read_bytes() == before


@pytest.mark.parametrize("approval,reason", [("", REASON), (" \n", REASON), (APPROVAL, ""), (APPROVAL, " \t")])
def test_create_requires_nonempty_explicit_approval_and_reason(desk, approval, reason):
    with pytest.raises(ValueError, match="approval"):
        stf.create_authorization(desk.root, desk.config, approval, reason, desk.priority, desk.now, expires_at=EXPIRY)
    assert not desk.auth_path.exists()


def test_unconfirmed_account_cannot_authorize(desk):
    config = copy.deepcopy(desk.config)
    # A synthetic rejected identity only; no broker selection or configuration file edits.
    config = type(config)(strategy=config.strategy, risk=config.risk, account_id="unconfirmed")
    with pytest.raises(ValueError, match="confirmed account"):
        stf.create_authorization(desk.root, config, APPROVAL, REASON, desk.priority, desk.now, expires_at=EXPIRY)
    assert not desk.auth_path.exists()


@pytest.mark.parametrize("kind", ["duplicate", "missing", "nondefensive"])
def test_create_rejects_incomplete_or_nondefensive_priority(desk, kind):
    priority = list(desk.priority)
    if kind == "duplicate":
        priority.append(priority[0])
    elif kind == "missing":
        priority.pop()
    else:
        priority[0] = desk.config.strategy["gauge"]
    with pytest.raises(ValueError, match="defensive"):
        stf.create_authorization(desk.root, desk.config, APPROVAL, REASON, priority, desk.now, expires_at=EXPIRY)
    assert not desk.auth_path.exists()


def test_missing_authorization_blocks_before_market_work(desk, monkeypatch):
    mock = Mock(side_effect=AssertionError("unauthorized preparation reached market work"))
    monkeypatch.setattr(stf, "propose_buy", mock)
    with pytest.raises(FileNotFoundError):
        prepare(desk)
    mock.assert_not_called()


@pytest.mark.parametrize("when,reason", [
    (DEADLINE - timedelta(microseconds=1), None),
    (DEADLINE, "preparation deadline"),
    (EXPIRY - timedelta(microseconds=1), "preparation deadline"),
    (EXPIRY, "expired"), (EXPIRY + timedelta(microseconds=1), "expired"),
])
def test_read_deadline_and_expiry_boundaries(authorized, when, reason):
    if reason:
        with pytest.raises(ValueError, match=reason):
            stf.read_authorization(authorized.auth_path, authorized.config, when)
    else:
        assert stf.read_authorization(authorized.auth_path, authorized.config, when) == authorized.auth


@pytest.mark.parametrize("when,allowed", [(DEADLINE - timedelta(microseconds=1), True), (DEADLINE, False)])
def test_creation_readiness_deadline_boundary(desk, when, allowed):
    if allowed:
        assert authorize(desk, when)["status"] == "unused"
    else:
        with pytest.raises(ValueError, match="deadline"):
            authorize(desk, when)
        assert not desk.auth_path.exists()


@pytest.mark.parametrize("at_deadline", [False, True])
def test_prepare_hard_readiness_deadline_with_fresh_inputs(authorized, at_deadline):
    fx = authorized
    when = DEADLINE if at_deadline else DEADLINE - timedelta(milliseconds=1)
    fx.broker["fetched_at"] = when.isoformat()
    for row in fx.snapshot["data"]["snapshot_list"]:
        row["update_time"] = int(when.timestamp() * 1000)
    before = fx.auth_path.read_bytes()
    if at_deadline:
        with pytest.raises(ValueError, match="deadline"):
            prepare(fx, when)
        assert fx.auth_path.read_bytes() == before
        assert not fx.auth_path.with_suffix(".claim").exists()
    else:
        result = prepare(fx, when)
        assert result["status"] == "prepared_not_submitted"
        assert datetime.fromisoformat(result["prepared_at"]) == when


@pytest.mark.parametrize("when", [EXPIRY, NOW + timedelta(days=1)])
def test_fixed_owner_deadline_cannot_roll_to_a_new_day(desk, when):
    with pytest.raises(ValueError, match="deadline|expired|session|authorization"):
        authorize(desk, when)
    assert not desk.auth_path.exists()


def test_authorization_binds_ny_session_across_sgt_midnight(desk):
    issued = datetime.fromisoformat("2026-11-19T23:30:00+08:00")
    auth = authorize(desk, issued)
    assert auth["session_date"] == desk.day.isoformat()
    assert stf.read_authorization(desk.auth_path, desk.config, NOW) == auth
    auth["session_date"] = (desk.day - timedelta(days=1)).isoformat()
    dump(desk.auth_path, auth)
    with pytest.raises(ValueError, match="NY session"):
        stf.read_authorization(desk.auth_path, desk.config, NOW)


def test_authorization_is_invalid_before_issuance(authorized):
    with pytest.raises(ValueError, match="NY session"):
        stf.read_authorization(authorized.auth_path, authorized.config, NOW - timedelta(microseconds=1))


@pytest.mark.parametrize("field,value,reason", [
    ("status", "consumed", "used"), ("status", "used", "used"),
    ("scope", "matching_sell_only", "scope"), ("schema", 2, "scope"),
    ("acc_id", "not-the-configured-account", "account"), ("account_title", "Other paper account", "account"),
    ("nonce", None, "nonce"), ("nonce", "0" * 63, "nonce"), ("nonce", "G" * 64, "nonce"),
    ("round_trip_id", "TEST_FIRE-not-bound", "round-trip"),
    ("waived_gates", [*WAIVED, "entry.max_gap_atr"], "scope"),
    ("approval_text", "", "approval"), ("reason", "", "approval"),
    ("prepare_before", "2026-11-20T01:31:00+08:00", "changed"),
    ("expires_at", "2026-11-20T03:01:00+08:00", "changed"),
    ("issued_at", "2026-11-20T00:30:00", "timezones"),
    ("defensive_priority", [], "priority"),
])
def test_read_rejects_malformed_or_changed_authorization(authorized, field, value, reason):
    auth = {**authorized.auth, field: value}
    dump(authorized.auth_path, auth)
    assert_blocked(authorized, reason)


def test_claim_alone_blocks_even_unused_authorization(authorized):
    authorized.auth_path.with_suffix(".claim").write_text("partial claim", encoding="utf-8")
    with pytest.raises(ValueError, match="claimed"):
        stf.read_authorization(authorized.auth_path, authorized.config, NOW)


@pytest.mark.parametrize("env,value", [("FTSD_VALIDATION", "isolated"), ("FTSD_SESSION_DATE", "2026-11-19")])
def test_prepare_refuses_automation_session_overrides(authorized, monkeypatch, env, value):
    monkeypatch.setenv(env, value)
    assert_blocked(authorized, "automation/validation")


def test_empty_verified_broker_state_is_accepted(desk):
    cash, positions, orders = stf.broker_state(desk.broker, desk.config, NOW)
    assert cash == {"acc_id": desk.config.account_id, "cash": desk.equity, "total_asset": desk.equity}
    assert positions == {} and orders == []


@pytest.mark.parametrize("capture", ["cash", "positions", "orders"])
def test_broker_request_wrong_account_is_rejected(desk, capture):
    desk.broker[capture]["request"]["acc_id"] = "not-the-configured-account"
    with pytest.raises(ValueError, match="request account"):
        stf.broker_state(desk.broker, desk.config, NOW)


@pytest.mark.parametrize("capture", ["positions", "orders"])
def test_broker_request_wrong_market_is_rejected(desk, capture):
    desk.broker[capture]["request"]["market"] = "not-US"
    with pytest.raises(ValueError, match="request market"):
        stf.broker_state(desk.broker, desk.config, NOW)


@pytest.mark.parametrize("field,value", [("account_id", "other"), ("account_title", "Other paper account"),
                                          ("market_id", "not-US")])
def test_broker_account_identity_must_match(desk, field, value):
    desk.broker["accounts"]["response"]["data"]["accounts"][0][field] = value
    with pytest.raises(ValueError, match="identity"):
        stf.broker_state(desk.broker, desk.config, NOW)


@pytest.mark.parametrize("accounts", [[], "duplicate"])
def test_broker_account_must_be_unique(desk, accounts):
    rows = desk.broker["accounts"]["response"]["data"]["accounts"]
    desk.broker["accounts"]["response"]["data"]["accounts"] = rows + copy.deepcopy(rows) if accounts else []
    with pytest.raises(ValueError, match="identity"):
        stf.broker_state(desk.broker, desk.config, NOW)


@pytest.mark.parametrize("capture", ["accounts", "cash", "positions", "orders"])
def test_failed_broker_response_is_not_empty_success(desk, capture):
    desk.broker[capture]["response"]["ret_code"] = -1
    with pytest.raises(ValueError, match="successful broker"):
        stf.broker_state(desk.broker, desk.config, NOW)


@pytest.mark.parametrize("field,rows", [("positions", [{"symbol": "US.GLD", "qty": 1}]),
    ("orders", [{"order_id": "synthetic", "status": "SUBMITTED"}]),
    ("orders", [{"order_id": "synthetic", "status": "FILLED_ALL"}]),
    ("orders", [{"order_id": "synthetic", "status": "CANCELLED_ALL"}]),
    ("positions", None), ("orders", {})])
def test_nonempty_or_missing_positions_and_order_history_block(authorized, field, rows):
    authorized.broker[field]["response"]["data"][field] = rows
    assert_blocked(authorized, "flat account|positions or orders list")


@pytest.mark.parametrize("pagination", [{}, {"has_more": True}, {"has_more": None}, {"has_more": 0}])
def test_incomplete_order_pagination_blocks(authorized, pagination):
    authorized.broker["orders"]["response"]["pagination"] = pagination
    assert_blocked(authorized, "complete broker order history")


@pytest.mark.parametrize("offset", ["stale", "future", "naive"])
def test_broker_observations_must_be_fresh(desk, offset):
    stamp = NOW - timedelta(minutes=desk.config.strategy["data"]["max_quote_age_min"], seconds=1)
    if offset == "future":
        stamp = NOW + timedelta(microseconds=1)
    elif offset == "naive":
        stamp = NOW.replace(tzinfo=None)
    desk.broker["fetched_at"] = stamp.isoformat()
    with pytest.raises(ValueError, match="fresh broker"):
        stf.broker_state(desk.broker, desk.config, NOW)


@pytest.mark.parametrize("field,value", [("balance", -1), ("balance", float("nan")),
    ("total_asset", 0), ("total_asset", float("inf"))])
def test_invalid_broker_money_blocks(desk, field, value):
    desk.broker["cash"]["response"]["data"][field] = value
    with pytest.raises(ValueError, match="valid broker cash"):
        stf.broker_state(desk.broker, desk.config, NOW)


def test_full_prepare_uses_real_assess_evaluate_and_ticket_guards(authorized, monkeypatch):
    fx = authorized
    spies = {name: Mock(wraps=getattr(module, name)) for name, module in
             (("assess", rg), ("evaluate", rg), ("build_tickets", oe))}
    monkeypatch.setattr(rg, "assess", spies["assess"])
    monkeypatch.setattr(rg, "evaluate", spies["evaluate"])
    monkeypatch.setattr(oe, "build_tickets", spies["build_tickets"])
    before_ledger = (fx.root / "state" / "ledger.json").read_bytes()
    result = prepare(fx)
    for spy in spies.values():
        spy.assert_called_once()
    assert result["status"] == "prepared_not_submitted" and result["requires_owner_go"] is True
    assert result["ticker"] == "GLD" and result["side"] == "BUY"
    assert result["regime"]["state"] == "below_both"
    assert result["earnings_check"] == "ETF classification"
    assert result["order"]["technical_score"] < fx.config.strategy["entry"]["min_technical_score"]
    cats = load(fx.root / "state" / "catalysts.json")["scores"]
    assert cats[result["ticker"]]["score"] < fx.config.strategy["entry"]["min_catalyst_score"]
    assert load(fx.root / "state" / "skeptic.json")["votes"][result["ticker"]]["vote"] == "WAIT"
    assert result["waived_gates"] == WAIVED
    assert result["risk_assessment"]["defensive_only"] is True
    assert result["risk_assessment"]["risk_multiplier"] == fx.config.strategy["calendar"]["probation"]["risk_multiplier"]
    verdict = result["risk_verdict"]
    requested = rg.minimum_order_shares(fx.price, fx.config, remaining_multiplier=fx.half)
    assert verdict["requested_shares"] == requested
    assert verdict["decision"] == "RESIZE" and verdict["rule"].startswith("invalidation[")
    assert result["quantity"] == math.floor(requested * fx.half)
    assert result["quantity"] <= result["normal_size_budget"]
    assert result["quantity"] * fx.price >= fx.config.risk["limits"]["min_order_notional_usd"]
    assert Decimal(result["estimated_value"]) == Decimal(result["limit_price"]) * result["quantity"]
    ticket = result["ticket"]
    assert ticket["status"] == "ready" and ticket["test_fire"] is True
    assert ticket["ticket"]["tool"] == "mcp__moomoo__sim_trade_input_order"
    args = ticket["ticket"]["args"]
    assert args["acc_id"] == fx.config.account_id and args["market"] == oe.US_ACCOUNT_MARKET
    assert args["order_side"] == oe.SIDE["BUY"] and args["qty"] == str(result["quantity"])
    assert args["text"].startswith("TEST_FIRE ")
    consumed = load(fx.auth_path)
    assert consumed["status"] == "consumed" and consumed["prepared_buy"] == result
    assert consumed["round_trip_id"] == result["round_trip_id"] == fx.auth["round_trip_id"]
    assert result["order"]["round_trip_id"] == result["round_trip_id"]
    assert consumed["approval_text"] == APPROVAL and consumed["reason"] == REASON
    assert load(fx.auth_path.with_suffix(".claim"))["round_trip_id"] == result["round_trip_id"]
    assert (fx.root / "state" / "ledger.json").read_bytes() == before_ledger
    decisions = [json.loads(line) for line in (fx.root / "logs" / "decisions.jsonl").read_text().splitlines()]
    assert [r["event"] for r in decisions] == ["TEST_FIRE_EXCEPTION_AUTHORIZED", "TEST_FIRE_BUY_PREPARED"]
    assert decisions[-1]["submitted"] is False
    assert decisions[-1]["approval_id"] == result["order"]["approval_id"]
    with pytest.raises(ValueError, match="used|claimed"):
        prepare(fx)


def test_propose_does_not_consume_or_write_authorization(authorized):
    before = {p: p.read_bytes() for p in authorized.root.rglob("*") if p.is_file()}
    result = propose(authorized)
    assert result["ticker"] == "GLD"
    assert {p: p.read_bytes() for p in authorized.root.rglob("*") if p.is_file()} == before


def test_matching_sell_scope_never_reopens_buy_permission(authorized):
    result = prepare(authorized)
    auth = load(authorized.auth_path)
    assert "reconciled filled position" in auth["sell_scope"]
    assert "separate owner go" in auth["sell_scope"]
    assert auth["prepared_buy"]["round_trip_id"] == result["round_trip_id"]
    # Status alone must still block BUY, even if a surviving claim is removed in this fixture.
    authorized.auth_path.with_suffix(".claim").unlink()
    with pytest.raises(ValueError, match="used"):
        prepare(authorized)


def test_parallel_preparations_emit_only_one_ticket(authorized, monkeypatch):
    real_read = stf.read_authorization
    local = threading.local()
    barrier = threading.Barrier(2)

    def synchronized_read(*args, **kwargs):
        auth = real_read(*args, **kwargs)
        local.reads = getattr(local, "reads", 0) + 1
        if local.reads == 2:
            barrier.wait(timeout=20)
        return auth

    monkeypatch.setattr(stf, "read_authorization", synchronized_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(prepare, authorized) for _ in range(2)]
        results, failures = [], []
        for future in futures:
            try:
                results.append(future.result(timeout=30))
            except (ValueError, FileExistsError) as exc:
                failures.append(exc)
    assert len(results) == 1 and len(failures) == 1
    assert load(authorized.auth_path)["prepared_buy"] == results[0]
    decisions = [json.loads(line) for line in (authorized.root / "logs" / "decisions.jsonl").read_text().splitlines()]
    assert sum(r["event"] == "TEST_FIRE_BUY_PREPARED" for r in decisions) == 1


def test_atomic_replace_failure_leaves_durable_claim_and_prevents_replay(authorized, monkeypatch):
    before = authorized.auth_path.read_bytes()
    failing = Mock(side_effect=OSError("synthetic atomic write failure"))
    monkeypatch.setattr(stf, "atomic_json", failing)
    with pytest.raises(OSError, match="synthetic atomic write failure"):
        prepare(authorized)
    assert authorized.auth_path.read_bytes() == before
    assert load(authorized.auth_path.with_suffix(".claim"))["round_trip_id"] == authorized.auth["round_trip_id"]
    with pytest.raises(ValueError, match="claimed"):
        prepare(authorized)
    failing.assert_called_once()
    decisions = [json.loads(line) for line in (authorized.root / "logs" / "decisions.jsonl").read_text().splitlines()]
    assert not any(r["event"] == "TEST_FIRE_BUY_PREPARED" for r in decisions)


@pytest.mark.parametrize("control", ["HALT", "FROZEN", "missing"])
def test_manual_controls_remain_mandatory(authorized, control):
    path = authorized.root / "state" / "CONTROL.md"
    if control == "missing":
        path.unlink()
    else:
        path.write_text(control + "\n", encoding="utf-8")
    assert_blocked(authorized, "control_states")


@pytest.mark.parametrize("field", ["positions", "pending_orders"])
def test_nonempty_reconciled_ledger_blocks(authorized, field):
    path = authorized.root / "state" / "ledger.json"
    ledger = load(path)
    ledger[field] = [{"ticker": authorized.priority[0], "shares": 1}]
    dump(path, ledger)
    assert_blocked(authorized, "flat reconciled ledger")


@pytest.mark.parametrize("kind", ["stale_gauge", "stale_defensive", "future", "future_millisecond", "missing"])
def test_quote_freshness_not_waived(authorized, kind):
    fx = authorized
    tickers = [fx.config.strategy["gauge"]] if kind == "stale_gauge" else fx.priority
    stamp = NOW - timedelta(minutes=fx.config.strategy["data"]["max_quote_age_min"], seconds=1)
    if kind == "future":
        stamp = NOW + timedelta(seconds=1)
    elif kind == "future_millisecond":
        stamp = NOW + timedelta(milliseconds=1)
    for row in quote_rows(fx, tickers):
        row["update_time"] = None if kind == "missing" else int(stamp.timestamp() * 1000)
    assert_blocked(fx, "quote|stale|risk assessment")


@pytest.mark.parametrize("problem", ["cash", "notional", "risk_budget", "order_count", "reconciliation"])
def test_remaining_financial_guards_not_waived(authorized, problem):
    fx = authorized
    if problem == "cash":
        fx.broker["cash"]["response"]["data"]["balance"] = fx.equity * fx.config.risk["limits"]["min_cash_pct"] / 100
        reason = "limits.min_cash_pct"
    elif problem == "notional":
        for row in quote_rows(fx):
            row["last_price"] = fx.config.risk["limits"]["max_order_notional_usd"] * 2
        reason = "limits.max_order_notional_usd|limits.max_position_pct"
    elif problem == "risk_budget":
        required = rg.minimum_order_shares(fx.price, fx.config, remaining_multiplier=fx.half)
        width = fx.equity * fx.config.risk["per_trade"]["risk_pct"] / 100 / required * 2
        synthetic_bars(fx, tickers=fx.priority, spread=width)
        reason = "per-trade risk budget"
    elif problem == "order_count":
        path = fx.root / "state" / "ledger.json"
        ledger = load(path)
        ledger["orders_by_date"] = {fx.day.isoformat(): fx.config.risk["limits"]["max_orders_per_day"]}
        dump(path, ledger)
        reason = "limits.max_orders_per_day"
    else:
        fx.broker["cash"]["response"]["data"]["total_asset"] += 1
        reason = "reconcile"
    assert_blocked(fx, reason)


def test_nondefensive_asset_is_never_considered_below_both(authorized):
    # Making all authorized defensive entries ineligible must not fall back to the gauge.
    for row in quote_rows(authorized):
        row["sec_status"] = "HALTED"
    assert_blocked(authorized, "competition_rules.instruments")


def test_above_both_takes_only_configured_gauge_path(authorized):
    synthetic_bars(authorized, tickers=[authorized.config.strategy["gauge"]], rising=True)
    result = prepare(authorized)
    assert result["regime"]["state"] == "above_both"
    assert result["ticker"] == authorized.config.strategy["gauge"]
    assert result["risk_assessment"]["defensive_only"] is False
    assert result["quantity"] <= result["normal_size_budget"]


@pytest.mark.parametrize("guard", ["gap", "cooldown", "rumor", "earnings", "unverified_etf"])
def test_only_named_entry_gates_are_waived(authorized, guard):
    fx = authorized
    reason = ""
    if guard == "gap":
        params = se.parse_params(fx.config.strategy, fx.config.risk)
        for row in quote_rows(fx):
            ticker = row["code"].split(".")[-1]
            bars = md.parse_klines(load(fx.bars_dir / f"{ticker}.json"), row["name"])
            row["open_price"] = bars[-1]["close"] + se.atr(bars, params.atr_len) * (fx.config.strategy["entry"]["max_gap_atr"] + 1)
        reason = "entry.max_gap_atr"
    elif guard == "cooldown":
        path = fx.root / "state" / "ledger.json"
        ledger = load(path)
        ledger["last_exit_dates"] = {t: fx.day.isoformat() for t in fx.priority}
        dump(path, ledger)
        reason = "entry.reentry_cooldown_sessions"
    else:
        path = fx.root / "state" / "catalysts.json"
        cats = load(path)
        for ticker in fx.priority:
            if guard == "rumor":
                cats["scores"][ticker]["label"] = "RUMOR"
            else:
                cats["scores"][ticker]["next_earnings_sessions"] = fx.config.strategy["entry"]["earnings_blackout_sessions"]
        dump(path, cats)
        if guard in ("earnings", "unverified_etf"):
            for row in quote_rows(fx):
                row["trust_valid"] = False
        if guard == "unverified_etf":
            path.unlink()
        reason = {"rumor": "RUMOR", "earnings": "entry.earnings_blackout_sessions",
                  "unverified_etf": "earnings date or confirmed ETF"}[guard]
    assert_blocked(fx, reason)


@pytest.mark.parametrize("trust", [None, False, 1, "true"])
def test_only_literal_true_is_verified_etf_classification(authorized, trust):
    (authorized.root / "state" / "catalysts.json").unlink()
    for row in quote_rows(authorized):
        row["trust_valid"] = trust
    assert_blocked(authorized, "earnings date or confirmed ETF")


def deny_authorization_access(monkeypatch):
    original_open, original_read = Path.open, Path.read_text
    attempts = []

    def checked_open(path, *args, **kwargs):
        if path.name == AUTH_NAME:
            attempts.append(str(path))
            raise AssertionError("normal strategy must not access supervised authorization")
        return original_open(path, *args, **kwargs)

    def checked_read(path, *args, **kwargs):
        if path.name == AUTH_NAME:
            attempts.append(str(path))
            raise AssertionError("normal strategy must not read supervised authorization")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", checked_open)
    monkeypatch.setattr(Path, "read_text", checked_read)
    return attempts


@pytest.mark.parametrize("dry", [True, False])
def test_normal_us_open_never_reads_auth_and_still_rejects_low_signal(authorized, monkeypatch, dry):
    fx = authorized
    # Existing run-cycle setup supplies the actual broker-cache shapes for this path.
    paths = cycle_setup(fx.root / "normal", fx.config, NOW, prev_close=fx.equity, total_asset=fx.equity)
    shutil.copytree(fx.raw, paths.raw, dirs_exist_ok=True)
    auth_path = paths.state / AUTH_NAME
    shutil.copyfile(fx.auth_path, auth_path)
    before = auth_path.read_bytes()
    lines = []
    with monkeypatch.context() as guarded:
        attempts = deny_authorization_access(guarded)
        assert rc.cycle("us_open", dry_run=dry, config=fx.config, now=NOW,
                        tickers=list(fx.config.strategy["universe"]), paths=paths, log=lines.append) == 0, lines
        assert attempts == []
    assert auth_path.read_bytes() == before
    candidates = load(paths.state / "candidates.json")
    assert candidates["rows"] and all(row["action"] == "SKIP" for row in candidates["rows"])
    assert all(row["rule_fired"] == "entry.min_technical_score" for row in candidates["rows"])
    assert load(paths.state / "approved_orders.json")["tickets"] == []


# A separate interpreter prevents production directory globals from leaking into this fixture.
AUTOMATION_CHILD = r'''
import contextlib, io, json, os, socket, subprocess, sys, urllib.request
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
root = Path(sys.argv[1])
sys.path.insert(0, str(root / "scripts"))
import desk_common as dc
import load_config, local_ops, run_cycle as rc, order_run, automation_run, run_lifecycle
now = datetime.fromisoformat(sys.argv[2])
dc.utc_now = lambda: now
blocked = Mock(side_effect=AssertionError("network forbidden"))
socket.create_connection = blocked
socket.socket.connect = blocked
urllib.request.urlopen = blocked
local_ops.slack = Mock(return_value={"posted": False, "error": "synthetic offline"})
run_lifecycle.missed = Mock(return_value=[])
auth_reads = []
real_open, real_read = Path.open, Path.read_text
def checked_open(path, *args, **kwargs):
    if path.name == "test_fire_auth.json":
        auth_reads.append(str(path))
        raise AssertionError("automation accessed supervised authorization")
    return real_open(path, *args, **kwargs)
def checked_read(path, *args, **kwargs):
    if path.name == "test_fire_auth.json":
        auth_reads.append(str(path))
        raise AssertionError("automation read supervised authorization")
    return real_read(path, *args, **kwargs)
Path.open, Path.read_text = checked_open, checked_read
cycle_calls = []
def cycle(run, *, dry_run, now, session_day):
    config = load_config.load_config()
    paths = rc.Paths(state=dc.STATE_DIR, logs=dc.LOGS_DIR,
                     raw=dc.DATA_DIR / "raw" / session_day, dashboard=dc.DASHBOARD_DIR)
    lines = []
    code = rc.cycle(run, dry_run=dry_run, config=config, now=now,
                    tickers=list(config.strategy["universe"]), paths=paths, log=lines.append)
    cycle_calls.append({"run": run, "dry_run": dry_run, "code": code})
    return code, "\n".join(lines), dc.LOGS_DIR / "synthetic-cycle.log"
local_ops.run_cycle = cycle
worker_calls = []
def worker(command, **kwargs):
    assert Path(command[1]) == root / "scripts" / "order_run.py"
    assert kwargs["cwd"] == root
    assert "--dry-run" in command
    worker_calls.append(command)
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = order_run.main(command[2:])
    return subprocess.CompletedProcess(command, code, output.getvalue(), "")
subprocess.run = worker
outputs = []
for action in ("begin", "execute", "finish"):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = automation_run.main([action, "--run", "us_open", "--mode", "dry",
                                    "--session-date", now.astimezone(dc.market_tz(load_config.load_config().strategy)).date().isoformat()])
    assert code == 0, output.getvalue()
    outputs.append(json.loads(output.getvalue()))
assert auth_reads == []
blocked.assert_not_called()
print(json.dumps({"outputs": outputs, "auth_reads": auth_reads,
                  "worker_calls": len(worker_calls), "cycle_calls": cycle_calls}))
'''


def test_automation_lifecycle_subprocess_never_reads_or_seeds_auth(authorized):
    fx = authorized
    root = fx.root / "copied-project"
    (root / "scripts").mkdir(parents=True)
    (root / "config").mkdir()
    for path in (ROOT / "scripts").glob("*.py"):
        shutil.copyfile(path, root / "scripts" / path.name)
    for name in ("strategy.yaml", "risk.yaml", "schedule.yaml"):
        shutil.copyfile(ROOT / "config" / name, root / "config" / name)
    schedule_path = root / "config" / "schedule.yaml"
    lines = schedule_path.read_text(encoding="utf-8").splitlines()
    schedule_path.write_text("\n".join(
        ln.replace("mode: live", "mode: dry")
        if ln.strip().startswith(("us_open:", "us_mid:", "us_close:")) else ln
        for ln in lines) + "\n", encoding="utf-8")
    shutil.copytree(fx.root / "state", root / "state")
    shutil.copytree(fx.raw, root / "data" / "raw" / fx.day.isoformat())
    namespace = "supervised-auth-isolation"
    runtime = root / "data" / "validation" / namespace
    (runtime / "state").mkdir(parents=True)
    key = f"{fx.day.isoformat()}:us_open"
    dump(runtime / "state" / "broker_positions.json", {"acc_id": fx.config.account_id,
         "positions": {}, "run_key": key, "fetched_at": NOW.isoformat()})
    dump(runtime / "state" / "broker_cash.json", {"acc_id": fx.config.account_id,
         "cash": fx.equity, "total_asset": fx.equity, "run_key": key, "fetched_at": NOW.isoformat()})
    before = (root / "state" / AUTH_NAME).read_bytes()
    env = os.environ.copy()
    env.update(PYTHONDONTWRITEBYTECODE="1", FTSD_VALIDATION=namespace, FTSD_SESSION_DATE=fx.day.isoformat())
    env.pop("SLACK_WEBHOOK_URL", None)
    child = REAL_SUBPROCESS_RUN([sys.executable, "-I", "-B", "-c", AUTOMATION_CHILD, str(root), NOW.isoformat()],
                               cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert child.returncode == 0, child.stdout + child.stderr
    assert not child.stderr
    result = json.loads(child.stdout)
    assert [out["status"] for out in result["outputs"]] == ["admitted", "done", "completed"]
    assert result["worker_calls"] == 1
    assert result["cycle_calls"] == [{"run": "us_open", "dry_run": True, "code": 0}]
    assert result["auth_reads"] == []
    assert (root / "state" / AUTH_NAME).read_bytes() == before
    assert not (runtime / "state" / AUTH_NAME).exists()
    candidates = load(runtime / "state" / "candidates.json")
    assert candidates["rows"] and all(row["action"] == "SKIP" for row in candidates["rows"])
    assert all(row["rule_fired"] == "entry.min_technical_score" for row in candidates["rows"])
    assert load(runtime / "state" / "approved_orders.json")["tickets"] == []


@pytest.mark.parametrize("after_claim", [False, True])
@pytest.mark.parametrize("cutoff", [DEADLINE, EXPIRY])
def test_wall_clock_is_rechecked_before_consumption(authorized, monkeypatch, after_claim, cutoff):
    times = iter([NOW, NOW, cutoff] if after_claim else [NOW, cutoff])
    monkeypatch.setattr(dc, "utc_now", lambda: next(times))
    before = authorized.auth_path.read_bytes()
    with pytest.raises(ValueError, match="deadline|expired"):
        stf.prepare_buy(authorized.root, authorized.config, authorized.broker,
                        authorized.snapshot, authorized.bars_dir)
    assert authorized.auth_path.read_bytes() == before
    assert authorized.auth_path.with_suffix(".claim").exists() is after_claim


def test_auth_changed_after_claim_is_not_overwritten(authorized, monkeypatch):
    real_fsync = os.fsync

    def change_after_claim(fd):
        real_fsync(fd)
        auth = load(authorized.auth_path)
        auth["reason"] = "synthetic concurrent authorization edit"
        dump(authorized.auth_path, auth)

    monkeypatch.setattr(os, "fsync", change_after_claim)
    with pytest.raises(ValueError, match="authorization changed"):
        prepare(authorized)
    assert load(authorized.auth_path)["reason"] == "synthetic concurrent authorization edit"
    assert load(authorized.auth_path)["status"] == "unused"
    assert authorized.auth_path.with_suffix(".claim").exists()


@pytest.mark.parametrize("count", [None, True, -1, "0"])
def test_missing_or_invalid_mcp_error_count_fails_closed(authorized, count):
    authorized.broker["mcp_errors"] = count
    assert_blocked(authorized, "MCP error count")


def test_mcp_error_integrity_guard_is_not_waived(authorized):
    conditions = authorized.config.risk["kill_switches"]["integrity"]["when"]
    trigger = next(c for c in conditions if c.startswith("mcp_errors_in_run >= "))
    authorized.broker["mcp_errors"] = int(trigger.split(">= ")[1])
    assert_blocked(authorized, "risk assessment")


@pytest.mark.parametrize("field", ["balance", "total_asset"])
def test_boolean_broker_money_is_not_a_number(desk, field):
    desk.broker["cash"]["response"]["data"][field] = True
    with pytest.raises(ValueError, match="valid broker cash"):
        stf.broker_state(desk.broker, desk.config, NOW)


def test_price_deviation_guard_is_not_waived(authorized, monkeypatch):
    limit = authorized.price * (1 + authorized.config.risk["limits"]["max_price_deviation_pct"] / 100) + 1
    monkeypatch.setattr(stf, "entry_limit", lambda *_: limit)
    assert_blocked(authorized, "max_price_deviation")
