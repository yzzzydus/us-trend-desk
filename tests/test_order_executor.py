import sys
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import load_config as lc  # noqa: E402
import order_executor as oe  # noqa: E402
import order_reports  # noqa: E402
from conftest import confirmed, ctx, position  # noqa: E402
from equity import ledger_cash  # noqa: E402
import supervised_test_fire as stf  # noqa: E402

IN_SESSION = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)      # 10:00 New York
AFTER_CLOSE = datetime(2026, 11, 18, 22, 0, tzinfo=timezone.utc)     # 17:00 New York
TODAY = date(2026, 11, 18)


def test_live_refused_while_unconfirmed(config):
    c = confirmed(config, account_id=lc.UNCONFIRMED)
    verdict = oe.review_order({"account_id": c.account_id}, c, dry_run=False)
    assert verdict.allowed is False
    assert verdict.mode == "live"
    assert "unconfirmed" in verdict.reason


def test_dry_run_allowed_while_unconfirmed(config):
    c = confirmed(config, account_id=lc.UNCONFIRMED)
    verdict = oe.review_order({"account_id": c.account_id}, c, dry_run=True)
    assert verdict.allowed is True
    assert verdict.mode == "dry_run"


def test_wrong_account_refused_even_in_dry_run():
    config = lc.load_config()
    verdict = oe.review_order({"account_id": "9900002"}, config, dry_run=True)
    assert verdict.allowed is False
    assert "9900002" in verdict.reason


def test_confirmed_account_live_allowed():
    config = lc.Config(strategy={}, risk={}, account_id="9999999")
    verdict = oe.review_order({"account_id": "9999999"}, config, dry_run=False)
    assert verdict.allowed is True and verdict.mode == "live"


def test_prohibited_account_refused_even_if_configured():
    config = lc.Config(strategy={}, risk={}, account_id="9900004")
    assert oe.review_order({"account_id": "9900004"}, config, dry_run=True).allowed is False


def test_cli_reports_guard(capsys):
    assert oe.main([]) == 0
    out = capsys.readouterr().out
    assert "account: 9900001" in out
    assert "live: ALLOWED" in out
    assert "dry_run: ALLOWED" in out


# --- check_order / tickets ------------------------------------------------------------------

def order(**kw):
    base = {"ticker": "XLE", "side": "BUY", "intent": "ENTER", "shares": 50, "limit_price": 100.2,
            "approval_id": "20261118-us_open-XLE-abc", "atr": 2.5, "stop_atr_multiple": 2.0}
    base.update(kw)
    return base


def test_check_order_needs_approval_id(config):
    c = confirmed(config)
    v = oe.check_order({**order(approval_id=None), "account_id": c.account_id}, c, 100.0, IN_SESSION, dry_run=False)
    assert not v.allowed and v.reason == "no approval id"


def test_check_order_price_deviation(config):
    c = confirmed(config)
    v = oe.check_order({**order(limit_price=102.5), "account_id": c.account_id}, c, 100.0, IN_SESSION, dry_run=False)
    assert not v.allowed and "from last quote" in v.reason
    ok = oe.check_order({**order(limit_price=101.9), "account_id": c.account_id}, c, 100.0, IN_SESSION, dry_run=False)
    assert ok.allowed


def test_check_order_missing_quote(config):
    c = confirmed(config)
    v = oe.check_order({**order(), "account_id": c.account_id}, c, None, IN_SESSION, dry_run=False)
    assert not v.allowed and v.reason.startswith("missing")


def test_check_order_limit_only(config):
    c = confirmed(config)
    v = oe.check_order({**order(order_type="market"), "account_id": c.account_id}, c, 100.0, IN_SESSION, dry_run=False)
    assert not v.allowed and v.reason == "only limit orders"


