"""Order-phase contracts: claims, remarks, raw-reply guards, independent confirmation.

No broker, network, subprocess or Slack call happens here; the relayed replies are synthetic.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

import order_executor as executor
import order_phase as phase
from desk_common import MissingData

SESSION = "2026-11-20"
IDENTITY = {"run": "us_open", "session_date": SESSION, "mode": "live"}
NOW = datetime.fromisoformat("2026-11-20T14:46:00+00:00")
FETCHED = NOW + timedelta(seconds=90)


def micros(stamp):
    return str(int(stamp.timestamp() * 1_000_000))


def ticket(aid="20261120-us_open-NVDA-aaaaaaaaaa", ticker="NVDA", side="BUY", shares=10,
           limit=100.0, status="ready", test_fire=False):
    return {"approval_id": aid, "ticker": ticker, "side": side, "shares": shares,
            "limit_price": limit, "status": status, "test_fire": test_fire}


def pending(aid="20261120-us_open-NVDA-aaaaaaaaaa", ticker="NVDA", side="BUY", shares=10, limit=100.0,
            session=SESSION, run="us_open"):
    return {"approval_id": aid, "ticker": ticker, "side": side, "shares": shares,
            "limit_price": limit, "session_date": session, "run": run}


def row(aid="20261120-us_open-NVDA-aaaaaaaaaa", *, status=2, qty=10, cum=0, price="100.0",
        avg=None, side=1, ticker="NVDA", text=None, oid="9001", created=None, market=2,
        order_type=1, ttt=1):
    return {"order_id": oid, "status": status, "qty": str(qty), "cum_qty": str(cum),
            "price": price, "avg_fill_price": avg, "side": side, "symbol": "US." + ticker,
            "text": text if text is not None else phase.remark(IDENTITY, aid),
            "order_type": order_type, "order_trade_time_type": ttt,
            "create_time": micros(created or NOW + timedelta(seconds=5)),
            "update_time": micros(created or NOW + timedelta(seconds=5)), "market": market,
            "time_in_force": 0}


def page(rows, has_more=False, next_key="0"):
    return {"ret_code": 0, "ret_msg": "success", "data": {"orders": rows},
            "pagination": {"has_more": has_more, "next_key": next_key}}


def claim_for(tk, *, now=NOW):
    args = executor.order_ticket({**tk, "test_fire": bool(tk.get("test_fire"))},
                                 _config(), remark=phase.remark(IDENTITY, tk["approval_id"]))["args"]
    return {"kind": "place", "approval_id": tk["approval_id"], "ticker": tk["ticker"],
            "side": tk["side"], "shares": int(tk["shares"]), "limit_price": tk["limit_price"],
            "session_date": SESSION, "run": "us_open", "issued_at": now.isoformat(),
            "remark": args["text"], "request": {"tool": "mcp__moomoo__sim_trade_input_order",
                                                "arguments": args, "send": True}}


def exit_ticket(aid="20261120-us_open-NVDA-exit", ticker="NVDA", shares=10, limit=100.0, side="SELL"):
    return {"approval_id": aid, "ticker": ticker, "side": side, "shares": shares,
            "limit_price": limit, "status": "ready", "test_fire": False}


def exit_ledger(*tickets, held=None, trade_id="t-nvda", position=10):
    """Exit tickets paired with their recorded pending orders and one open long."""
    orders, ledger_tickets = [], []
    for tk in tickets:
        orders.append({"approval_id": tk["approval_id"], "ticker": tk["ticker"], "side": tk["side"],
                       "intent": "EXIT", "shares": tk["shares"], "limit_price": tk["limit_price"],
                       "session_date": SESSION, "run": "us_open", "trade_id": trade_id,
                       "exit_type": "stop", "test_fire": False})
        ledger_tickets.append(tk)
    return ({"tickets": ledger_tickets},
            {"pending_orders": orders,
             "positions": ([{"ticker": tickets[0]["ticker"], "trade_id": trade_id,
                             "shares": position}] if tickets else [])})


def plan_exits(tmp_path, artifact, ledger, held, identity=IDENTITY, now=NOW):
    return phase.plan_actions(identity, artifact, ledger, tmp_path, _config(), now, held=held)


def _config():
    import load_config
    return load_config.load_config()


def classify(rows, *, claims=None, ledger=None, fetched=FETCHED):
    return phase.match_and_classify(IDENTITY, ledger or {"pending_orders": []},
                                    claims or {}, rows, _config().account_id, fetched)


def test_exit_over_the_broker_holding_is_clamped_and_reported(tmp_path):
    tk = exit_ticket()
    artifact, ledger = exit_ledger(tk)
    out = plan_exits(tmp_path, artifact, ledger, {"NVDA": 8})
    assert out["halts"] == [] and out["refused"] == []
    assert len(out["actions"]) == 1 and out["actions"][0]["exit"] is True
    claim = phase.read_claims(tmp_path, IDENTITY)[("place", tk["approval_id"])]
    assert claim["shares"] == 8 and claim["clamped_from"] == 10
    assert claim["request"]["arguments"]["qty"] == "8"
    assert any("clamped from 10 to 8" in line for line in out["notices"])
    assert any(line.startswith("US Trend Desk EXIT SENT NVDA SELL 8") for line in out["notices"])


def test_exit_inside_the_holding_sends_the_full_size(tmp_path):
    tk = exit_ticket()
    artifact, ledger = exit_ledger(tk)
    out = plan_exits(tmp_path, artifact, ledger, {"NVDA": 10})
    claim = phase.read_claims(tmp_path, IDENTITY)[("place", tk["approval_id"])]
    assert claim["shares"] == 10 and "clamped_from" not in claim
    assert not any("clamped" in line for line in out["notices"])


@pytest.mark.parametrize("state,reason", [
    ("wrong-side", "wrong-side"),
    ("no-ledger-position", "not held"),
    ("no-broker-shares", "not held"),
    ("zero-shares", "non-positive"),
])
def test_only_bad_exit_legs_are_refused_individually(tmp_path, state, reason):
    good = exit_ticket(aid="20261120-us_open-NVDA-aaaa", ticker="NVDA", shares=5)
    bad = exit_ticket(aid="20261120-us_open-AMD-bbbb", ticker="AMD", shares=5, limit=50.0,
                      side="BUY" if state == "wrong-side" else "SELL")
    bad_shares = 0 if state == "zero-shares" else 5
    bad["shares"] = bad_shares
    positions = [{"ticker": "NVDA", "trade_id": "t-nvda", "shares": 5}]
    if state != "no-ledger-position":
        positions.append({"ticker": "AMD", "trade_id": "t-amd", "shares": 5})
    artifact = {"tickets": [good, bad]}
    ledger = {"pending_orders": [
        {"approval_id": good["approval_id"], "ticker": "NVDA", "side": "SELL", "intent": "EXIT",
         "shares": 5, "limit_price": 100.0, "session_date": SESSION, "run": "us_open",
         "trade_id": "t-nvda"},
        {"approval_id": bad["approval_id"], "ticker": "AMD", "side": bad["side"], "intent": "EXIT",
         "shares": bad_shares, "limit_price": 50.0, "session_date": SESSION, "run": "us_open",
         "trade_id": "t-amd"}],
        "positions": positions}
    held = {"NVDA": 5, "AMD": 0 if state == "no-broker-shares" else 5}
    out = plan_exits(tmp_path, artifact, ledger, held)
    assert out["halts"] == []
    assert [a["approval_id"] for a in out["actions"]] == [good["approval_id"]]
    assert [r["approval_id"] for r in out["refused"]] == [bad["approval_id"]]
    assert reason in out["refused"][0]["reason"]
    assert any(f"EXIT REFUSED AMD {bad['side']} {bad_shares}" in line for line in out["notices"])
    claims = phase.read_claims(tmp_path, IDENTITY)
    assert list(claims) == [("place", good["approval_id"])]


def test_exit_without_a_broker_holding_halts(tmp_path):
    tk = exit_ticket()
    artifact, ledger = exit_ledger(tk)
    out = plan_exits(tmp_path, artifact, ledger, None)
    assert out["actions"] == [] and "broker-confirmed holding" in out["halts"][0]
    assert phase.read_claims(tmp_path, IDENTITY) == {}


def test_entry_actions_never_carry_the_exit_flag(tmp_path):
    tk = ticket()
    out = phase.plan_actions(IDENTITY, {"tickets": [tk]}, {"pending_orders": [pending()]},
                             tmp_path, _config(), NOW)
    assert out["actions"][0]["exit"] is False
    assert out["notices"] == [] and out["refused"] == []


def test_remark_is_exact_bounded_and_unique():
    text = phase.remark(IDENTITY, "20261120-us_open-NVDA-aaaaaaaaaa")
    assert text == "US-TREND 2026-11-20:us_open 20261120-us_open-NVDA-aaaaaaaaaa"
    assert len(text.encode("utf-8")) <= 100
    assert phase.remark(IDENTITY, "b") != text
    other = {"run": "us_mid", "session_date": SESSION}
    assert phase.remark(other, "x") != phase.remark(IDENTITY, "x")


def test_claim_is_written_once_and_never_resent(tmp_path):
    tk = ticket()
    artifact = {"tickets": [tk]}
    ledger = {"pending_orders": [pending()]}
    first = phase.plan_actions(IDENTITY, artifact, ledger, tmp_path, _config(), NOW)
    assert len(first["actions"]) == 1 and not first["halts"]
    request = first["actions"][0]["request"]
    assert request["tool"] == "mcp__moomoo__sim_trade_input_order"
    assert request["arguments"]["text"] == phase.remark(IDENTITY, tk["approval_id"])
    assert request["arguments"]["acc_id"] == _config().account_id
    second = phase.plan_actions(IDENTITY, artifact, ledger, tmp_path, _config(), NOW)
    assert second["actions"] == [] and not second["halts"]
    claims = phase.read_claims(tmp_path, IDENTITY)
    assert list(claims) == [("place", tk["approval_id"])]


def test_ticket_must_match_recorded_pending_order(tmp_path):
    tk = {**ticket(), "shares": 11}
    out = phase.plan_actions(IDENTITY, {"tickets": [tk]}, {"pending_orders": [pending()]},
                             tmp_path, _config(), NOW)
    assert out["actions"] == [] and "differs" in out["halts"][0]
    assert phase.read_claims(tmp_path, IDENTITY) == {}


@pytest.mark.parametrize("doc", [
    {"ret_code": 0, "ret_msg": "ok", "data": {"order_id": "9001"}, "orders": []},
    {"ret_msg": "ok", "data": {"order_id": "9001"}},
    {"ret_code": 0, "ret_msg": "ok", "data": {"order_id": "9001", "orderId": "9001"}},
])
def test_raw_send_reply_alias_is_rejected(doc):
    with pytest.raises(MissingData, match="rewritten|lacks ret_code"):
        phase.reply_state(doc)


def test_reply_state_never_trusted_as_proof():
    ok, oid, error = phase.reply_state({"ret_code": 0, "ret_msg": "success",
                                        "data": {"order_id": 3118276}})
    assert (ok, oid, error) == (True, "3118276", None)
    ok, oid, error = phase.reply_state({"ret_code": 0, "ret_msg": "success", "data": {}})
    assert (ok, oid, error) == (True, None, None)
    ok, oid, error = phase.reply_state({"ret_code": 403, "ret_msg": "denied"})
    assert ok is False and oid is None and error == "denied"


def test_page_requires_complete_pagination():
    with pytest.raises(MissingData, match="pagination"):
        phase.parse_page({"ret_code": 0, "data": {"orders": []}}, _config().account_id)
    with pytest.raises(MissingData, match="rewritten"):
        bad = page([])
        bad["pagination"]["nextKey"] = "1"
        phase.parse_page(bad, _config().account_id)
    good = phase.parse_page(page([row()]), _config().account_id)
    assert good["has_more"] is False and len(good["rows"]) == 1


FIXTURES = Path(__file__).resolve().parent / "fixtures"
PROBE = FIXTURES / "history_probe_2026-11-23.json"
US_OPEN = FIXTURES / "history_us_open_2026-11-23.json"


def raw(name):
    return json.loads(name.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", [PROBE, US_OPEN])
def test_saved_history_replies_parse(name):
    out = phase.parse_page(raw(name), _config().account_id)
    assert out["has_more"] is False and out["next_key"] == "0"
    assert [(r["order_id"], r["side"], r["qty"], r["status"], r["symbol"]) for r in out["rows"]] == \
        [("3118411", 2, "6", 4, "GLD"), ("3118276", 1, "6", 4, "GLD")]


def test_the_two_saved_replies_differ_only_in_pagination_placement():
    top, nested = raw(PROBE), raw(US_OPEN)
    assert top.pop("pagination") == nested["data"].pop("pagination")
    assert top == nested


@pytest.mark.parametrize("mutate", [
    lambda d: d["data"].update(ret_msg=d.pop("ret_msg")),
    lambda d: d["data"].update(ret_code=d.pop("ret_code")),
    lambda d: d["data"].update(has_more=False),
    lambda d: d.update(pagination=d["data"]["pagination"]),
    lambda d: d["data"].pop("pagination"),
])
def test_nested_envelope_tolerates_nothing_else(mutate):
    doc = raw(US_OPEN)
    mutate(doc)
    with pytest.raises(MissingData, match="rewritten|pagination|lacks ret_code"):
        phase.parse_page(doc, _config().account_id)


def test_nested_rows_stay_account_and_market_checked():
    doc = raw(US_OPEN)
    doc["data"]["orders"][0]["acc_id"] = "9900002"
    with pytest.raises(MissingData, match="another account"):
        phase.parse_page(doc, _config().account_id)
    doc = raw(US_OPEN)
    doc["data"]["orders"][1]["market"] = 1
    with pytest.raises(MissingData, match="non-US"):
        phase.parse_page(doc, _config().account_id)


def test_page_rejects_other_account_and_non_us_rows():
    doc = page([row()])
    doc["data"]["orders"][0]["acc_id"] = "9900002"
    with pytest.raises(MissingData, match="another account"):
        phase.parse_page(doc, _config().account_id)
    doc = page([row(market=1)])
    with pytest.raises(MissingData, match="non-US"):
        phase.parse_page(doc, _config().account_id)


def test_positions_reply_guard():
    doc = {"ret_code": 0, "data": {"positions": []}}
    assert phase.parse_positions(doc, _config().account_id) is doc
    doc["data"]["positions"] = [{"symbol": "US.NVDA", "acc_id": "9900002"}]
    with pytest.raises(MissingData, match="another account"):
        phase.parse_positions(doc, _config().account_id)


@pytest.mark.parametrize("status,qty,cum,ok", [
    (1, 10, 0, True), (2, 10, 0, True), (3, 10, 4, True), (4, 10, 10, True),
    (5, 10, 0, True), (6, 10, 0, True), (7, 10, 4, True),
    (4, 10, 9, False), (3, 10, 0, False), (3, 10, 10, False), (5, 10, 2, False),
    (6, 10, 3, False), (7, 10, 0, False), (2, 10, 10, False),
])
def test_status_matrix(status, qty, cum, ok):
    row_ = row(status=status, qty=qty, cum=cum, avg="101.5" if cum else None)
    if ok:
        detail = phase.classify_row(row_)
        assert detail["remaining"] == qty - cum
    else:
        with pytest.raises(MissingData):
            phase.classify_row(row_)


@pytest.mark.parametrize("status,cum", [("unknown", 0), (99, 0)])
def test_unknown_status_halts(status, cum):
    with pytest.raises(MissingData, match="documented"):
        phase.classify_row(row(status=status, cum=cum))


def test_filled_all_is_terminal_with_no_cancel():
    tk = ticket()
    out = classify([row(status=4, cum=10, avg="100.5")],
                   claims={("place", tk["approval_id"]): claim_for(tk)},
                   ledger={"pending_orders": [pending()]})
    assert not out["halts"] and out["pending"] == [] and out["cancels"] == []
    detail = out["outcomes"][tk["approval_id"]]
    assert detail["terminal"] and detail["filled"] == 10


def test_partial_fill_keeps_fill_and_cancels_remainder():
    tk = ticket()
    out = classify([row(status=3, cum=4, avg="100.2")],
                   claims={("place", tk["approval_id"]): claim_for(tk)},
                   ledger={"pending_orders": [pending()]})
    assert not out["halts"]
    assert out["cancels"] == [{"approval_id": tk["approval_id"], "order_id": "9001",
                              "ticker": "NVDA", "remaining": 6, "reason": "partial"}]
    assert out["pending"] == []
    assert out["outcomes"][tk["approval_id"]]["filled"] == 4


def test_working_order_is_pending_not_halt():
    tk = ticket()
    out = classify([row(status=2, cum=0)],
                   claims={("place", tk["approval_id"]): claim_for(tk)},
                   ledger={"pending_orders": [pending()]})
    assert not out["halts"] and out["cancels"] == []
    assert out["pending"][0]["approval_id"] == tk["approval_id"]
    assert out["pending"][0]["cancel"] is None


def test_kill_flag_cancels_a_same_session_working_entry():
    tk = ticket()
    out = phase.match_and_classify(
        IDENTITY, {"pending_orders": [pending()]}, {("place", tk["approval_id"]): claim_for(tk)},
        [row(status=2, cum=0)], _config().account_id, FETCHED, cancel_working_entries=True)
    assert not out["halts"]
    assert [c["reason"] for c in out["cancels"]] == ["kill"]
    assert out["pending"] == []


def test_cancel_issued_once_and_still_working_is_pending():
    tk = ticket()
    cancel = {"kind": "cancel", "order_id": "9001", "approval_id": tk["approval_id"],
              "ticker": "NVDA", "issued_at": NOW.isoformat(), "request": {}}
    out = classify([row(status=3, cum=4, avg="100.2")],
                   claims={("place", tk["approval_id"]): claim_for(tk), ("cancel", "9001"): cancel},
                   ledger={"pending_orders": [pending()]})
    assert not out["halts"] and out["cancels"] == []
    assert out["pending"][0]["cancel"] == "working"


def test_prior_session_working_order_is_cancelled_as_stale():
    old = pending(session="2026-11-19")
    out = classify([row(status=2, cum=0, text=phase.remark({"session_date": "2026-11-19", "run": "us_open"},
                                                           old["approval_id"]))],
                   ledger={"pending_orders": [old]})
    assert not out["halts"] and out["cancels"][0]["reason"] == "stale"


def test_missing_claimed_order_halts_without_resend(tmp_path):
    tk = ticket()
    first = phase.plan_actions(IDENTITY, {"tickets": [tk]}, {"pending_orders": [pending()]},
                               tmp_path, _config(), NOW)
    assert len(first["actions"]) == 1
    out = classify([], claims={("place", tk["approval_id"]): first["actions"][0]["claim"]},
                   ledger={"pending_orders": [pending()]})
    assert out["halts"] and "no resend" in out["halts"][0]
    second = phase.plan_actions(IDENTITY, {"tickets": [tk]}, {"pending_orders": [pending()]},
                                tmp_path, _config(), NOW)
    assert second["actions"] == []


@pytest.mark.parametrize("field,value", [
    ("qty", "11"), ("side", 2), ("price", "99.0"), ("symbol", "US.AMD"),
    ("order_type", 3), ("order_trade_time_type", 2), ("ticker", "AMD"),
])
def test_altered_request_is_caught(field, value):
    tk = ticket()
    row_ = row(status=2, cum=0)
    if field == "ticker":
        row_["symbol"] = "US.AMD"
    else:
        row_[field] = value
    out = classify([row_], claims={("place", tk["approval_id"]): claim_for(tk)},
                   ledger={"pending_orders": [pending()]})
    assert out["halts"] and "differs from intent" in out["halts"][0]


def test_reply_order_id_must_match_broker_row():
    tk = ticket()
    claim = {**claim_for(tk), "reply_order_id": "1234"}
    out = classify([row(status=2, cum=0)], claims={("place", tk["approval_id"]): claim},
                   ledger={"pending_orders": [pending()]})
    assert out["halts"] and "reply order id" in out["halts"][0]


def test_order_outside_the_claim_window_halts():
    tk = ticket()
    out = classify([row(status=2, cum=0, created=NOW - timedelta(minutes=30))],
                   claims={("place", tk["approval_id"]): claim_for(tk)},
                   ledger={"pending_orders": [pending()]})
    assert out["halts"] and "create/update time" in out["halts"][0]


def test_duplicate_and_ambiguous_rows_halt():
    tk = ticket()
    claims = {("place", tk["approval_id"]): claim_for(tk)}
    out = classify([row(status=2, cum=0), row(status=2, cum=0, oid="9001")], claims=claims,
                   ledger={"pending_orders": [pending()]})
    assert any("duplicate order id" in h for h in out["halts"])
    out = classify([row(status=2, cum=0, oid="9001"), row(status=2, cum=0, oid="9002")],
                   claims=claims, ledger={"pending_orders": [pending()]})
    assert any("ambiguous" in h for h in out["halts"])


def test_unclaimed_current_run_remark_halts():
    orphan = row(aid="20261120-us_open-AMD-bbbbbbbbbb", oid="9100")
    out = classify([orphan], claims={}, ledger={"pending_orders": []})
    assert out["halts"] and "no claim" in out["halts"][0]


def test_historical_remark_from_another_run_is_not_an_orphan():
    old = row(aid="20261118-us_open-GLD-cccccccccc", oid="8000",
              text=phase.remark({"session_date": "2026-11-18", "run": "us_open"},
                                "20261118-us_open-GLD-cccccccccc"), status=4, cum=10)
    out = classify([old], claims={}, ledger={"pending_orders": []})
    assert not out["halts"]


def test_cancel_target_missing_halts():
    cancel = {"kind": "cancel", "order_id": "9001", "approval_id": "x", "ticker": "NVDA",
              "issued_at": NOW.isoformat(), "request": {}}
    out = classify([row(status=4, cum=10, oid="9002")], claims={("cancel", "9001"): cancel},
                   ledger={"pending_orders": []})
    assert any("cancel target" in h for h in out["halts"])


def test_evidence_shape_matches_completion_bundle():
    config = _config()
    account = {"account_id": config.account_id, "account_title": "t", "account_type": 2,
               "market_id": executor.US_ACCOUNT_MARKET}
    doc = phase.evidence(IDENTITY, account, config.account_id, [page([])],
                         {"ret_code": 0, "data": {"positions": []}}, FETCHED.isoformat())
    assert doc["order_pages"] == [page([])]
    assert doc["orders_query"] == {"acc_id": config.account_id, "market": executor.US_ACCOUNT_MARKET}
    assert doc["fetched_at"] == FETCHED.isoformat()


def test_order_lines_and_slack_markers_are_idempotent(tmp_path):
    tk = ticket()
    out = classify([row(status=4, cum=10, avg="100.5")],
                   claims={("place", tk["approval_id"]): claim_for(tk)},
                   ledger={"pending_orders": [pending()]})
    calls = Mock()
    first = phase.post_once(tmp_path, out, post=calls)
    second = phase.post_once(tmp_path, out, post=calls)
    assert len(first) == 2 and second == []
    assert calls.call_count == 2
    assert any(line.startswith("US Trend Desk ORDER NVDA BUY 10") for line in
               [c.args[0] for c in calls.call_args_list])


def test_pending_line_lists_working_order():
    tk = ticket()
    out = classify([row(status=2, cum=0)], claims={("place", tk["approval_id"]): claim_for(tk)},
                   ledger={"pending_orders": [pending()]})
    lines = phase.order_lines(out)
    assert any(line.startswith("US Trend Desk WORKING NVDA") for line in lines)


def test_submitted_rows_post_order_fill_and_working_lines_once(tmp_path):
    """The live us_open confirmation sees SUBMITTED rows: one partial fill and one still working."""
    nvda = ticket()
    amd = ticket(aid="20261120-us_open-AMD-bbbbbbbbbb", ticker="AMD", shares=6, limit=50.0)
    out = classify(
        [row(status="SUBMITTED", cum=4, avg="100.2"),
         row(aid=amd["approval_id"], ticker="AMD", qty=6, price="50.0", oid="9002",
             status="SUBMITTED", cum=0)],
        claims={("place", nvda["approval_id"]): claim_for(nvda),
                ("place", amd["approval_id"]): claim_for(amd)},
        ledger={"pending_orders": [pending(),
                                   pending(aid=amd["approval_id"], ticker="AMD", shares=6, limit=50.0)]})
    assert not out["halts"]
    assert [c["reason"] for c in out["cancels"]] == ["partial"]
    calls = Mock()
    phase.post_once(tmp_path, out, post=calls)
    lines = [c.args[0] for c in calls.call_args_list]
    assert len(lines) == 4
    assert lines.count("US Trend Desk ORDER NVDA BUY 10 id 9001 status SUBMITTED") == 1
    assert lines.count("US Trend Desk FILL NVDA BUY 4 @ 100.2 id 9001 status SUBMITTED") == 1
    assert lines.count("US Trend Desk ORDER AMD BUY 6 id 9002 status SUBMITTED") == 1
    assert lines.count("US Trend Desk WORKING AMD 20261120-us_open-AMD-bbbbbbbbbb "
                       "filled 0/6 id 9002 status SUBMITTED") == 1
    assert phase.post_once(tmp_path, out, post=calls) == []
    assert calls.call_count == 4
