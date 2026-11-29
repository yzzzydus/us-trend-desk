import json
from datetime import date

import pytest

from conftest import confirmed, position

import dashboard_report as dr
import equity as eqm
import post_mortem as pm
import trade_journal as tj
from desk_common import MissingData


# --- trade-journal --------------------------------------------------------------------------

def test_decision_record_has_spec_fields_exactly():
    rec = tj.decision_record(ts_sgt="t", run="us_open", ticker="XLE", action="SKIP")
    assert tuple(rec) == tj.DECISION_FIELDS and rec["order_id"] is None
    with pytest.raises(ValueError):
        tj.decision_record(action="SKIP", made_up=1)
    with pytest.raises(ValueError):
        tj.decision_record(action="BUY")


def test_logs_are_append_only(tmp_path):
    tj.append_decisions([{"ticker": "XLE", "action": "SKIP"}], tmp_path, session=date(2026, 11, 18))
    tj.append_decisions([{"ticker": "XLF", "action": "ENTER"}], tmp_path, session=date(2026, 11, 18))
    assert [d["ticker"] for d in tj.read_decisions(tmp_path)] == ["XLE", "XLF"]
    tj.append_fills([{"session_date": "2026-11-18", "ticker": "XLE", "filled_qty": 5}], tmp_path)
    tj.append_fills([{"session_date": "2026-11-18", "ticker": "XLF", "filled_qty": 7}], tmp_path)
    rows = tj.read_fills(tmp_path)
    assert [r["ticker"] for r in rows] == ["XLE", "XLF"]
    assert (tmp_path / "fills" / "2026-11-18.csv").read_text().count("ticker") == 1


def test_daily_closes_take_last_row_per_session(tmp_path):
    for d, v in (("2026-11-17", 100000), ("2026-11-17", 100500), ("2026-11-18", 101000)):
        tj.append_equity({"session_date": d, "equity": v}, tmp_path)
    closes = tj.daily_closes(tmp_path)
    assert closes == [("2026-11-17", 100500.0), ("2026-11-18", 101000.0)]
    assert tj.daily_returns_pct(closes) == [pytest.approx((101000 / 100500 - 1) * 100)]


def test_distinct_tickers_excludes_test_fire_but_not_genuine_spy(tmp_path, config):
    today = date(2026, 11, 24)
    rows = [
        {"session_date": "2026-11-18", "ticker": "SPY", "filled_qty": 1, "test_fire": True, "trade_id": "TEST-SPY"},
        {"session_date": "2026-11-18", "ticker": "SPY", "side": "SELL", "filled_qty": 1,
         "test_fire": True, "trade_id": "TEST-SPY"},
        {"session_date": "2026-11-18", "ticker": "XLE", "filled_qty": 5},
        {"session_date": "2026-11-19", "ticker": "XLE", "filled_qty": 2},
        {"session_date": "2026-11-19", "ticker": "XLF", "filled_qty": 0},
        {"session_date": "2026-11-16", "ticker": "QQQ", "filled_qty": 1},
        {"session_date": "2026-11-25", "ticker": "XLI", "filled_qty": 1},
    ]
    tj.append_fills(rows, tmp_path)
    assert tj.distinct_tickers_traded(config.strategy, tmp_path, today) == ["XLE"]
    data = dr.build(config, {"positions": []}, {}, "RUN", tmp_path,
                    {"session_date": today.isoformat(), "run": "us_open"})
    status = data["participation"]
    assert status["count"] == 1 and status["warning"] is True
    assert status["test_trade_count"] == 1 and len(status["test_trades"]) == 2
    assert all(row["ticker"] == "SPY" for row in status["test_trades"])
    tj.append_fills([{"session_date": "2026-11-20", "ticker": "SPY", "filled_qty": 1}], tmp_path)
    assert tj.distinct_tickers_traded(config.strategy, tmp_path, today) == ["SPY", "XLE"]


def test_empty_fill_journal_has_no_recorded_trades(tmp_path, config):
    status = tj.participation_status(config.strategy, tmp_path, date(2026, 11, 24), "us_open")
    assert status["count"] == 0 and status["test_trade_count"] == 0 and status["warning"] is True


def test_newly_reconciled_fills_count_before_journal_append(tmp_path, config):
    extras = [{"session_date": "2026-11-24", "ticker": ticker, "filled_qty": 1, "test_fire": False}
              for ticker in ("SPY", "XLF", "XLE")]
    status = tj.participation_status(config.strategy, tmp_path, date(2026, 11, 24), "us_open", extras)
    assert status["count"] == 3 and status["warning"] is False
    assert not (tmp_path / "fills.csv").exists()


