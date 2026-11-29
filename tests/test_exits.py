from datetime import date, timedelta

import pytest

from conftest import position
from desk_common import sessions_between

import exits

TODAY = date(2026, 11, 18)


def plan(config, positions, last, *, bars=None, catalysts=None, regime="above_both", flatten=False, override=None):
    quotes = {p["ticker"]: {"last_price": last} for p in positions}
    return exits.plan_exits(positions, quotes, {}, bars or {}, catalysts, regime, config.strategy, TODAY,
                            flatten=flatten, stop_atr_override=override)


def test_synthetic_stop_hit(config):
    props, _ = plan(config, [position("XLE")], 94.0)
    assert props[0]["exit_type"] == "stop" and props[0]["shares"] == 10 and props[0]["trade_id"] == "T-XLE"


def test_exit_limit_is_marketable(config):
    props, _ = plan(config, [position("XLE")], 94.0)
    assert props[0]["limit_price"] == exits.exit_limit(94.0, config.strategy) < 94.0


def test_breakeven_at_1r(config):
    props, updated = plan(config, [position("XLE")], 105.5)
    assert updated[0]["stop"] == 100.0 and props == []


def test_trailing_stop_and_partial_at_2r(config):
    bars = {"XLE": [{"date": "2026-11-17", "close": 120.0}]}
    props, updated = plan(config, [position("XLE")], 116.0, bars=bars)
    assert updated[0]["stop"] == 115.0 and updated[0]["highest_close"] == 120.0
    assert props[0]["exit_type"] == "partial" and props[0]["shares"] == 5


def test_partial_only_once(config):
    props, _ = plan(config, [position("XLE", partial_done=True)], 111.0)
    assert props == []


def test_stop_never_lowers(config):
    props, updated = plan(config, [position("XLE", stop=99.0)], 96.0)
    assert updated[0]["stop"] == 99.0 and props[0]["exit_type"] == "stop"


def test_a_raised_trailing_stop_is_not_compared_with_the_close_that_raised_it(config):
    bars = {"XLE": [{"date": "2026-11-18", "close": 118.0}]}
    props, updated = plan(config, [position("XLE")], 99.5, bars=bars)
    assert props == [] and updated[0]["stop"] == 113.0


def test_time_stop(config):
    sessions = config.strategy["exit"]["time_stop"]["sessions"]
    entry = TODAY - timedelta(days=1)
    while sessions_between(entry, TODAY, config.strategy) < sessions:
        entry -= timedelta(days=1)
    props, _ = plan(config, [position("XLE", entry_date=entry.isoformat())], 100.5)
    assert props[0]["exit_type"] == "time_stop"


def test_regime_off_exits_non_defensive_only(config):
    props, _ = plan(config, [position("XLE"), position("GLD")], 101.0, regime="below_both")
    assert [(p["ticker"], p["exit_type"]) for p in props] == [("XLE", "regime_off")]


def test_negative_catalyst_exit(config):
    props, _ = plan(config, [position("XLE")], 101.0, catalysts={"XLE": {"score": -1}})
    assert props[0]["exit_type"] == "negative_catalyst"


def test_flatten_sells_everything(config):
    props, _ = plan(config, [position("XLE"), position("GLD", shares=7)], 101.0, flatten=True)
    assert [(p["ticker"], p["shares"], p["exit_type"]) for p in props] == [("XLE", 10, "flatten_all"),
                                                                          ("GLD", 7, "flatten_all")]


def test_ladder_tightens_stop_to_1_atr(config):
    _, updated = plan(config, [position("XLE")], 104.0, override=1.0)
    assert updated[0]["stop"] == pytest.approx(101.5)


def test_missing_quote_no_order(config):
    props, updated = exits.plan_exits([position("XLE")], {}, {}, {}, None, "above_both", config.strategy, TODAY,
                                      flatten=True, stop_atr_override=None)
    assert props == [] and updated[0]["note"] == "missing: quote"