def test_check_order_regular_session_only(config):
    c = confirmed(config)
    live = oe.check_order({**order(), "account_id": c.account_id}, c, 100.0, AFTER_CLOSE, dry_run=False)
    dry = oe.check_order({**order(), "account_id": c.account_id}, c, 100.0, AFTER_CLOSE, dry_run=True)
    assert not live.allowed and live.reason == "outside the regular session"
    assert dry.allowed and "outside the regular session" in dry.reason


def test_ticket_shape(config):
    c = confirmed(config)
    t = oe.order_ticket(order(), c)
    assert t["tool"] == "mcp__moomoo__sim_trade_input_order"
    assert t["args"] == {"acc_id": "9999999", "market": 100, "symbol": "US.XLE", "order_type": 1,
                         "order_side": 1, "qty": "50", "price": "100.20", "order_trade_time_type": 1,
                         "text": "20261118-us_open-XLE-abc"}


def test_build_tickets_refuses_live_while_unconfirmed(config):
    c = confirmed(config, account_id=lc.UNCONFIRMED)
    out = oe.build_tickets([order()], c, {"XLE": {"last_price": 100.0}}, IN_SESSION, dry_run=False)
    assert out[0]["status"] == "refused" and "unconfirmed" in out[0]["reason"] and "ticket" not in out[0]
    dry = oe.build_tickets([order()], c, {"XLE": {"last_price": 100.0}}, IN_SESSION, dry_run=True)
    assert dry[0]["status"] == "dry_run" and dry[0]["ticket"]["args"]["acc_id"] == lc.UNCONFIRMED


def test_ticket_session_is_intraday_only_from_config(config):
    c = confirmed(config)
    assert oe.trade_time_type(c.strategy) == 1
    assert oe.order_ticket(order(), c)["args"]["order_trade_time_type"] == 1


def test_non_regular_session_never_emits_pre_or_after(config):
    c = confirmed(config)
    c.strategy["instruments"]["session"] = "extended"
    with pytest.raises(ValueError):
        oe.trade_time_type(c.strategy)
    v = oe.check_order({**order(), "account_id": c.account_id}, c, 100.0, IN_SESSION, dry_run=True)
    assert not v.allowed and "intraday-only" in v.reason


# --- reconcile ------------------------------------------------------------------------------

def pending(**kw):
    p = {"approval_id": "A1", "ticker": "XLE", "side": "BUY", "intent": "ENTER", "shares": 100,
         "limit_price": 100.2, "atr": 2.5, "stop_atr_multiple": 2.0, "session_date": "2026-11-17",
         "run": "us_open", "trade_id": None, "exit_type": None}
    p.update(kw)
    return p


def test_partial_buy_fill_keeps_working_order_pending_for_the_relay_to_cancel(config):
    led = {"positions": [], "pending_orders": [pending()]}
    rep = {"A1": {"order_id": "O1", "status": "FILLED_PART", "filled_qty": 60, "avg_fill_price": 100.1}}
    out = oe.reconcile(led, rep, config, TODAY)
    pos = out["ledger"]["positions"][0]
    assert pos["shares"] == 60 and pos["initial_shares"] == 60
    assert pos["stop"] == pytest.approx(95.1) and pos["initial_risk_usd"] == pytest.approx(300.0)
    assert out["cancels"] == []
    assert out["ledger"]["pending_orders"] == [{**pending(), "filled_qty": 60, "fee_booked": True}]
    assert out["ledger"]["fees_paid"] == pytest.approx(config.strategy["fees"]["per_order_usd"])
    assert out["fills"][0]["filled_qty"] == 60 and out["fills"][0]["ordered_qty"] == 100