def test_old_csv_header_refuses_append_without_corrupting_file(tmp_path):
    path = tmp_path / "fills" / "2026-11-18.csv"
    path.parent.mkdir()
    original = "session_date,ticker,filled_qty\n2026-11-18,SPY,1\n"
    path.write_text(original)
    with pytest.raises(MissingData, match="header mismatch"):
        tj.append_fills([{"session_date": "2026-11-18", "ticker": "XLE", "filled_qty": 1}], tmp_path)
    assert path.read_text() == original


def test_unclassified_fill_reports_missing(tmp_path, config):
    (tmp_path / "fills").mkdir()
    (tmp_path / "fills" / "2026-11-18.csv").write_text("session_date,ticker,filled_qty\n2026-11-18,SPY,1\n")
    status = tj.participation_status(config.strategy, tmp_path, date(2026, 11, 24), "us_open")
    assert status["count"] == "missing" and status["test_trade_count"] == "missing"


def test_dashboard_test_trade_metadata_is_escaped(tmp_path, config):
    tj.append_fills([{"session_date": "2026-11-18", "ticker": "SPY", "filled_qty": 1,
                      "test_fire": True, "trade_id": "</script><b>"}], tmp_path)
    data = dr.build(config, {"positions": []}, {}, "RUN", tmp_path,
                    {"session_date": "2026-11-24", "run": "us_open"})
    page = dr.render(data)
    assert "</script><b>" not in page and "Test trades" in page
    assert data["participation"]["count"] == 0


# --- equity: ledger while unconfirmed, broker once confirmed ---------------------------------

def test_equity_from_ledger_while_unconfirmed(config):
    c = confirmed(config, account_id="unconfirmed")
    led = {"positions": [position("XLE", shares=10, entry=100.0)], "realized_pnl": 50.0, "fees_paid": 1.98}
    out = eqm.account_equity(c, led, {"XLE": {"last_price": 110.0}}, {"acc_id": "x", "total_asset": 1, "cash": 1})
    assert out["source"] == "ledger" and out["diff"] is None
    assert out["cash"] == pytest.approx(100000 + 50 - 1.98 - 1000)
    assert out["equity"] == pytest.approx(out["cash"] + 1100)


def test_equity_from_broker_once_confirmed(config):
    c = confirmed(config)
    out = eqm.account_equity(c, {"positions": []}, {}, {"acc_id": "9999999", "total_asset": 100250.0, "cash": 90000.0})
    assert (out["source"], out["equity"], out["cash"]) == ("broker", 100250.0, 90000.0)
    assert out["diff"] == pytest.approx(250.0)


def test_confirmed_equity_needs_matching_broker_figures(config):
    c = confirmed(config)
    with pytest.raises(MissingData):
        eqm.account_equity(c, {"positions": []}, {}, None)
    with pytest.raises(MissingData):
        eqm.account_equity(c, {"positions": []}, {}, {"acc_id": "9900002", "total_asset": 1.0, "cash": 1.0})


def test_ledger_equity_missing_quote(config):
    with pytest.raises(MissingData):
        eqm.ledger_equity({"positions": [position("XLE")]}, {}, config)


# --- dashboard-report -----------------------------------------------------------------------

def test_metrics_missing_with_short_history():
    m = dr.metrics([("2026-11-17", 101000.0)], 100000.0)
    assert m["sharpe"] == "missing" and m["sortino"] == "missing" and m["return_over_maxdd"] == "missing"


def test_metrics_values():
    closes = [("d1", 101000.0), ("d2", 99990.0), ("d3", 102000.0)]
    m = dr.metrics(closes, 100000.0)
    rets = [0.01, 99990 / 101000 - 1, 102000 / 99990 - 1]
    mean = sum(rets) / 3
    sd = (sum((r - mean) ** 2 for r in rets) / 2) ** 0.5
    down = (sum(min(r, 0) ** 2 for r in rets) / 3) ** 0.5
    assert m["sharpe"] == pytest.approx(mean / sd * 252 ** 0.5)
    assert m["sortino"] == pytest.approx(mean / down * 252 ** 0.5)
    assert m["max_dd_pct"] == pytest.approx((101000 - 99990) / 101000 * 100)
    assert m["return_over_maxdd"] == pytest.approx(2.0 / m["max_dd_pct"])


def test_dashboard_self_contained_and_escaped(tmp_path, config):
    tj.append_decisions([{"ticker": "</script><b>", "action": "REJECT", "rule_fired": "limits.max_positions"}],
                        tmp_path, session=date(2026, 11, 18))
    led = {"positions": [position("XLE")], "risk_multiplier": 0.5}
    data = dr.build(config, led, {"XLE": {"last_price": 105.0}}, "RUN", tmp_path, {"ts_sgt": "t"})
    assert data["open_positions"][0]["r"] == pytest.approx(1.0)
    assert data["exposure_pct"]["cluster"]["energy_industrial"] == pytest.approx(1050 / 100000 * 100)
    assert data["rule_breaches"][0]["rule_fired"] == "limits.max_positions"
    dr.write(data, tmp_path / "dash")
    page = (tmp_path / "dash" / "index.html").read_text(encoding="utf-8")
    assert "</script><b>" not in page and "http" not in page
    assert json.loads((tmp_path / "dash" / "data.json").read_text())["control_state"] == "RUN"


