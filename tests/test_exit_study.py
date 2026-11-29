import copy

import pytest

import exit_study as es


# --- grid and config copies -----------------------------------------------------------------

def test_factor_grid_is_the_requested_one():
    assert es.FACTORS["time_stop.sessions"]["values"] == [4, 6, 8, 10]
    assert es.FACTORS["time_stop.min_r"]["values"] == [0.5, 0.25, 0.0]
    assert es.FACTORS["partial.at_r"]["values"] == [2.0, 1.5, 1.0]
    assert es.FACTORS["breakeven_at_r"]["values"] == [1.0, 0.75]


def test_current_values_come_from_config(config):
    assert es.current_value(config, "time_stop.sessions") == config.strategy["exit"]["time_stop"]["sessions"]
    assert es.current_value(config, "time_stop.min_r") == config.strategy["exit"]["time_stop"]["min_r"]
    assert es.current_value(config, "partial.at_r") == config.strategy["exit"]["partial"]["at_r"]
    assert es.current_value(config, "breakeven_at_r") == config.strategy["exit"]["breakeven_at_r"]


def test_with_exits_copies_and_never_mutates_the_loaded_config(config):
    before = copy.deepcopy(config.strategy["exit"])
    variant = es.with_exits(config, {"time_stop.min_r": 0.0, "breakeven_at_r": 0.75})
    assert variant.strategy["exit"]["time_stop"]["min_r"] == 0.0
    assert variant.strategy["exit"]["breakeven_at_r"] == 0.75
    assert variant.strategy["exit"]["time_stop"]["sessions"] == before["time_stop"]["sessions"]
    assert config.strategy["exit"] == before


def test_config_before_part1_only_inserts_the_2pct_rung(config):
    before = es.config_before_part1(config)
    assert [r["trigger"] for r in before.risk["drawdown_ladder"]] == [
        "day_pnl <= -1.5%", "dd >= 2%", "dd >= 4%", "dd >= 6%"]
    assert [r["trigger"] for r in config.risk["drawdown_ladder"]] == [
        "day_pnl <= -1.5%", "dd >= 4%", "dd >= 6%"]


# --- decision rules -------------------------------------------------------------------------

def row(oos_r=0.10, oos_pnl=100.0, dd=3.0, ret=5.0):
    return {"oos_avg_r": oos_r, "oos_pnl": oos_pnl, "max_dd_pct": dd,
            "return_pct": ret, "return_dd": ret / dd}


BASE = row()


def test_no_worse_requires_all_three():
    assert all(es.no_worse(row(oos_r=0.11, oos_pnl=101.0, dd=2.9), BASE).values())
    assert es.no_worse(row(oos_r=0.09), BASE)["avg_r"] is False
    assert es.no_worse(row(oos_pnl=99.0), BASE)["pnl"] is False
    assert es.no_worse(row(dd=3.1), BASE)["dd"] is False


def test_near_miss_is_only_a_drawdown_failure_with_better_r_and_ratio():
    assert es.near_miss(row(oos_r=0.12, oos_pnl=101.0, dd=3.2, ret=5.6), BASE) is True
    assert es.near_miss(row(oos_r=0.09, oos_pnl=101.0, dd=3.2, ret=5.6), BASE) is False
    assert es.near_miss(row(oos_r=0.12, oos_pnl=99.0, dd=3.2, ret=5.6), BASE) is False
    assert es.near_miss(row(oos_r=0.12, oos_pnl=101.0, dd=3.2, ret=5.2), BASE) is False
    assert es.near_miss(row(oos_r=0.12, oos_pnl=101.0, dd=2.9), BASE) is False


def test_best_row_prefers_out_of_sample_average_r():
    series = [row(oos_r=0.05, oos_pnl=900.0), row(oos_r=0.09, oos_pnl=10.0),
              row(oos_r=0.09, oos_pnl=20.0)]
    assert es.best_row(series) is series[2]


def _pass(label, value, ratio):
    return {"label": label, "value": value, "plateau_ratio": ratio}


def test_factor_combinations_use_only_passing_values_and_one_per_factor():
    passing = {
        "partial.at_r": [_pass("partial.at_r", 1.5, 0.9), _pass("partial.at_r", 1.0, 0.8)],
        "breakeven_at_r": [_pass("breakeven_at_r", 0.75, 0.99)],
        "time_stop.sessions": [_pass("time_stop.sessions", 10, 0.7)],
    }
    combos = es.factor_combinations(passing)
    values = [c["value"] for c in combos]
    assert len(combos) == 7
    assert all(len(value) >= 2 for value in values)
    assert {"partial.at_r": 1.5, "breakeven_at_r": 0.75} in values
    assert {"partial.at_r": 1.0, "time_stop.sessions": 10} in values
    assert {"partial.at_r": 1.5, "breakeven_at_r": 0.75, "time_stop.sessions": 10} in values
    assert all(sorted(c["value"]) == sorted(c["factor_plateaus"]) for c in combos)


