import pytest

import coach_gate as cg
import robustness as rb

# --- Monte Carlo ----------------------------------------------------------------------------

def test_monte_carlo_is_seeded_and_bounded():
    a = rb.monte_carlo([10.0, -5.0, 2.0, -1.0], 100.0, runs=50, seed=7)
    b = rb.monte_carlo([10.0, -5.0, 2.0, -1.0], 100.0, runs=50, seed=7)
    assert a == b and a["trades"] == 4 and a["runs"] == 50
    assert a["dd_pct"]["worst"] >= a["dd_pct"]["median"] >= 0
    assert a["return_pct"]["worst"] <= a["return_pct"]["median"] <= a["return_pct"]["p95"]
    assert set(a["ladder_hit_pct"]) == {"4%", "6%"}


def test_monte_carlo_return_is_order_invariant():
    res = rb.monte_carlo([3.0, -2.0, 5.0], 100.0, runs=20, seed=1)
    expected = (sum([3.0, -2.0, 5.0]) / 100.0) * 100
    assert res["return_pct"]["median"] == pytest.approx(expected)
    assert res["return_pct"]["p5"] == pytest.approx(expected)


def test_monte_carlo_ladder_hit_rates_are_fractions():
    res = rb.monte_carlo([-5.0, 10.0, 10.0, 10.0], 100.0, runs=400, seed=3)
    hits = res["ladder_hit_pct"]
    assert 0 < hits["4%"] < 100
    assert hits["6%"] == 0.0


# --- walk-forward ---------------------------------------------------------------------------

def test_windows_roll_forward_by_test_size():
    dates = [f"2026-{1 + i // 28}-{1 + i % 28:02d}" for i in range(300)]
    wins = rb.windows(dates, train=120, test=40)
    assert len(wins) == 4
    assert [w["train"][0] for w in wins] == [dates[0], dates[40], dates[80], dates[120]]
    assert wins[0]["test"][0] == dates[120] and wins[0]["test"][-1] == dates[159]
    covered = [d for w in wins for d in w["test"]]
    assert len(covered) == len(set(covered)) == 160


def test_walk_forward_reports_sign_per_window():
    dates = [f"d{i:03d}" for i in range(200)]
    trades = [{"trade_id": f"t{i}", "entry_date": dates[i], "pnl_net": 10.0 if i % 2 else -5.0,
               "r_multiple": 0.5} for i in range(200)]
    wf = rb.walk_forward(trades, dates, 1000.0, train=120, test=40)
    assert wf["windows"] and wf["oos"]["trades"] > 0
    assert all(w["sign_holds"] is True for w in wf["windows"])
    assert wf["windows_with_sign"] == wf["windows_with_both"]


# --- sensitivity grid -----------------------------------------------------------------------

def test_sweep_values_come_from_schema_bounds(config):
    sweeps = rb.sweep_values(config)
    assert sweeps["entry.min_technical_score"] == [3, 4, 5]
    assert sweeps["exit.stop_atr_multiple"][0] == 1.5 and sweeps["exit.stop_atr_multiple"][-1] == 3.0
    assert len(sweeps["exit.stop_atr_multiple"]) == 7
    assert sweeps["per_trade.risk_pct"][0] == 0.25 and sweeps["per_trade.risk_pct"][-1] == 0.75
    assert len(sweeps["per_trade.risk_pct"]) == 11
    for key, values in sweeps.items():
        assert rb.current_value(config, key) in values


def test_with_param_never_mutates_the_loaded_config(config):
    before = (config.strategy["exit"]["stop_atr_multiple"], config.risk["per_trade"]["risk_pct"])
    variant = rb.with_param(config, "per_trade.risk_pct", 0.75)
    assert variant.risk["per_trade"]["risk_pct"] == 0.75
    assert variant.strategy["exit"]["stop_atr_multiple"] == before[0]
    assert (config.strategy["exit"]["stop_atr_multiple"], config.risk["per_trade"]["risk_pct"]) == before
    other = rb.with_param(config, "exit.stop_atr_multiple", 3.0)
    assert other.strategy["exit"]["stop_atr_multiple"] == 3.0


# --- plateau --------------------------------------------------------------------------------

def series_row(value, avg_r, trades=5):
    return {"value": value, "oos": {"avg_r": avg_r, "trades": trades, "win_rate_pct": 50.0, "pnl": 1.0}}


def test_plateau_ratio_flat_series_is_one():
    series = [series_row(1, 0.20), series_row(2, 0.20), series_row(3, 0.20)]
    assert rb.plateau_ratio(series, 2) == pytest.approx(1.0)


def test_plateau_ratio_only_looks_at_adjacent_values():
    series = [series_row(1, 0.10), series_row(2, 0.20), series_row(3, 0.10), series_row(4, 0.10)]
    assert rb.plateau_ratio(series, 1) == pytest.approx(0.5)
    assert rb.plateau_ratio(series, 3) == pytest.approx(0.5)