# --- post-mortem ----------------------------------------------------------------------------

def trade(i, r, score, exit_type="stop", trend=1):
    return {"trade_id": f"t{i}", "ticker": "XLE", "market": "US", "pnl_net": r * 100, "r_multiple": r,
            "exit_type": exit_type, "technical_score": score,
            "components": {"trend": trend, "macd": 1, "rsi": 0, "relative_strength": 1, "volume": 1}}


def test_post_mortem_breakdowns(config):
    trades = [trade(0, 2.0, 5, "partial"), trade(1, -1.0, 4, "stop", trend=0)]
    rep = pm.breakdown(trades)
    assert rep["overall"]["trades"] == 2 and rep["overall"]["win_rate_pct"] == 50.0
    assert rep["overall"]["avg_r"] == pytest.approx(0.5) and rep["overall"]["expectancy_usd"] == pytest.approx(50.0)
    assert rep["by_exit_type"]["stop"]["avg_r"] == -1.0
    assert rep["by_component"]["trend"]["on"]["trades"] == 1 and rep["by_market"]["US"]["trades"] == 2
    assert rep["by_component"]["rsi"]["on"]["trades"] == 0 and rep["by_component"]["rsi"]["on"]["avg_r"] == "missing"


def test_post_mortem_no_change_below_sample(config):
    trades = [trade(i, -1.0, 4) for i in range(3)] + [trade(9, 2.0, 5)]
    assert pm.propose_change(pm.breakdown(trades), config) is None


def gate_doc(passes: bool) -> dict:
    entry = {"key": "entry.min_technical_score", "value": 5, "to": 5, "from": 4,
             "oos_avg_r": 0.20 if passes else -0.10,
             "oos_pnl": 500.0 if passes else -200.0,
             "baseline_oos_avg_r": 0.10, "baseline_oos_pnl": 100.0,
             "plateau_ratio": 0.80 if passes else 0.20}
    return {"editable": {"entry.min_technical_score": [entry]}}


def test_post_mortem_one_fenced_change(tmp_path, config):
    trades = [trade(i, -1.0, 4) for i in range(5)] + [trade(10 + i, 1.5, 5) for i in range(3)]
    log = tmp_path / "CHANGELOG.md"
    out = pm.run(config, {"closed_trades": trades}, "2026-11-20", tmp_path,
                 gate=gate_doc(True), changelog=log)
    ch = out["change"]
    assert ch["key"] == "entry.min_technical_score" and (ch["from"], ch["to"]) == (4, 5)
    assert ch["key"] in config.risk["coach_fence"]["editable"] and len(ch["evidence"]) == 8
    assert ch["gate"]["passed"] is True
    md = (tmp_path / "2026-11-20.md").read_text(encoding="utf-8")
    assert md.count("```yaml coach_fence") == 1
    assert "gate: pass" in md and "gate PASS" in log.read_text(encoding="utf-8")


def test_post_mortem_refuses_change_when_gate_fails(tmp_path, config):
    trades = [trade(i, -1.0, 4) for i in range(5)] + [trade(10 + i, 1.5, 5) for i in range(3)]
    log = tmp_path / "CHANGELOG.md"
    out = pm.run(config, {"closed_trades": trades}, "2026-11-20", tmp_path,
                 gate=gate_doc(False), changelog=log)
    assert out["change"] is None and out["refusal"] is not None
    assert out["refusal"]["verdict"]["passed"] is False
    text = log.read_text(encoding="utf-8")
    assert "gate FAIL" in text and "out-of-sample average R falls" in text
    md = (tmp_path / "2026-11-20.md").read_text(encoding="utf-8")
    assert md.count("```yaml coach_fence") == 0 and md.count("```yaml coach_refused") == 1


def test_post_mortem_refuses_change_without_gate_evidence(tmp_path, config):
    trades = [trade(i, -1.0, 4) for i in range(5)] + [trade(10 + i, 1.5, 5) for i in range(3)]
    log = tmp_path / "CHANGELOG.md"
    out = pm.run(config, {"closed_trades": trades}, "2026-11-20", tmp_path, gate={}, changelog=log)
    assert out["change"] is None
    assert pm.propose_change(out["report"], config, gate={}, changelog=log) is None
    assert "gate evidence has no sweep" in log.read_text(encoding="utf-8")


def test_post_mortem_empty(config):
    out = pm.run(config, {"closed_trades": []}, "2026-11-20", None)
    assert out["change"] is None and out["report"]["overall"]["win_rate_pct"] == "missing"