def test_working_order_folds_only_new_fills_and_books_the_entry_fee_once(config):
    led = {"positions": [], "pending_orders": [pending()]}
    first = {"A1": {"order_id": "O1", "status": "FILLED_PART", "filled_qty": 60, "avg_fill_price": 100.0}}
    once = oe.reconcile(led, first, config, TODAY)
    assert oe.reconcile(once["ledger"], first, config, TODAY) == {
        **once, "fills": []}
    second = {"A1": {"order_id": "O1", "status": "FILLED_PART", "filled_qty": 80, "avg_fill_price": 100.5}}
    out = oe.reconcile(once["ledger"], second, config, TODAY)
    assert [f["filled_qty"] for f in out["fills"]] == [20]
    pos = out["ledger"]["positions"][0]
    assert pos["shares"] == 80
    assert pos["entry_price"] == pytest.approx((100.0 * 60 + 100.5 * 20) / 80)
    assert out["ledger"]["fees_paid"] == pytest.approx(config.strategy["fees"]["per_order_usd"])
    assert out["ledger"]["pending_orders"][0]["filled_qty"] == 80


def test_filled_quantity_moving_backwards_is_never_replayed(config):
    rep = {"A1": {"order_id": "O1", "status": "FILLED_PART", "filled_qty": 60, "avg_fill_price": 100.0}}
    led = {"positions": [position("XLE", shares=60, entry=100.0, stop=95.0, trade_id="A1")],
           "pending_orders": [{**pending(), "filled_qty": 60, "fee_booked": True}]}
    out = oe.reconcile(led, {**rep, "A1": {**rep["A1"], "filled_qty": 50}}, config, TODAY)
    assert out["errors"] and out["fills"] == []
    assert out["ledger"]["positions"] == led["positions"]


@pytest.mark.parametrize("status, filled, stays_pending", [
    ("FILLED_ALL", 100, False), ("FILLED", 100, False), ("FILLED_PART", 60, True),
    ("SUBMITTED", 0, True), ("CANCELLED_ALL", 0, False), ("CANCELLED", 0, False),
    ("CANCELED", 0, False), ("FAILED", 0, False), ("REJECTED", 0, False),
    ("SUBMIT_FAILED", 0, False), ("DISABLED", 0, False), ("DELETED", 0, False),
])
def test_normalized_reports_reconcile_with_executor_statuses(config, status, filled, stays_pending):
    row = {"remark": "TEST_FIRE A1", "order_id": "O1", "order_status": status,
           "order_qty": 100, "dealt_qty": filled, "dealt_avg_price": 100.1 if filled else None}
    reports, missing = order_reports.match_reports([row], ["A1"])
    assert missing == []
    out = oe.reconcile({"pending_orders": [pending(test_fire=True)]}, reports, config, TODAY)
    assert out["errors"] == [] and out["cancels"] == []
    assert bool(out["ledger"]["pending_orders"]) is stays_pending
    if filled:
        assert out["fills"][0]["filled_qty"] == filled and out["fills"][0]["test_fire"] is True
        assert out["ledger"]["positions"][0]["shares"] == filled
    else:
        assert out["fills"] == [] and out["ledger"]["positions"] == []


def test_normalized_terminal_cancelled_partial_fill_needs_no_redundant_cancel(config):
    row = {"remark": "TEST_FIRE A1", "order_id": "O1", "order_status": "CANCELLED_PART",
           "order_qty": "100", "dealt_qty": "60", "dealt_avg_price": "100.1"}
    reports, missing = order_reports.match_reports([row], ["A1"])
    assert missing == [] and reports["A1"]["status"] in oe.FINAL_STATUSES
    out = oe.reconcile({"pending_orders": [pending(test_fire=True)]}, reports, config, TODAY)
    assert out["cancels"] == [] and out["errors"] == []
    assert out["fills"][0]["filled_qty"] == 60 and out["fills"][0]["test_fire"] is True
    pos = out["ledger"]["positions"][0]
    assert pos["shares"] == 60 and pos["stop"] == pytest.approx(95.1)
    assert out["ledger"]["pending_orders"] == []


@pytest.mark.parametrize("status", ["CANCELLING_PART", "CANCELLING_ALL"])
def test_normalization_does_not_promote_cancel_requests_to_terminal(status):
    assert order_reports.normalize_status(status) == status
    assert order_reports.normalize_status(status) not in oe.FINAL_STATUSES