def test_one_passing_factor_produces_no_multi_factor_combination():
    passing = {"partial.at_r": [_pass("partial.at_r", 1.5, 0.9)]}
    assert es.factor_combinations(passing) == []


def test_row_qualifies_requires_every_changed_factor_on_a_plateau():
    base = {"oos_avg_r": 0.1, "oos_pnl": 100.0, "max_dd_pct": 3.0}
    good = {"oos_avg_r": 0.11, "oos_pnl": 101.0, "max_dd_pct": 2.9,
            "factor_plateaus": {"a": 0.9, "b": 0.8}}
    assert es.row_qualifies(good, base)
    assert not es.row_qualifies({**good, "factor_plateaus": {"a": 0.9, "b": 0.4}}, base)
    assert not es.row_qualifies({**good, "oos_avg_r": 0.09}, base)


# --- markdown -------------------------------------------------------------------------------

def synthetic_result():
    base = {"label": "current exits", "value": "current", "trades": 10, "win_rate_pct": 50.0,
            "avg_r": 0.05, "return_pct": 5.0, "max_dd_pct": 3.0, "return_dd": 5 / 3, "fees": 10.0,
            "oos_avg_r": 0.06, "oos_pnl": 100.0, "oos_trades": 4,
            "windows_with_sign": 7, "windows_with_both": 15}
    factor_row = {**{k: base[k] for k in ("trades", "win_rate_pct", "avg_r", "return_pct",
                                          "max_dd_pct", "return_dd", "fees", "oos_avg_r", "oos_pnl",
                                          "oos_trades", "windows_with_sign", "windows_with_both")},
                  "label": "time_stop.sessions", "value": 6, "plateau_ratio": 0.9}
    combo = {"label": "best combination", "value": {"time_stop.sessions": 6}, **
             {k: base[k] for k in ("trades", "win_rate_pct", "avg_r", "return_pct", "max_dd_pct",
                                   "return_dd", "fees", "oos_avg_r", "oos_pnl", "oos_trades",
                                   "windows_with_sign", "windows_with_both")},
             "factor_plateaus": {"time_stop.sessions": 0.9}}
    mc = {"seed": 1, "before": {"trades": 10, "return_pct": 5.0, "max_dd_pct": 3.0, "median": 4.0,
                                "p5": 3.0, "p95": 6.0, "worst": 8.0, "hit_4pct": 70.0, "hit_6pct": 10.0},
          "after": {"trades": 10, "return_pct": 5.0, "max_dd_pct": 3.0, "median": 4.0,
                    "p5": 3.0, "p95": 6.0, "worst": 8.0, "hit_4pct": 72.0, "hit_6pct": 11.0},
          "part_a": {"before": {"trades": 10, "return_pct": 5.0, "max_dd_pct": 3.0, "median": 4.0,
                                "p5": 3.0, "p95": 6.0, "worst": 8.0, "hit_4pct": 70.0, "hit_6pct": 10.0},
                     "after": {"trades": 10, "return_pct": 5.0, "max_dd_pct": 3.0, "median": 4.0,
                               "p5": 3.0, "p95": 6.0, "worst": 8.0, "hit_4pct": 72.0, "hit_6pct": 11.0}}}
    return {"capture": "cap", "sessions": 200, "last_closed": "2026-11-16",
            "current": {k: es.FACTORS[k]["values"][0] for k in es.FACTORS},
            "baseline": base, "series": {"time_stop.sessions": [factor_row]},
            "combination": combo, "combo_checks": {"avg_r": True, "pnl": True, "dd": True},
            "combo_spikes": [], "qualifies": True, "near_misses": [],
            "single_passes": [], "multi_factor_combinations": [], "monte_carlo": mc}


def test_render_has_sections_and_supported_verdict():
    text = es.render(synthetic_result())
    for heading in ("## Exit study", "### time_stop.sessions", "### Multi-factor combinations",
                    "### Best combination", "### Part 1 effect on the Monte Carlo",
                    "### Part A effect on the Monte Carlo", "### Verdict"):
        assert heading in text
    assert "A supported combination exists" in text
    assert "Drawdown median %" in text and "4% reached" in text


def test_render_states_no_change_and_lists_near_miss():
    res = synthetic_result()
    res["qualifies"] = False
    res["combo_checks"] = {"avg_r": True, "pnl": True, "dd": False}
    res["near_misses"] = [{"label": "time_stop.sessions", "value": 6, "oos_avg_r": 0.08,
                           "oos_pnl": 120.0, "return_pct": 6.0, "max_dd_pct": 3.4,
                           "return_dd": 6 / 3.4, "plateau_ratio": 0.9, "factor_plateaus": None}]
    text = es.render(res)
    assert "**no change supported.**" in text
    assert "Near miss" in text and "time_stop.sessions" in text
    assert "not adopted" in text