def test_plateau_ratio_isolated_peak_is_a_spike():
    series = [series_row(1, 0.02), series_row(2, 0.20), series_row(3, 0.02)]
    assert rb.plateau_ratio(series, 2) == pytest.approx(0.1)


def test_plateau_ratio_sign_flip_is_zero():
    series = [series_row(1, -0.10), series_row(2, 0.20), series_row(3, 0.30)]
    assert rb.plateau_ratio(series, 2) == 0.0


def test_plateau_ratio_missing_neighbour_trades_is_zero():
    series = [series_row(1, 0.20), series_row(2, 0.2, trades=0), series_row(3, 0.20)]
    assert rb.plateau_ratio(series, 2) == 0.0


# --- odds check -----------------------------------------------------------------------------

def test_odds_reaches_target_when_returns_are_fast():
    res = rb.odds_check([5.0] * 30, entry=100.0, stop=95.0, target_r=2.0, horizon=4, runs=100)
    assert res["p_target_first_pct"] == 100.0 and res["p_stop_first_pct"] == 0.0


def test_odds_stops_out_when_returns_are_slow():
    res = rb.odds_check([1.0] * 30, entry=100.0, stop=95.0, target_r=2.0, horizon=4, runs=100)
    assert res["p_neither_pct"] == 100.0
    assert res["target_pct"] == pytest.approx(10.0) and res["risk_pct"] == pytest.approx(5.0)


def test_odds_hits_stop_first_on_heavy_losses():
    res = rb.odds_check([-10.0] * 10, entry=100.0, stop=95.0, target_r=2.0, horizon=4, runs=100)
    assert res["p_stop_first_pct"] == 100.0


def test_odds_rejects_a_stop_above_entry():
    assert "error" in rb.odds_check([1.0], entry=100.0, stop=101.0, target_r=2.0)


# --- coach gate -----------------------------------------------------------------------------

def evidence(**over):
    base = {"key": "entry.min_technical_score", "from": 4, "to": 5, "value": 5,
            "oos_avg_r": 0.20, "oos_pnl": 500.0, "baseline_oos_avg_r": 0.10,
            "baseline_oos_pnl": 100.0, "max_dd_pct": 3.40, "baseline_max_dd_pct": 3.62,
            "plateau_ratio": 0.80}
    return {**base, **over}


def test_gate_passes_on_better_oos_and_plateau():
    assert cg.evaluate(evidence())["passed"] is True


def test_gate_fails_on_worse_out_of_sample():
    v = cg.evaluate(evidence(oos_avg_r=-0.10))
    assert v["passed"] is False and "out-of-sample average R falls" in v["reasons"][0]
    assert cg.evaluate(evidence(oos_pnl=-1.0))["passed"] is False


def test_gate_fails_on_added_drawdown():
    v = cg.evaluate(evidence(max_dd_pct=3.80))
    assert v["passed"] is False and any("max drawdown rises" in r for r in v["reasons"])


def test_gate_fails_on_narrow_spike():
    v = cg.evaluate(evidence(plateau_ratio=0.20))
    assert v["passed"] is False and any("narrow spike" in r for r in v["reasons"])


def test_gate_fails_closed_without_evidence(tmp_path):
    log = tmp_path / "CHANGELOG.md"
    verdict = cg.record({"key": "entry.min_technical_score", "from": 4, "to": 5}, {}, changelog=log, day="2026-11-20")
    assert verdict["passed"] is False
    assert "gate evidence has no sweep" in verdict["reasons"][0]
    assert "gate FAIL" in log.read_text(encoding="utf-8")


def test_gate_fails_closed_when_value_was_never_tested(tmp_path):
    log = tmp_path / "CHANGELOG.md"
    gate = {"editable": {"entry.min_technical_score": [evidence()]}}
    verdict = cg.record({"key": "entry.min_technical_score", "from": 3, "to": 4}, gate, changelog=log, day="2026-11-20")
    assert verdict["passed"] is False and "no run for" in verdict["reasons"][0]


def test_gate_record_appends_and_preserves_history(tmp_path):
    log = tmp_path / "CHANGELOG.md"
    log.write_text("# CHANGELOG\n\nold entry\n", encoding="utf-8")
    gate = {"editable": {"entry.min_technical_score": [evidence()]}}
    cg.record({"key": "entry.min_technical_score", "from": 4, "to": 5}, gate, changelog=log, day="2026-11-20")
    text = log.read_text(encoding="utf-8")
    assert text.startswith("# CHANGELOG") and "old entry" in text and "gate PASS" in text


# --- drawdown ladder ------------------------------------------------------------------------

def test_ladder_report_counts_each_configured_rung(config):
    trigger = config.risk["drawdown_ladder"][1]["trigger"]
    base = {"risk_fired": {f"drawdown_ladder[1]:{trigger}": 7}}
    lad = rb.ladder_report(base, config)
    assert [r["index"] for r in lad["rungs"]] == list(range(len(config.risk["drawdown_ladder"])))
    assert lad["rungs"][1]["sessions"] == 7
    assert lad["rungs"][0]["sessions"] == 0