@pytest.mark.parametrize("status", ["UNKNOWN", "NOT_FILLED", 0, 8, "8", 4.0, True, None, ""])
def test_invalid_broker_status_stops_before_reconciliation_or_cancel(config, monkeypatch, status):
    reconcile = Mock(wraps=oe.reconcile)
    cancel = Mock(wraps=oe.cancel_ticket)
    monkeypatch.setattr(oe, "cancel_ticket", cancel)
    ledger = {"pending_orders": [pending()]}
    row = {"remark": "TEST_FIRE A1", "order_id": "O1", "order_status": status,
           "dealt_qty": 60, "dealt_avg_price": 100.1}
    with pytest.raises(ValueError, match="broker status"):
        reports, _ = order_reports.match_reports([row], ["A1"])
        reconcile(ledger, reports, config, TODAY)
    reconcile.assert_not_called()
    cancel.assert_not_called()
    assert ledger == {"pending_orders": [pending()]}


@pytest.fixture
def actual_sim_buy():
    return {"ret_code": 0, "ret_msg": "success", "data": {"orders": [{
        "aux_price": None, "avg_fill_price": "337.026", "create_time": "1795105025000000",
        "cum_qty": "6", "market": 2, "order_id": "3118276", "order_trade_time_type": 1,
        "order_type": 1, "price": "337.6", "qty": "6", "side": 1, "status": 4,
        "stock_name": "SPDR Gold ETF", "symbol": "GLD",
        "text": "TEST_FIRE 20261119-supervised_test_fire-GLD-b53acda313",
        "time_in_force": 0, "update_time": "1795105035000000"
    }]}, "pagination": {"has_more": False, "next_key": "0"}}


def test_actual_order_3118276_reconciles_once_with_broker_position_and_cash(config, actual_sim_buy):
    aid = "20261119-supervised_test_fire-GLD-b53acda313"
    reports, missing = order_reports.match_reports(order_reports.order_rows(actual_sim_buy), [aid])
    assert missing == []
    assert reports[aid] == {"order_id": "3118276", "status": "FILLED_ALL", "raw_status": 4,
                            "filled_qty": 6, "avg_fill_price": 337.026}
    led = {"positions": [], "pending_orders": [pending(
        approval_id=aid, ticker="GLD", shares=6, limit_price=337.6, atr=6.956520163696077,
        stop_atr_multiple=config.strategy["exit"]["stop_atr_multiple"],
        session_date="2026-11-19", run="supervised_test_fire", test_fire=True)]}
    result = oe.reconcile(led, reports, config, date(2026, 11, 19))
    assert result["errors"] == result["cancels"] == result["ledger"]["pending_orders"] == []
    pos = result["ledger"]["positions"][0]
    broker_position = {"symbol": "GLD", "qty": "6", "qty_avbl": "6", "cost_price": "337.026"}
    assert pos["ticker"] == broker_position["symbol"]
    assert pos["shares"] == int(broker_position["qty"]) == int(broker_position["qty_avbl"])
    assert pos["entry_price"] == float(broker_position["cost_price"])
    assert pos["test_fire"] is True and result["fills"][0]["test_fire"] is True
    assert ledger_cash(result["ledger"], config) == pytest.approx(97976.854, rel=0, abs=1e-8)
    assert stf.reconciled_cash(result["ledger"], config, "97976.854") == 97976.854
    with pytest.raises(ValueError, match="cash does not reconcile"):
        stf.reconciled_cash(result["ledger"], config, "97976.855")
    assert result["ledger"]["fees_paid"] == config.strategy["fees"]["per_order_usd"]
    again = oe.reconcile(result["ledger"], reports, config, date(2026, 11, 19))
    assert again["ledger"] == result["ledger"] and again["fills"] == again["cancels"] == []


