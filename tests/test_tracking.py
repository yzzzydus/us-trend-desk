"""Tracking-site contracts: metrics, the read-only snapshot, and shadow logs.

The builder may write exactly site/snapshot.json and logs/publish/build.log; the
shadow writer may write only logs/shadow_indicators/. Nothing here touches the broker.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import shadow_indicators as shadow
import tracking_metrics as tm
import tracking_snapshot as snap
from desk_common import MissingData, ticker_group
from load_config import ROOT

NOW = datetime(2026, 11, 21, 2, 0, tzinfo=timezone.utc)  # Saturday 10:00 SGT
START = 100000.0


def business_days(count: int, end: datetime.date) -> list[str]:
    days, day = [], end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(days)


def bars(dates: list[str], close_at, volume=1_000_000) -> list[dict]:
    out = []
    for i, d in enumerate(dates):
        c = close_at(i)
        out.append({"date": d, "open": c, "high": c * 1.005, "low": c * 0.995, "close": c,
                    "volume": volume + i})
    return out


SPY_DATES = business_days(80, datetime(2026, 11, 20).date())


def write_json(path: Path, doc) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def write_csv(path: Path, header: tuple[str, ...], row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(",".join(header) + "\n" + ",".join(str(row.get(k, "")) for k in header) + "\n",
                    encoding="utf-8")


def make_root(tmp_path: Path) -> Path:
    state, logs, data, site = (tmp_path / p for p in ("state", "logs", "data", "site"))
    write_json(state / "market_data" / "bars" / "SPY.json",
               {"session_date": "2026-11-20", "bars": bars(SPY_DATES, lambda i: 700 - i * 0.5)})
    write_json(state / "market_data" / "bars" / "AAA.json",
               {"session_date": "2026-11-20", "bars": bars(SPY_DATES, lambda i: 50 + i * 0.5)})
    write_json(state / "ledger.json", {
        "positions": [{"trade_id": "T-CCC", "ticker": "CCC", "shares": 10, "initial_shares": 10,
                       "entry_price": 50.0, "entry_date": "2026-11-19", "initial_stop": 49.0, "stop": 49.0,
                       "atr": 0.5, "highest_close": 51.0, "partial_done": False, "entry_fees": 0.99,
                       "exit_fees": 0.0, "realized_pnl": 0.0, "market": "US",
                       "initial_risk_usd": 10.0, "test_fire": False}],
        "pending_orders": [{"approval_id": "A-1", "ticker": "AAA", "side": "BUY", "shares": 5,
                            "limit_price": 90.0, "session_date": "2026-11-20", "run": "us_open"}],
        "closed_trades": [], "last_exit_dates": {}, "realized_pnl": 0.0, "fees_paid": 0.0})
    write_json(state / "runs.json", [{"key": "2026-11-20:daily_review", "run": "daily_review",
                                      "session_date": "2026-11-20", "ts_sgt": "2026-11-21T09:01:25+08:00",
                                      "control_state": "RUN", "rules_fired": []}])
    write_json(state / "last_start.json", {"run": "daily_review", "session_date": "2026-11-20",
                                           "actual_sgt": "2026-11-21T09:01:25+08:00", "late": False})
    (state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
    write_json(state / "nlv.json", {"window": {"start": "2026-11-17", "end": "2026-11-28"},
                                    "sessions": [{"session_date": "2026-11-18", "nlv": 100000.0},
                                                 {"session_date": "2026-11-19", "nlv": 100000.6},
                                                 {"session_date": "2026-11-20", "nlv": 100050.0}],
                                    "sharpe": {"n": 3, "sharpe_annualised": 9.1, "method": "organisers"}})
    rows = [
        {"ticker": "AAA", "technical_score": 4, "components": {"trend": 1, "macd": 1, "rsi": 1,
                                                               "relative_strength": 1, "volume": 0},
         "action": "CANDIDATE", "rule_fired": None, "catalyst_score": 3, "catalyst_label": "HARD",
         "skeptic_vote": "BUY"},
        {"ticker": "BBB", "technical_score": 2, "components": {}, "action": "SKIP",
         "rule_fired": "entry.min_technical_score", "catalyst_score": 1, "skeptic_vote": None},
        {"ticker": "CCC", "technical_score": 3, "components": {}, "action": "SKIP",
         "rule_fired": "already_held", "catalyst_score": 1, "skeptic_vote": None},
        {"ticker": "DDD", "technical_score": 4, "components": {}, "action": "SKIP",
         "rule_fired": "missing: catalyst score", "catalyst_score": None, "skeptic_vote": None},
        {"ticker": "EEE", "technical_score": 4, "components": {}, "action": "SKIP",
         "rule_fired": "skeptic.vote", "catalyst_score": 2, "skeptic_vote": "WAIT"},
        {"ticker": "FFF", "technical_score": 4, "components": {}, "action": "SKIP",
         "rule_fired": "regime.below_both", "catalyst_score": 2, "skeptic_vote": None},
    ]
    write_json(state / "catalysts.json", {"session_date": "2026-11-19", "scores": {"CCC": {
        "score": 2, "label": "SOFT", "reason": "Product launch covered by two wires.",
        "sources": ["wire-a"], "as_of": "2026-11-19T14:00:00+08:00",
        "next_earnings_sessions": 9}}})
    write_json(state / "skeptic.json", {"session_date": "2026-11-19", "votes": {"CCC": {
        "vote": "BUY", "reason": "Trend intact above the 20-day."}}})
    write_json(state / "candidates.json", {"session_date": "2026-11-20", "run": "us_open",
                                           "calendar": {"blocked_clusters": []},
                                           "assessment": {"control_state": "RUN", "risk_multiplier": 1.0,
                                                          "entries_allowed": True, "defensive_only": True},
                                           "rows": rows})
    header = ("ts_sgt", "session_date", "run", "equity", "cash", "source", "peak_equity", "dd_pct",
              "risk_multiplier", "control_state")
    write_csv(logs / "equity" / "2026-11-19.csv", header,
              {"ts_sgt": "2026-11-20T12:14:10+08:00", "session_date": "2026-11-19", "run": "daily_review",
               "equity": 100000.0, "cash": 100000.0, "source": "broker", "peak_equity": 100000.0,
               "dd_pct": 0.0, "risk_multiplier": 1.0, "control_state": "RUN"})
    write_csv(logs / "equity" / "2026-11-20.csv", header,
              {"ts_sgt": "2026-11-21T09:01:25+08:00", "session_date": "2026-11-20", "run": "daily_review",
               "equity": 100050.0, "cash": 99050.0, "source": "broker", "peak_equity": 100050.0,
               "dd_pct": 0.0, "risk_multiplier": 1.0, "control_state": "RUN"})
    fill_header = ("ts_sgt", "session_date", "approval_id", "order_id", "trade_id", "ticker", "side",
                   "ordered_qty", "filled_qty", "fill_price", "fee_usd", "pnl_usd", "stop", "exit_type",
                   "test_fire")
    write_csv(logs / "fills" / "2026-11-19.csv", fill_header,
              {"ts_sgt": "2026-11-19T23:10:00+08:00", "session_date": "2026-11-19", "approval_id": "A-0",
               "order_id": "9001", "trade_id": "T-CCC", "ticker": "CCC", "side": "BUY", "ordered_qty": 10,
               "filled_qty": 10, "fill_price": 50.0, "fee_usd": 0.99, "stop": 49.0, "test_fire": False})
    stamp_ms = int(NOW.timestamp() * 1000)
    write_json(data / "cache" / "quotes.json", {"snapshot": "q", "quotes": {
        "AAA": {"last_price": 90.0, "update_time_ms": stamp_ms},
        "CCC": {"last_price": 51.0, "update_time_ms": stamp_ms}}})
    site.mkdir(parents=True, exist_ok=True)
    return tmp_path


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_builder_writes_only_snapshot_and_publish_log(tmp_path):
    root = make_root(tmp_path)
    before = tree(root)
    snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    after = tree(root)
    added = set(after) - set(before)
    assert added == {"site/snapshot.json", "logs/publish/build.log"}
    assert all(after[k] == v for k, v in before.items())


def test_snapshot_contents_and_no_secrets(tmp_path):
    root = make_root(tmp_path)
    doc = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    assert doc["schema"] == "desk-snapshot/3"
    assert doc["account"]["total_value"] == 100050.0
    assert doc["account"]["total_pnl_usd"] == pytest.approx(50.0)
    assert doc["account"]["day_pnl_usd"] == pytest.approx(50.0)
    assert doc["account"]["cash"] == 99050.0
    bench = doc["benchmark"]
    assert bench["status"] == "ok" and bench["points"][0] == {"date": "2026-11-17", "desk": 100.0,
                                                             "benchmark": 100.0}
    assert bench["regime"]["state"] == "below_both"
    assert bench["levels"]["leave_below_both_close_above"] == min(bench["regime"]["ma_fast"],
                                                                 bench["regime"]["ma_slow"])
    assert doc["risk"]["var_es"]["status"] == "insufficient data"
    sharpe = doc["risk"]["sharpe"]
    assert sharpe["n"] == 3 and sharpe["status"] == "insufficient data" and sharpe["min_returns"] == 10
    assert sharpe["final"] is False
    beta = doc["risk"]["beta"]
    assert beta["n"] == 2 and beta["status"] == "insufficient data"
    assert beta["min_returns"] == 5 and beta["full_returns"] == 10
    assert isinstance(beta["desk_beta"], float) and beta["desk_beta"] == beta["desk_beta"]
    statuses = {r["ticker"]: r["status"] for r in doc["watchlist"]["rows"]}
    assert statuses == {"AAA": "candidate", "BBB": "blocked", "CCC": "open", "DDD": "waiting",
                        "EEE": "waiting", "FFF": "blocked"}
    assert [o["status"] for o in doc["orders"]] == ["filled", "working"]
    by_ticker = {r["ticker"]: r for r in doc["watchlist"]["rows"]}
    aaa = by_ticker["AAA"]
    assert aaa["checks"]["status"] == "ok"
    assert aaa["checks"]["rsi"]["low"] == 50 and aaa["checks"]["rsi"]["high"] == 70
    assert aaa["checks"]["rsi"]["value"] == pytest.approx(100.0)
    assert aaa["checks"]["trend"]["close"] == pytest.approx(50 + 79 * 0.5)
    assert aaa["spark"]["n"] == 20 and len(aaa["spark"]["closes"]) == 20
    assert aaa["spark"]["to"] == "2026-11-20"
    strategy = snap.load_config().strategy
    defensive = snap.below_both_rule(strategy)[0]
    flags = [ticker_group(r["ticker"], strategy["clusters"]) == defensive
             for r in doc["watchlist"]["rows"]]
    assert flags == sorted(flags, reverse=True)  # allowed defensive names lead in a downtrend
    pos = doc["positions"][0]
    assert pos["trade_id"] == "T-CCC"
    assert pos["unrealised_usd"] == pytest.approx(10.0) and pos["r"] == pytest.approx(1.0)
    assert doc["desk"]["control_state"] == "RUN"
    assert doc["desk"]["next_run"]["run"] == "pre_market"
    assert doc["desk"]["next_run"]["session_date"] == "2026-11-23"
    assert doc["desk"]["rule_state"] == "Only defensive funds may be bought until the market recovers."
    assert doc["desk"]["verdict"] == "The market is falling. The desk is holding defensive funds."
    assert doc["desk"]["baro"]["as_of"] == "2026-11-20"
    assert 0 <= doc["desk"]["baro"]["position_pct"] <= 54
    assert doc["desk"]["risk_per_trade"] == {"base_pct": 0.5, "guard_multiplier": 1.0,
                                             "effective_pct": 0.5, "below_both_multiplier": 0.5}
    assert "missing_runs" not in doc["desk"]["last_start"]
    tonight = doc["desk"]["tonight"]
    assert [r["run"] for r in tonight] == ["pre_market", "us_open", "us_mid", "us_close", "daily_review"]
    assert tonight[0]["state"] == "next" and {r["state"] for r in tonight[1:]} == {"pending"}
    assert tonight[0]["time_sgt"] == "21:30"
    assert tonight[0]["session_date"] == "2026-11-23"
    assert tonight[0]["detail"]["status"] == "not started"
    assert tonight[0]["detail"]["rules_fired"] == []
    notes = [a["note"] for a in doc["desk"]["alerts"]]
    assert notes and all(a["source"] == "missed" for a in doc["desk"]["alerts"])
    assert any(n.startswith("No completion record:") and " on 20 Nov " in n for n in notes)
    stories = {s["id"]: s for s in doc["trade_stories"]}
    assert stories["T-CCC"]["scout"]["status"] == "ok"
    assert stories["T-CCC"]["scout"]["note"] == "Product launch covered by two wires."
    assert stories["T-CCC"]["skeptic"]["vote"] == "BUY"
    assert stories["T-CCC"]["risk"]["risk_usd"] == pytest.approx(10.0)
    assert stories["T-CCC"]["orders"][0]["order_id"] == "9001"
    text = (root / "site" / "snapshot.json").read_text(encoding="utf-8")
    for forbidden in ("9900001", "9900002", '"acc_id"', "webhook"):
        assert forbidden not in text


def test_watchlist_recomputed_when_screen_absent(tmp_path):
    root = make_root(tmp_path)
    (root / "state" / "candidates.json").unlink()
    doc = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    assert doc["watchlist"]["source"].startswith("recomputed")
    assert len(doc["watchlist"]["rows"]) == 33
    assert {r["status"] for r in doc["watchlist"]["rows"]} <= {"waiting", "blocked"}


def test_settled_overlay_updates_regime_without_touching_bars(tmp_path):
    root = make_root(tmp_path)
    cache = root / "state" / "market_data" / "bars" / "SPY.json"
    dates = business_days(80, datetime(2026, 11, 19).date())
    write_json(cache, {"session_date": "2026-11-19", "bars": bars(dates, lambda i: 700 - i * 0.5)})
    before = cache.read_bytes()
    write_json(root / "state" / "market_data" / "settled" / "SPY.json", {"bars": [
        {"date": "2026-11-20", "open": 713.56, "high": 718.29, "low": 686.75, "close": 689.81,
         "volume": 151413318.0}]})
    doc = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    baro = doc["desk"]["baro"]
    assert baro["as_of"] == "2026-11-20" and baro["close"] == pytest.approx(689.81)
    assert doc["benchmark"]["points"][-1]["date"] == "2026-11-20"
    assert doc["benchmark"]["regime"]["as_of"] == "2026-11-20"
    assert cache.read_bytes() == before  # trading bars are never rewritten for display


def test_reason_texts_name_the_regime_block_and_defensive_gap(tmp_path):
    root = make_root(tmp_path)
    rows = [
        {"ticker": "WMT", "technical_score": 4, "components": {}, "action": "SKIP",
         "rule_fired": "regime.below_both", "catalyst_score": 2, "skeptic_vote": None},
        {"ticker": "TLT", "technical_score": 3, "action": "SKIP",
         "components": {"trend": 1, "macd": 1}, "rule_fired": "entry.min_technical_score",
         "catalyst_score": 2, "skeptic_vote": None},
    ]
    write_json(root / "state" / "candidates.json", {"session_date": "2026-11-20", "run": "us_open",
                                                    "assessment": {"defensive_only": True},
                                                    "rows": rows})
    doc = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    by = {r["ticker"]: r for r in doc["watchlist"]["rows"]}
    assert by["WMT"]["reason_text"] == "Blocked: not a defensive fund in a downtrend."
    assert by["TLT"]["reason_text"] == "Defensive, allowed. Score 3 of 5, needs 4."
    assert by["TLT"]["display_status"] == "waiting"


def test_reason_texts_never_name_a_rule_code(tmp_path):
    root = make_root(tmp_path)
    rows = [
        {"ticker": "TLT", "technical_score": 4, "components": {}, "action": "SKIP",
         "rule_fired": "entry.min_catalyst_score", "catalyst_score": -1, "skeptic_vote": None},
    ]
    write_json(root / "state" / "candidates.json", {"session_date": "2026-11-20", "run": "us_open",
                                                    "assessment": {"defensive_only": True},
                                                    "rows": rows})
    doc = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    by = {r["ticker"]: r for r in doc["watchlist"]["rows"]}
    assert by["TLT"]["reason_text"] == "Blocked by the news check."
    assert not re.search(r"\b(?:entry|regime|skeptic)\.", by["TLT"]["reason_text"])


def test_waiting_chip_rule_is_defensive_plus_min_score_only(tmp_path):
    """Fixed fixture: waiting needs defensive AND entry.min_technical_score, nothing else."""
    root = make_root(tmp_path)
    rows = [
        {"ticker": "TLT", "technical_score": 3, "action": "SKIP",
         "components": {"trend": 1, "macd": 1}, "rule_fired": "entry.min_technical_score",
         "catalyst_score": 2, "skeptic_vote": None},
        {"ticker": "GLD", "technical_score": 2, "action": "SKIP", "components": {},
         "rule_fired": "regime.below_both", "catalyst_score": 2, "skeptic_vote": None},
        {"ticker": "WMT", "technical_score": 4, "action": "SKIP", "components": {},
         "rule_fired": "entry.min_technical_score", "catalyst_score": 2, "skeptic_vote": None},
    ]
    write_json(root / "state" / "candidates.json", {"session_date": "2026-11-20", "run": "us_open",
                                                    "assessment": {"defensive_only": True},
                                                    "rows": rows})
    doc = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    by = {r["ticker"]: r for r in doc["watchlist"]["rows"]}
    assert by["TLT"]["defensive"] is True and by["GLD"]["defensive"] is True
    assert by["TLT"]["display_status"] == "waiting"
    assert by["GLD"]["display_status"] == "blocked"
    assert by["WMT"]["display_status"] == "blocked"
    assert doc["watchlist"]["min_score"] == 4
    assert {t for t, r in by.items() if r["display_status"] == "waiting"} == {"TLT"}


def test_acknowledged_misses_are_hidden(tmp_path):
    root = make_root(tmp_path)
    doc = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    missed = doc["desk"]["missed_runs"]
    assert missed
    key = missed[0]
    write_json(root / "state" / "run_records" / "acknowledged.json", {"entries": [
        {"session_date": key["session_date"], "run": key["run"], "mode": key["mode"]}]})
    again = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    kept = [(m["session_date"], m["run"], m["mode"]) for m in again["desk"]["missed_runs"]]
    assert (key["session_date"], key["run"], key["mode"]) not in kept
    assert len(kept) == len(missed) - 1
    label = snap.RUN_TEXT[key["run"]]
    note = f"No completion record: {label} on {snap.day_month(key['session_date'])} ({key['mode']})."
    assert note not in [a["note"] for a in again["desk"]["alerts"]]


def test_test_trade_is_listed_apart_from_positions(tmp_path):
    root = make_root(tmp_path)
    ledger = json.loads((root / "state" / "ledger.json").read_text(encoding="utf-8"))
    ledger["closed_trades"] = [{"trade_id": "T-GLD", "ticker": "GLD", "shares": 6,
                                "entry_date": "2026-11-20", "exit_date": "2026-11-20",
                                "entry_price": 337.0, "last_exit_price": 337.1,
                                "initial_risk_usd": 83.478, "fees": 1.2,
                                "pnl_net": 0.61, "exit_type": "test_fire", "test_fire": True,
                                "technical_score": 3,
                                "components": {"trend": 1, "macd": 1, "rsi": 0,
                                               "relative_strength": 1, "volume": 0}}]
    write_json(root / "state" / "ledger.json", ledger)
    header = ("ts_sgt", "session_date", "approval_id", "order_id", "trade_id", "ticker", "side",
              "ordered_qty", "filled_qty", "fill_price", "fee_usd", "pnl_usd", "stop", "exit_type",
              "test_fire")
    write_csv(root / "logs" / "fills" / "2026-11-20-000001.csv", header,
              {"ts_sgt": "2026-11-20T22:51:00+08:00", "session_date": "2026-11-20",
               "approval_id": "A-GLD", "order_id": "3001", "trade_id": "T-GLD", "ticker": "GLD",
               "side": "BUY", "ordered_qty": 6, "filled_qty": 6, "fill_price": 337.0,
               "fee_usd": 0.6, "stop": 335.0, "test_fire": True})
    write_csv(root / "logs" / "fills" / "2026-11-20-000002.csv", header,
              {"ts_sgt": "2026-11-20T22:53:00+08:00", "session_date": "2026-11-20",
               "approval_id": "A-GLD", "order_id": "3002", "trade_id": "T-GLD", "ticker": "GLD",
               "side": "SELL", "ordered_qty": 6, "filled_qty": 6, "fill_price": 337.1,
               "fee_usd": 0.6, "pnl_usd": 1.2, "exit_type": "test_fire", "test_fire": True})
    write_json(root / "state" / "test_fire_round_trip.json", {"orders": [
        {"order_id": "3001", "text": "TEST_FIRE 20261119-supervised_test_fire-GLD-b53acda313"}]})
    doc = snap.build_and_write(root / "site", root / "state", root / "logs", root / "data", now=NOW)
    assert [p["ticker"] for p in doc["positions"]] == ["CCC"]
    assert [t["ticker"] for t in doc["desk"]["test_trades"]] == ["GLD"]
    assert doc["desk"]["test_trades"][0]["pnl_net"] == pytest.approx(0.61)
    assert doc["desk"]["test_trades"][0]["trade_id"] == "T-GLD"
    assert all(o["ticker"] != "GLD" for o in doc["orders"])
    story = {s["id"]: s for s in doc["trade_stories"]}["T-GLD"]
    assert story["test_fire"] and story["kind"] == "closed"
    assert story["signal"]["score"] == 3
    assert story["scout"]["status"] == "skipped"
    assert story["skeptic"]["status"] == "skipped"
    assert story["risk"]["risk_usd"] == pytest.approx(83.478)
    assert len(story["orders"]) == 2
    assert any(o["remark"] == "TEST_FIRE 20261119-supervised_test_fire-GLD-b53acda313"
               for o in story["orders"])
    assert story["exit"]["reason"] == "Exit rule recorded: test fire."


def test_metrics():
    assert tm.returns_pct([100.0, 110.0, 99.0]) == pytest.approx([10.0, -10.0])
    assert tm.sharpe([1.0], 252)["status"] == "insufficient data"
    flat = tm.sharpe([1.0, 2.0], 252)
    assert flat["status"] == "ok" and flat["sharpe_annualised"] > 0
    assert flat["sharpe_daily"] == pytest.approx(flat["sharpe_annualised"] / 252 ** 0.5)
    assert tm.sortino([1.0, 2.0], 252)["status"] == "insufficient data"
    assert tm.max_drawdown([100.0, 120.0, 90.0, 110.0]) == pytest.approx(25.0)
    assert tm.calmar(10.0, 5.0) == pytest.approx(2.0)
    assert tm.calmar(0.0, 0.0) == "missing"
    rets = [float(-i) for i in range(1, 21)]
    loss = tm.var_es(rets, 0.95, 20)
    assert loss["var_1d_pct"] == pytest.approx(20.0) and loss["es_1d_pct"] == pytest.approx(20.0)
    assert tm.var_es(rets, 0.95, 21)["status"] == "insufficient data"
    psr = tm.probabilistic_sharpe([2.0, -1.0] * 20, 252)
    assert psr["status"] == "ok" and 0.9 < psr["psr_vs_zero"] <= 1.0

    aligned = tm.beta_split([1.0, 2.0, 3.0], [2.0, 4.0, 6.0])
    assert aligned["status"] == "ok" and aligned["desk_beta"] == pytest.approx(0.5)
    assert aligned["market_sum_pct"] == pytest.approx(6.0)
    assert aligned["residual_sum_pct"] == pytest.approx(0.0)
    assert tm.beta_split([1.0, 2.0], [0.0, 0.0])["status"] == "insufficient data"
    assert tm.beta_split([1.0], [1.0])["status"] == "insufficient data"
    with pytest.raises(ValueError):
        tm.beta_split([1.0], [1.0, 2.0])


def test_sharpe_and_beta_gates_open_from_config(tmp_path):
    tracking = snap.load_tracking()
    sessions = [{"session_date": "2026-11-24", "nlv": 100000.0},
                {"session_date": "2026-11-25", "nlv": 100100.0},
                {"session_date": "2026-11-26", "nlv": 100050.0}]
    doc = {"window": {"start": "2026-11-17", "end": "2026-11-28"}, "sessions": sessions,
           "sharpe": {"n": 3, "sharpe_daily": 0.5, "sharpe_annualised": 7.9, "method": "organisers"}}
    write_json(tmp_path / "nlv.json", doc)
    acc = {"max_dd_pct": 0.0, "total_pnl_pct": 0.05}
    gated = snap._risk(tracking, tmp_path, acc, spy_bars=[], final_day="2026-11-27")
    assert gated["sharpe"]["final"] is False and gated["sharpe"]["status"] == "insufficient data"
    sessions.append({"session_date": "2026-11-27", "nlv": 100120.0,
                     "after_close": True, "status": "broker_close"})
    write_json(tmp_path / "nlv.json", doc)
    opened = snap._risk(tracking, tmp_path, acc, spy_bars=[], final_day="2026-11-27")
    assert opened["sharpe"]["final"] is True and opened["sharpe"]["status"] == "ok"
    assert opened["sharpe"]["sharpe_annualised"] == pytest.approx(7.9)
    assert opened["sharpe"]["sharpe_daily"] == pytest.approx(0.5)


def test_shadow_writes_only_its_own_file(tmp_path):
    root = make_root(tmp_path)
    out = root / "logs" / "shadow_indicators"
    before = tree(root)
    params = snap.load_tracking()["shadow"]
    spy_bars = bars(SPY_DATES, lambda i: 700 - i * 0.5)
    aaa = shadow.ticker_row(bars(SPY_DATES, lambda i: 50 + i * 0.5), spy_bars, params, False)
    assert aaa["adx"] == pytest.approx(100.0)
    assert aaa["rsi"] == pytest.approx(100.0)
    assert aaa["rs"]["excess_20"] > 0 and aaa["obv"]["change_20"] > 0
    assert 0.8 < aaa["bollinger"]["pct_b"] < 1.0  # uptrend sits near the upper band
    path = shadow.write_report(root / "state", "2026-11-20", out_dir=out, now=NOW)
    added = set(tree(root)) - set(before)
    assert added == {"logs/shadow_indicators/2026-11-20.json"}
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert len(doc["tickers"]) == 33
    assert doc["tickers"]["SPY"]["rs"]["excess_20"] == 0.0  # benchmark row is relative to itself


def test_publish_artifacts_is_fail_open(monkeypatch):
    import automation_run
    import desk_common

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(snap, "build_and_write", boom)
    lines = []
    monkeypatch.setattr(desk_common, "append_text", lambda path, text: lines.append(text))
    automation_run.publish_artifacts(datetime(2026, 11, 20).date(), "us_open")  # must not raise
    assert lines and "FAILED us_open 2026-11-20" in lines[0]


def test_publish_artifacts_writes_inside_the_runtime_root(monkeypatch, tmp_path):
    import automation_run
    import desk_common

    runtime = tmp_path / "runtime"
    for name, value in (("RUNTIME_ROOT", runtime), ("STATE_DIR", runtime / "state"),
                        ("LOGS_DIR", runtime / "logs"), ("DATA_DIR", runtime / "data")):
        monkeypatch.setattr(desk_common, name, value)
    automation_run.publish_artifacts(datetime(2026, 11, 20).date(), "us_open")
    assert (runtime / "site" / "snapshot.json").exists()
    assert (runtime / "logs" / "shadow_indicators" / "2026-11-20.json").exists()
    assert (runtime / "logs" / "publish" / "build.log").exists()


def test_stage_site_copies_only_public_files_and_refuses_leaks(tmp_path):
    import stage_site
    from desk_common import MissingData

    site = tmp_path / "site"
    site.mkdir()
    for name in stage_site.FILES:
        path = site / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"schema": "desk-snapshot/3"}' if name == "snapshot.json" else "x",
                        encoding="utf-8")
    dist = stage_site.stage(site)
    staged = sorted(p.relative_to(dist).as_posix() for p in dist.rglob("*") if p.is_file())
    assert staged == sorted(stage_site.FILES)
    (site / "snapshot.json").write_text('{"x": "https://hooks.example/webhook"}', encoding="utf-8")
    with pytest.raises(MissingData, match="secret-looking"):
        stage_site.stage(site)


def test_snapshot_refuses_private_keys_and_the_account_number():
    config = SimpleNamespace(strategy={"accounts": {"competition_account_id": "987654"}})
    with pytest.raises(MissingData, match="private key"):
        snap._assert_public({"desk": {"acc_id": "x"}}, config)
    with pytest.raises(MissingData, match="account number"):
        snap._assert_public({"note": "account 987654"}, config)
    snap._assert_public({"note": "account 123456"}, config)


def _check_params():
    return SimpleNamespace(ema_fast=20, ema_slow=50, rsi_lo=50.0, rsi_hi=70.0,
                           rs_benchmark="SPY", rs_len=20, vol_len=20)


def _check_sig(**overrides):
    base = {"as_of": "2026-11-27", "close": 82.0, "ema_fast": 80.0, "ema_slow": 79.0,
            "macd_hist": 0.5, "macd_hist_prev": 0.2, "rsi": 60.0, "ret": 1.0, "bench_ret": -2.0,
            "volume": 2_000_000, "avg_volume": 1_500_000, "score": 5,
            "components": {"trend": 1, "macd": 1, "rsi": 1, "relative_strength": 1, "volume": 1}}
    base.update(overrides)
    return base


def test_check_text_states_each_rule_on_a_pass():
    checks = snap._checks(_check_sig(), _check_params())
    assert checks["status"] == "ok"
    assert checks["trend"]["text"] == (
        "Close 82.00, EMA20 80.00, EMA50 79.00. "
        "Close is above EMA20 and EMA20 is above EMA50.")
    assert checks["macd"]["text"] == (
        "MACD histogram 0.500, prior bar 0.200. Histogram is above 0 and above the prior bar.")
    assert checks["rsi"]["text"] == "RSI 60.00. In the 50 to 70 band, inclusive."
    assert checks["relative_strength"]["text"] == (
        "20-day return +1.00% vs SPY -2.00%. Above SPY's 20-day return.")
    assert checks["volume"]["text"] == (
        "Last volume 2.0M vs 20-day average 1.5M. Last volume is above the 20-day average.")


def test_trend_text_names_ema20_below_ema50():
    sig = _check_sig(close=81.49, ema_fast=80.75, ema_slow=80.77,
                     components={"trend": 0, "macd": 1, "rsi": 1,
                                 "relative_strength": 1, "volume": 1})
    check = snap._checks(sig, _check_params())["trend"]
    assert check["pass"] is False
    assert check["text"] == (
        "Close 81.49, EMA20 80.75, EMA50 80.77. "
        "Needs close above EMA20 and EMA20 above EMA50 (EMA20 is below EMA50).")


def test_trend_text_names_close_below_ema20():
    sig = _check_sig(close=79.0, ema_fast=80.0, ema_slow=78.0,
                     components={"trend": 0, "macd": 1, "rsi": 1,
                                 "relative_strength": 1, "volume": 1})
    check = snap._checks(sig, _check_params())["trend"]
    assert check["pass"] is False
    assert check["text"] == (
        "Close 79.00, EMA20 80.00, EMA50 78.00. "
        "Needs close above EMA20 and EMA20 above EMA50 (close is below EMA20).")


def test_check_text_names_the_missing_parts_for_the_other_rules():
    sig = _check_sig(macd_hist=-0.1, macd_hist_prev=-0.2, rsi=71.0, ret=-3.0, volume=1_000_000,
                     components={"trend": 1, "macd": 0, "rsi": 0,
                                 "relative_strength": 0, "volume": 0})
    checks = snap._checks(sig, _check_params())
    assert checks["macd"]["text"].endswith(
        "Needs above 0 and above the prior bar (histogram is not above 0).")
    assert checks["rsi"]["text"].endswith("Needs 50 to 70 inclusive (RSI is above 70).")
    assert checks["relative_strength"]["text"].endswith(
        "Needs to be above SPY's 20-day return (SPY's is higher).")
    assert checks["volume"]["text"].endswith(
        "Needs last volume above the 20-day average (last volume is below the average).")


def test_site_bundle_is_static_and_read_only():
    site = ROOT / "site"
    index = (site / "index.html").read_text(encoding="utf-8")
    app = (site / "app.js").read_text(encoding="utf-8")
    text = index + app
    for forbidden in ("<form", "onclick", "sim_trade", "acc_id", "webhook"):
        assert forbidden not in text
    assert "https://" not in text
    urls = set(re.findall(r"http://[^\"'\s)]+", text))
    assert urls <= {"http://www.w3.org/2000/svg"}  # SVG namespace only, never a request
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                 "eval(", "new Function"):
        assert sink not in app
    assert 'fetch("snapshot.json"' in text and "no-store" in text and "noindex" in text
    assert "prefers-color-scheme" in (site / "style.css").read_text(encoding="utf-8")
    manifest = json.loads((site / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["display"] == "standalone" and manifest["start_url"] == "./"
    for icon in manifest["icons"]:
        assert (site / icon["src"]).is_file()
    for name in ("fonts/dm-sans.woff2", "fonts/source-serif-4-roman.woff2",
                 "fonts/ibm-plex-mono-400.woff2", "fonts/ibm-plex-mono-500.woff2",
                 "fonts/OFL-DM-Sans.txt", "fonts/OFL-Source-Serif-4.txt",
                 "fonts/OFL-IBM-Plex-Mono.txt",
                 "assets/moomoo-logo.svg", "assets/qoder-logo.png"):
        assert (site / name).is_file() and (site / name).stat().st_size > 0
    assert '"Beta to SPY"' in app and '"Own edge (residual)"' in app
    css = (site / "style.css").read_text(encoding="utf-8")
    assert ".wlchip.waiting" in css
    waiting_css = css[css.index(".wlchip.waiting"):css.index(".wlchip.blocked")]
    assert "var(--green)" not in waiting_css and "rgba(255, 255, 255, .22)" in waiting_css
    assert '"No drawdown yet"' in app and '["Calmar", isNum(r.calmar)' in app
    assert 'r.display_status' in app and 'data-filter="waiting"' in index
    assert "function plainReason" in app and "function plainRule" in app
    assert "plainReason(r)" in app and "plainRule(rule)" in app
    assert '"entry.min_catalyst_score": "blocked by the news check"' in app


def test_site_motion_is_local_brief_and_respects_reduced_motion():
    site = ROOT / "site"
    app = (site / "app.js").read_text(encoding="utf-8")
    css = (site / "style.css").read_text(encoding="utf-8")
    assert 'matchMedia("(prefers-reduced-motion: reduce)")' in app
    assert "prefers-reduced-motion: reduce" in css
    assert "requestAnimationFrame" in app and "getTotalLength" not in app
    assert "flash-up" in css and "flash-down" in css
    assert ".fold" in css and "fold-inner" in app
    assert "countdown" in app and "ring-fill" in app
    assert "showSkeleton" in app and 'class="sk' not in app

    for value in re.findall(r"animation:\s*([^;]+);", css):
        if "statusPulse" in value:
            assert value.strip().endswith("infinite")
            continue
        assert "infinite" not in value
        for amount, unit in re.findall(r"(\d*\.?\d+)(ms|s)\b", value):
            seconds = float(amount) / (1000 if unit == "ms" else 1)
            assert seconds <= 1, value
    for value in re.findall(r"transition:\s*([^;]+);", css):
        for amount, unit in re.findall(r"(\d*\.?\d+)(ms|s)\b", value):
            seconds = float(amount) / (1000 if unit == "ms" else 1)
            assert seconds <= 1, value
    assert css.count("infinite") == 1  # only the status dot loops


def _chrome() -> str | None:
    for name in ("chrome", "google-chrome", "chromium"):
        found = shutil.which(name)
        if found:
            return found
    for path in (r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                 r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                 "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"):
        if Path(path).is_file():
            return path
    return None


def test_snapshot_strings_render_as_plain_text(tmp_path):
    """A snapshot carrying markup must appear as text: app.js may never parse it as HTML."""
    chrome = _chrome()
    if chrome is None:
        pytest.skip("headless Chrome not available")
    root = make_root(tmp_path)
    doc = snap.build(root / "state", root / "logs", root / "data", now=NOW)
    payload = '<script>window.__pwned=1</script><img src=x onerror="window.__pwned=2">'
    doc["desk"]["verdict"] = payload
    doc["watchlist"]["rows"][0]["reason_text"] = payload
    doc["desk"]["alerts"].insert(0, {"source": "test", "ts_sgt": "2026-11-21T10:00:00+08:00",
                                     "note": payload})
    page = tmp_path / "page"
    page.mkdir()
    for name in ("index.html", "app.js", "style.css"):
        (page / name).write_bytes((ROOT / "site" / name).read_bytes())
    write_json(page / "snapshot.json", doc)

    handler = partial(SimpleHTTPRequestHandler, directory=str(page))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        proc = subprocess.run(
            [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
             f"--user-data-dir={tmp_path / 'chrome-profile'}", "--virtual-time-budget=5000",
             "--dump-dom", f"http://127.0.0.1:{server.server_port}/index.html"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    finally:
        server.shutdown()
        server.server_close()
    if proc.returncode != 0:
        pytest.skip("headless Chrome failed: " + proc.stderr[-300:])
    html = proc.stdout
    assert "&lt;script&gt;window.__pwned=1&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=" in html
    assert "<script>window.__pwned" not in html
    assert "<img src=x" not in html.lower()


def test_no_decision_module_reads_shadow_logs():
    allowed = {"shadow_indicators.py", "automation_run.py", "run_lifecycle.py"}
    for path in (ROOT / "scripts").glob("*.py"):
        if path.name in allowed:
            continue
        assert "shadow_indicators" not in path.read_text(encoding="utf-8"), f"{path.name} imports shadow"