@pytest.mark.parametrize("raw,filled,stays_pending", [
    (1, 0, True), (2, 0, True), (3, 3, True), (4, 6, False),
    (5, 0, False), (6, 0, False), (7, 3, False),
])
def test_all_documented_sim_statuses_reconcile(config, actual_sim_buy, raw, filled, stays_pending):
    row = actual_sim_buy["data"]["orders"][0]
    row.update(status=raw, cum_qty=str(filled), avg_fill_price="337.026" if filled else "0", text="A1")
    reports, missing = order_reports.match_reports([row], ["A1"])
    assert missing == []
    result = oe.reconcile({"pending_orders": [pending(ticker="GLD", shares=6, test_fire=True)]},
                          reports, config, TODAY)
    assert result["errors"] == [] and result["cancels"] == []
    assert bool(result["ledger"]["pending_orders"]) is stays_pending
    assert (result["ledger"]["positions"][0]["shares"] if filled else len(result["fills"])) == filled


def test_actual_test_fire_buy_and_sell_map_to_flat_with_rounded_fees(config, actual_sim_buy):
    buy_row = actual_sim_buy["data"]["orders"][0]
    buy_id = buy_row["text"].removeprefix("TEST_FIRE ")
    sell_id = "20261119-supervised_close-GLD-e3b10d943f"
    sell_row = {**buy_row, "order_id": "3118411", "side": 2, "price": "337.16",
                "avg_fill_price": "337.46", "create_time": "1795107600000000",
                "update_time": "1795107603000000", "text": "TEST_FIRE " + sell_id}
    reports, missing = order_reports.match_reports([buy_row, sell_row], [buy_id, sell_id])
    assert missing == []
    assert all(r["raw_status"] == 4 and r["status"] == "FILLED_ALL" for r in reports.values())
    day = date(2026, 11, 19)
    entry = oe.reconcile({"pending_orders": [pending(approval_id=buy_id, ticker="GLD", shares=6,
        atr=6.956520163696077, session_date=day.isoformat(), test_fire=True)]}, reports, config, day)
    entry["ledger"]["pending_orders"] = [pending(approval_id=sell_id, ticker="GLD", side="SELL",
        shares=6, trade_id=buy_id, session_date=day.isoformat(), test_fire=True, exit_type="supervised_close")]
    closed = oe.reconcile(entry["ledger"], reports, config, day)
    assert closed["ledger"]["positions"] == closed["ledger"]["pending_orders"] == closed["errors"] == closed["cancels"] == []
    assert closed["ledger"]["closed_trades"][0]["test_fire"] is True
    assert closed["fills"][0]["filled_qty"] == 6 and closed["fills"][0]["fill_price"] == 337.46
    result = stf.round_trip_result(reports[buy_id], reports[sell_id], "100000", "100000.614", config)
    assert result == {"gross_usd": "2.604", "configured_fees_usd": "1.99",
                      "configured_net_usd": "0.614", "broker_cash_result_usd": "0.614",
                      "broker_implied_deductions_usd": "1.990", "cash_difference_usd": "0.000",
                      "cash_reconciled": True}


def test_round_trip_result_rejects_unrounded_fee_cash(config):
    buy = {"status": "FILLED_ALL", "filled_qty": 6, "avg_fill_price": 337.026}
    sell = {**buy, "avg_fill_price": 337.46}
    result = stf.round_trip_result(buy, sell, "100000", "100000.623004", config)
    assert result["cash_reconciled"] is False
    assert result["cash_difference_usd"] == "0.009004"


@pytest.mark.parametrize("change", [{"filled_qty": 3}, {"status": "FILLED_PART"}])
def test_round_trip_result_refuses_incomplete_exit(config, change):
    buy = {"status": "FILLED_ALL", "filled_qty": 6, "avg_fill_price": 337.026}
    with pytest.raises(ValueError, match="matching fully filled"):
        stf.round_trip_result(buy, {**buy, **change}, "100000", "100000.614", config)


@pytest.fixture
def exit_inputs(config):
    c = confirmed(config)
    now = datetime(2026, 11, 19, 19, 1, tzinfo=timezone.utc)
    pos = position("GLD", shares=6, entry=337.026, stop=323.113, test_fire=True)
    led = {"positions": [pos], "pending_orders": []}
    context = ctx(c, session_date=now.date(), run="supervised_close", broker_positions={"GLD": 6})
    context.quotes["GLD"].update(last_price=337.11, update_time_ms=int(now.timestamp() * 1000))
    return c, now, pos, led, context


@pytest.mark.parametrize("auth_state", ["missing", "expired", "consumed"])
def test_supervised_exit_after_0300_never_reads_entry_authorization(exit_inputs, tmp_path, monkeypatch, auth_state):
    import json
    c, now, pos, led, context = exit_inputs
    auth = tmp_path / "test_fire_auth.json"
    if auth_state != "missing":
        auth.write_text(json.dumps({"status": auth_state, "expires_at": "2026-11-20T03:00:00+08:00"}))
    monkeypatch.setattr(stf, "read_authorization", Mock(side_effect=AssertionError("no entry authorization")))
    monkeypatch.setattr(Path, "open", Mock(side_effect=AssertionError("exit must not read files")))
    result = stf.propose_exit(led, c, context, 100000.0, pos["trade_id"], 6, now)
    assert result["quantity"] == 6 and result["side"] == "SELL"
    assert result["limit_price"] == "336.44" and result["estimated_value"] == "2018.64"
    assert result["ticket"]["ticket"]["args"]["qty"] == "6"
    assert result["ticket"]["ticket"]["args"]["text"].startswith("TEST_FIRE ")
    assert result["order"]["trade_id"] == pos["trade_id"] and result["requires_owner_go"]


@pytest.mark.parametrize("guard", ["FROZEN", "account", "available", "pending", "stale", "future", "session",
                                   "orders", "mismatch", "no_broker", "no_freshness", "price", "timestamp"])
def test_supervised_exit_preserves_non_entry_guards(exit_inputs, guard):
    c, now, pos, led, context = exit_inputs
    available = 6
    if guard == "FROZEN": context.control_state = "FROZEN"
    if guard == "account": context.account_id = "9900002"
    if guard == "available": available = 5
    if guard == "pending": led["pending_orders"] = [pending()]
    if guard == "stale": context.stale["GLD"] = True
    if guard == "future": context.quotes["GLD"]["update_time_ms"] += 1
    if guard == "session": now = datetime(2026, 11, 19, 22, 0, tzinfo=timezone.utc)
    if guard == "orders": context.orders_today = c.risk["limits"]["max_orders_per_day"]
    if guard == "mismatch": context.broker_positions = {"GLD": 5}
    if guard == "no_broker": context.broker_positions = None
    if guard == "no_freshness": context.check_staleness = False
    if guard == "price": context.quotes["GLD"]["last_price"] = float("nan")
    if guard == "timestamp": context.quotes["GLD"]["update_time_ms"] = None
    if guard == "session": context.quotes["GLD"]["update_time_ms"] = int(now.timestamp() * 1000)
    with pytest.raises(ValueError):
        stf.propose_exit(led, c, context, 100000.0, pos["trade_id"], available, now)


def test_supervised_exit_allowed_in_halt_and_below_entry_minimum(exit_inputs):
    c, now, pos, led, context = exit_inputs
    context.control_state = "HALT"
    context.quotes["GLD"]["last_price"] = 100.0
    result = stf.propose_exit(led, c, context, 100000.0, pos["trade_id"], 6, now)
    assert result["quantity"] == 6 and result["risk_assessment"]["entries_allowed"] is False


def test_full_fill_needs_no_cancel(config):
    rep = {"A1": {"order_id": "O1", "status": "FILLED_ALL", "filled_qty": 100, "avg_fill_price": 100.0}}
    out = oe.reconcile({"pending_orders": [pending()]}, rep, config, TODAY)
    assert out["cancels"] == [] and out["ledger"]["positions"][0]["shares"] == 100


def test_unfilled_entry_stays_pending_for_the_next_run(config):
    rep = {"A1": {"order_id": "O1", "status": "SUBMITTED", "filled_qty": 0, "avg_fill_price": None}}
    out = oe.reconcile({"pending_orders": [pending()]}, rep, config, TODAY)
    assert out["cancels"] == []
    assert out["ledger"]["positions"] == [] and out["ledger"]["fees_paid"] == 0.0
    assert out["ledger"]["pending_orders"] == [{**pending(), "filled_qty": 0}]


def test_missing_report_stays_pending(config):
    out = oe.reconcile({"pending_orders": [pending()]}, {}, config, TODAY)
    assert out["errors"] == ["missing: order report for A1"]
    assert out["ledger"]["pending_orders"] == [pending()]


def test_sell_fill_books_pnl_with_both_fees(config):
    fees = config.strategy["fees"]
    pos = position("XLE", shares=60, entry=100.0, stop=95.0)
    led = {"positions": [pos], "pending_orders": [pending(side="SELL", shares=60, trade_id="T-XLE", exit_type="stop")],
           "fees_paid": 0.99}
    rep = {"A1": {"order_id": "O2", "status": "FILLED_ALL", "filled_qty": 60, "avg_fill_price": 106.0}}
    out = oe.reconcile(led, rep, config, TODAY)
    activity = (Decimal(str(fees["sell_per_share_usd"])) * rep["A1"]["filled_qty"]).quantize(
        Decimal("0.01"), rounding=ROUND_CEILING)
    sell_fee = float(Decimal(str(fees["per_order_usd"])) + activity)
    trade = out["ledger"]["closed_trades"][0]
    assert out["ledger"]["positions"] == []
    assert out["ledger"]["realized_pnl"] == pytest.approx(360.0)
    assert out["ledger"]["fees_paid"] == pytest.approx(0.99 + sell_fee)
    assert trade["fees"] == pytest.approx(pos["entry_fees"] + sell_fee)
    assert trade["pnl_net"] == pytest.approx(360.0 - pos["entry_fees"] - sell_fee)
    assert trade["r_multiple"] == pytest.approx(trade["pnl_net"] / 300.0)
    assert out["ledger"]["last_exit_dates"] == {"XLE": "2026-11-18"}


def test_partial_exit_marks_partial_done(config):
    pos = position("XLE", shares=60)
    led = {"positions": [pos], "pending_orders": [pending(side="SELL", shares=30, trade_id="T-XLE", exit_type="partial")]}
    rep = {"A1": {"order_id": "O3", "status": "FILLED_ALL", "filled_qty": 30, "avg_fill_price": 110.0}}
    out = oe.reconcile(led, rep, config, TODAY)
    left = out["ledger"]["positions"][0]
    assert left["shares"] == 30 and left["partial_done"] is True and out["ledger"]["closed_trades"] == []


def test_test_fire_marker_survives_entry_and_exit(config):
    c = confirmed(config)
    test_order = order(ticker="SPY", shares=1, test_fire=True, approval_id="TEST-SPY")
    tickets = oe.build_tickets([test_order], c, {"SPY": {"last_price": 100.0}}, IN_SESSION, dry_run=False)
    assert tickets[0]["ticket"]["args"]["text"] == "TEST_FIRE TEST-SPY"
    assert tickets[0]["test_fire"] is True
    pending_orders = oe.pending_from_tickets(tickets, [test_order], TODAY, "us_open")
    entry = oe.reconcile({"pending_orders": pending_orders},
                         {"TEST-SPY": {"order_id": "E1", "status": "FILLED_ALL", "filled_qty": 1,
                                       "avg_fill_price": 100.0}}, c, TODAY)
    assert entry["fills"][0]["test_fire"] is True
    pos = entry["ledger"]["positions"][0]
    assert pos["test_fire"] is True and pos["shares"] == 1
    entry["ledger"]["pending_orders"] = [pending(ticker="SPY", side="SELL", shares=1, trade_id="TEST-SPY")]
    exit_result = oe.reconcile(entry["ledger"], {"A1": {"order_id": "E2", "status": "FILLED_ALL",
                                                      "filled_qty": 1, "avg_fill_price": 101.0}}, c, TODAY)
    assert exit_result["fills"][0]["test_fire"] is True
    assert exit_result["ledger"]["closed_trades"][0]["test_fire"] is True


def test_test_fire_does_not_bypass_account_or_session_guards(config):
    c = confirmed(config, account_id=lc.UNCONFIRMED)
    out = oe.build_tickets([order(test_fire=True)], c, {"XLE": {"last_price": 100.0}}, IN_SESSION, dry_run=False)
    assert out[0]["status"] == "refused"
    c = confirmed(config)
    out = oe.build_tickets([order(test_fire=True)], c, {"XLE": {"last_price": 100.0}}, AFTER_CLOSE, dry_run=False)
    assert out[0]["status"] == "refused"


def test_test_fire_text_stays_inside_schema_limit(config):
    text = oe.order_ticket(order(test_fire=True, approval_id="a" * 150), config)["args"]["text"]
    assert text.startswith("TEST_FIRE ") and len(text.encode("utf-8")) <= 100


def test_fee_for(config):
    fees = config.strategy["fees"]
    assert oe.fee_for(config, "BUY", 100) == fees["per_order_usd"]
    activity = (Decimal(str(fees["sell_per_share_usd"])) * 100).quantize(
        Decimal("0.01"), rounding=ROUND_CEILING)
    assert oe.fee_for(config, "SELL", 100) == float(Decimal(str(fees["per_order_usd"])) + activity)


@pytest.mark.parametrize("side,rate,qty,activity", [
    pytest.param("SELL", 0.000001, 1, "0.01", id="tiny-positive"),
    pytest.param("SELL", 0.001, 10, "0.01", id="exact-cent"),
    pytest.param("SELL", 0.1, 0.1, "0.01", id="exact-cent-fractional-qty"),
    pytest.param("SELL", 0.001001, 10, "0.02", id="above-cent"),
    pytest.param("SELL", 0.02, 0, "0.00", id="zero-qty"),
    pytest.param("SELL", 0.0, 10, "0.00", id="zero-rate"),
    pytest.param("BUY", 0.1, 100, "0.00", id="buy-unchanged"),
])
def test_fee_for_rounds_only_sell_activity(config, side, rate, qty, activity):
    from risk_guard import order_fee

    c = confirmed(config)
    c.strategy["fees"].update(per_order_usd=1.2345, sell_per_share_usd=rate)
    fee = oe.fee_for(c, side, qty)
    assert isinstance(fee, float)
    assert fee == float(Decimal(str(c.strategy["fees"]["per_order_usd"])) + Decimal(activity))
    assert order_fee(c, side, qty) == fee


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_fee_for_actual_test_fire_six_shares(config, actual_sim_buy, side):
    c = confirmed(config)
    qty = int(actual_sim_buy["data"]["orders"][0]["cum_qty"])
    assert qty == 6
    fees = c.strategy["fees"]
    activity = (Decimal(str(fees["sell_per_share_usd"])) * qty).quantize(
        Decimal("0.01"), rounding=ROUND_CEILING) if side == "SELL" else Decimal("0")
    fee = oe.fee_for(c, side, qty)
    assert isinstance(fee, float)
    assert fee == float(Decimal(str(fees["per_order_usd"])) + activity)
