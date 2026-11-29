"""One test (at least) per rule in config/risk.yaml."""

from datetime import date
from decimal import Decimal

import pytest

from conftest import buy, ctx, position, quote, sell

import risk_guard as rg

EQUITY = 100000.0


def ledger(*positions, **kw):
    return {"positions": list(positions), "peak_equity": 100000.0, **kw}


def guard(phase="normal", remaining=0, armed=True, last="2026-11-17"):
    return {"drawdown_guard": {"phase": phase, "cooldown_remaining": remaining,
                               "armed": armed, "last_session": last}}


def one(config, prop, led=None, equity=EQUITY, **ctx_kw):
    _, verdicts = rg.evaluate([prop], led or ledger(), equity, config, ctx(config, **ctx_kw))
    return verdicts[0]


# --- per_trade / runtime --------------------------------------------------------------------

def test_sizing_formula(config):
    assert rg.size_entry(100000, 2.0, 1.0, 1.0, 2.0, config) == 125
    assert rg.size_entry(100000, 2.0, 0.5, 1.0, 2.0, config) == 62
    assert rg.size_entry(100000, 0.0, 1.0, 1.0, 2.0, config) == 0


@pytest.mark.parametrize("price", [0.01, 100.0, 500.0, 500.01, 732.44, 2000.0, 2000.01])
def test_minimum_order_shares_is_smallest_whole_quantity(config, price):
    shares = rg.minimum_order_shares(price, config)
    minimum = Decimal(str(config.risk["limits"]["min_order_notional_usd"]))
    value = Decimal(str(price))
    assert isinstance(shares, int) and shares > 0
    assert shares * value >= minimum
    assert (shares - 1) * value < minimum


@pytest.mark.parametrize("price", [None, True, 0, -1.0, float("nan"), float("inf"), "missing"])
def test_minimum_order_shares_refuses_missing_or_invalid_quote(config, price):
    with pytest.raises(ValueError, match="missing:"):
        rg.minimum_order_shares(price, config)


@pytest.mark.parametrize("price", [100.0, 500.01, 732.44, 2000.01])
def test_minimum_quantity_survives_configured_half_size(config, price):
    from math import floor

    _, half = rg.below_both_rule(config.strategy)
    requested = rg.minimum_order_shares(price, config, remaining_multiplier=half)
    final = rg.minimum_order_shares(price, config)
    assert floor(requested * half) == final
    assert floor((requested - 1) * half) < final
    assert Decimal(str(price)) * final >= Decimal(str(config.risk["limits"]["min_order_notional_usd"]))


@pytest.mark.parametrize("multiplier", [None, True, 0, -0.5, 1.5, float("nan"), float("inf"), "half"])
def test_minimum_quantity_refuses_invalid_remaining_multiplier(config, multiplier):
    with pytest.raises(ValueError, match="missing: remaining size multiplier"):
        rg.minimum_order_shares(100.0, config, remaining_multiplier=multiplier)


def test_defensive_test_fire_resizes_without_exemptions(config):
    cluster, half = rg.below_both_rule(config.strategy)
    price = 500.01
    quotes = {t: quote(price) for t in config.strategy["universe"]}
    minimum = rg.minimum_order_shares(price, config)
    requested = rg.minimum_order_shares(price, config, remaining_multiplier=half)
    for ticker in config.strategy["clusters"][cluster]:
        proposal = buy(ticker, shares=requested, limit=price, stop=price - 5.0, test_fire=True)
        verdict = one(config, proposal, quotes=quotes, regime_state="below_both")
        assert verdict.decision == "RESIZE" and verdict.shares == minimum
        assert verdict.rule == "invalidation[0]" and verdict.proposal["test_fire"] is True
        undersized = one(config, {**proposal, "shares": minimum}, quotes=quotes, regime_state="below_both")
        assert undersized.decision == "REJECT" and "min_order_notional" in undersized.rule
        stale = one(config, proposal, quotes=quotes, regime_state="below_both",
                    stale={t: t == ticker for t in config.strategy["universe"]})
        assert stale.decision == "REJECT" and stale.rule == "data.max_quote_age_min"
        frozen = one(config, proposal, quotes=quotes, regime_state="below_both", control_state="FROZEN")
        assert frozen.decision == "REJECT" and frozen.rule == "control_states.FROZEN"
    spy = one(config, {**proposal, "ticker": config.strategy["gauge"]}, quotes=quotes, regime_state="below_both")
    assert spy.decision == "REJECT" and spy.rule == "invalidation[0]"


def test_minimum_test_fire_still_passes_through_existing_guards(config):
    ticker = config.strategy["gauge"]
    price = 500.0
    shares = rg.minimum_order_shares(price, config)
    context = ctx(config)
    context.quotes[ticker] = quote(price)
    proposal = buy(ticker, shares=shares, limit=price, stop=price - 5.0, test_fire=True)
    _, verdicts = rg.evaluate([proposal], ledger(), EQUITY, config, context)
    assert verdicts[0].decision == "APPROVE"
    assert verdicts[0].shares == shares and verdicts[0].proposal["test_fire"] is True
    too_small = one(config, {**proposal, "shares": shares - 1}, quotes=context.quotes)
    assert too_small.decision == "REJECT" and too_small.rule == "limits.min_order_notional_usd"
    blocked = one(config, proposal, quotes=context.quotes, regime_state="below_both")
    assert blocked.decision == "REJECT"
    stale = one(config, proposal, quotes=context.quotes, stale={ticker: True})
    assert stale.decision == "REJECT"
    frozen = one(config, proposal, quotes=context.quotes, control_state="FROZEN")
    assert frozen.decision == "REJECT"


def test_minimum_sized_test_fire_round_trip_keeps_exclusion(config, tmp_path):
    from datetime import datetime
    import order_executor as oe
    import trade_journal as tj

    ticker = config.strategy["gauge"]
    now = datetime.fromisoformat("2026-11-18T22:35:00+08:00")
    today = now.date()
    price = 500.0
    shares = rg.minimum_order_shares(price, config)
    context = ctx(config)
    context.quotes[ticker] = quote(price)
    proposal = buy(ticker, shares=shares, limit=price, stop=price - 5.0, atr=2.5,
                   stop_atr_multiple=config.strategy["exit"]["stop_atr_multiple"], test_fire=True)
    _, verdicts = rg.evaluate([proposal], ledger(), EQUITY, config, context)
    assert verdicts[0].decision == "APPROVE"
    entry = {**proposal, "approval_id": verdicts[0].approval_id}
    tickets = oe.build_tickets([entry], config, context.quotes, now, dry_run=False)
    pending = oe.pending_from_tickets(tickets, [entry], today, "test_fire_buy")
    opened = oe.reconcile({"pending_orders": pending}, {entry["approval_id"]: {
        "order_id": "test-buy", "status": "FILLED_ALL", "filled_qty": shares,
        "avg_fill_price": price}}, config, today)
    exit_proposal = sell(ticker, shares=shares, limit=price, trade_id=entry["approval_id"], test_fire=True)
    _, exit_verdicts = rg.evaluate([exit_proposal], opened["ledger"], EQUITY, config, context)
    assert exit_verdicts[0].decision == "APPROVE"
    exit_order = {**exit_proposal, "approval_id": exit_verdicts[0].approval_id}
    exit_tickets = oe.build_tickets([exit_order], config, context.quotes, now, dry_run=False)
    opened["ledger"]["pending_orders"] = oe.pending_from_tickets(exit_tickets, [exit_order], today, "test_fire_sell")
    closed = oe.reconcile(opened["ledger"], {exit_order["approval_id"]: {
        "order_id": "test-sell", "status": "FILLED_ALL", "filled_qty": shares,
        "avg_fill_price": price}}, config, today)
    assert closed["ledger"]["positions"] == []
    assert all(t["ticket"]["args"]["text"].startswith("TEST_FIRE ") for t in tickets + exit_tickets)
    fills = opened["fills"] + closed["fills"]
    assert all(f["test_fire"] is True for f in fills)
    tj.append_fills(fills, tmp_path)
    status = tj.participation_status(config.strategy, tmp_path, today, "us_open")
    assert status["count"] == 0
    assert closed["ledger"]["closed_trades"][0]["test_fire"] is True


def test_sizing_rule_must_parse(config):
    bad = {**config.risk, "per_trade": {**config.risk["per_trade"], "sizing": "shares = whatever"}}
    try:
        rg.sizing_atr_len(bad)
    except ValueError:
        return
    raise AssertionError("unparseable sizing rule accepted")


def test_runtime_multiplier_floor(config):
    c = ctx(config, prev_close_equity=97500.0, probation_multiplier=0.5, daily_returns_pct=[1.3, -1.5, 1.25])
    a = rg.assess(ledger(), 97500.0, config, c)
    assert a.risk_multiplier == config.risk["runtime"]["risk_multiplier_floor"]


def test_clean_entry_approved_and_deterministic(config):
    v1 = one(config, buy("XLE"))
    v2 = one(config, buy("XLE"))
    assert v1.decision == "APPROVE" and v1.shares == 50 and v1.rule is None
    assert v1.approval_id == v2.approval_id and v1.approval_id.startswith("20261118-us_open-XLE-")


# --- limits ---------------------------------------------------------------------------------

def test_max_position_pct(config):
    v = one(config, buy("XLE", shares=150, stop=99.0))
    assert (v.decision, v.shares, v.rule) == ("RESIZE", 100, "limits.max_position_pct")


def test_max_order_notional_usd(config):
    v = one(config, buy("XLE", shares=150, stop=99.0), equity=200000.0, cash=200000.0)
    assert (v.decision, v.shares, v.rule) == ("RESIZE", 100, "limits.max_order_notional_usd")


def test_max_sector_pct(config):
    led = ledger(position("MSFT", shares=250, stop=99.0))
    v = one(config, buy("AAPL", shares=80, stop=99.0), led)
    assert (v.decision, v.shares, v.rule) == ("RESIZE", 50, "limits.max_sector_pct")


def test_max_portfolio_heat_pct(config):
    led = ledger(position("JPM", shares=50, stop=46.0))
    v = one(config, buy("XLE", shares=80, stop=95.0), led)
    assert (v.decision, v.shares, v.rule) == ("RESIZE", 60, "limits.max_portfolio_heat_pct")


def test_min_cash_pct(config):
    v = one(config, buy("XLE", shares=80, stop=99.0), cash=25000.0)
    assert (v.decision, v.shares, v.rule) == ("RESIZE", 49, "limits.min_cash_pct")


def test_min_order_notional_usd(config):
    v = one(config, buy("XLE", shares=10))
    assert (v.decision, v.rule) == ("REJECT", "limits.min_order_notional_usd")


def test_min_order_notional_after_resize(config):
    v = one(config, buy("XLE", shares=80, stop=99.0), cash=21000.0)
    assert v.decision == "REJECT" and v.rule == "limits.min_order_notional_usd after limits.min_cash_pct"


def test_cash_floor_ignores_margin_buying_power(config):
    # max_power_long is 2x equity, but sizing and the floor may only use cash and total assets.
    requested, cash = 80, 21000.0
    notional = requested * 100.0
    floor = EQUITY * config.risk["limits"]["min_cash_pct"] / 100
    assert notional < EQUITY * 2 and cash - notional < floor
    v = one(config, buy("XLE", shares=requested, stop=99.0), cash=cash)
    assert (v.decision, v.rule) == ("REJECT", "limits.min_order_notional_usd after limits.min_cash_pct")


def test_max_positions(config):
    held = [position(t, stop=99.0) for t in ("SPY", "IWM", "XLF", "JPM", "XLV", "LLY", "XLP", "COST")]
    v = one(config, buy("XLE"), ledger(*held))
    assert (v.decision, v.rule) == ("REJECT", "limits.max_positions")


def test_max_cluster_positions(config):
    v = one(config, buy("AAPL"), ledger(position("NVDA"), position("MSFT")))
    assert (v.decision, v.rule) == ("REJECT", "limits.max_cluster_positions")


def test_cluster_count_carries_across_proposals(config):
    _, vs = rg.evaluate([buy("NVDA"), buy("AAPL")], ledger(position("MSFT")), EQUITY, config, ctx(config))
    assert [v.decision for v in vs] == ["APPROVE", "REJECT"] and vs[1].rule == "limits.max_cluster_positions"


def test_max_orders_per_day(config):
    v = one(config, buy("XLE"), orders_today=config.risk["limits"]["max_orders_per_day"])
    assert (v.decision, v.rule) == ("REJECT", "limits.max_orders_per_day")


def test_max_price_deviation_pct(config):
    v = one(config, buy("XLE", limit=103.0, stop=98.0))
    assert (v.decision, v.rule) == ("REJECT", "limits.max_price_deviation_pct")


# --- competition_rules ----------------------------------------------------------------------

def test_competition_account_only(config):
    for prop in (buy("XLE"), sell("XLE")):
        v = one(config, prop, ledger(position("XLE")), account_id="9900002")
        assert (v.decision, v.rule) == ("REJECT", "competition_rules.account")


def test_instruments_price_floor(config):
    quotes = {**ctx(config).quotes, "XLE": quote(0.5)}
    v = one(config, buy("XLE", limit=0.5, stop=0.4), quotes=quotes)
    assert (v.decision, v.rule) == ("REJECT", "competition_rules.instruments")


def test_instruments_market_cap_floor(config):
    quotes = {**ctx(config).quotes, "XLE": quote(100.0, mcap=1e8)}
    v = one(config, buy("XLE"), quotes=quotes)
    assert (v.decision, v.rule) == ("REJECT", "competition_rules.instruments")


def test_instruments_outside_universe(config):
    v = one(config, buy("ZZZZ"))
    assert (v.decision, v.rule) == ("REJECT", "competition_rules.instruments")


def test_never_reset_card_or_fund_restore(config):
    for intent in ("RESET", "FUND_RESTORE"):
        v = one(config, buy("XLE", intent=intent))
        assert (v.decision, v.rule) == ("REJECT", "competition_rules.never")


# --- drawdown_ladder ------------------------------------------------------------------------

def test_ladder_day_pnl_blocks_entries(config):
    a = rg.assess(ledger(), 98400.0, config, ctx(config, prev_close_equity=100000.0))
    assert not a.entries_allowed and a.entry_block_rule == "drawdown_ladder[0]"
    assert a.risk_multiplier == 1.0


def test_ladder_dd2_does_not_touch_the_multiplier(config):
    a = rg.assess(ledger(), 97500.0, config, ctx(config, prev_close_equity=97500.0))
    assert a.risk_multiplier == 1.0 and a.entries_allowed
    assert not any(r.startswith("drawdown_ladder[") for r in a.rules_fired)


def test_ladder_dd4_blocks_and_tightens_stops(config):
    a = rg.assess(ledger(), 95500.0, config, ctx(config, prev_close_equity=95500.0))
    assert not a.entries_allowed and a.entry_block_rule == "drawdown_ladder[1]"
    assert a.stop_atr_multiple == 1.0 and a.control_state == "RUN"


def test_ladder_dd6_kill(config):
    a = rg.assess(ledger(), 93000.0, config, ctx(config, prev_close_equity=93000.0))
    assert a.flatten_all and a.cancel_entries and a.control_state == "HALT"
    assert any(r.startswith("drawdown_ladder[2]") for r in a.rules_fired)


# --- drawdown guard: cooldown and recovery --------------------------------------------------

def test_fresh_4pct_crossing_starts_a_two_session_cooldown(config):
    a = rg.assess(ledger(**guard()), 95500.0, config, ctx(config, prev_close_equity=95500.0))
    assert not a.entries_allowed and a.entry_block_rule == "drawdown_ladder[1]"
    assert a.dd_guard_phase == "cooldown" and a.dd_guard_cooldown_remaining == 1
    assert a.dd_guard_armed is False and a.dd_guard_last_session == "2026-11-18"
    assert a.stop_atr_multiple == 1.0


def test_second_cooldown_session_blocks_then_switches_to_reduced(config):
    led = ledger(**guard("cooldown", 1, False))
    a = rg.assess(led, 95500.0, config, ctx(config, prev_close_equity=95500.0))
    assert not a.entries_allowed and a.entry_block_rule == "drawdown_ladder[1]"
    assert a.dd_guard_phase == "reduced" and a.dd_guard_cooldown_remaining == 0
    assert a.stop_atr_multiple == 1.0


def test_sitting_at_4_5pct_after_cooldown_keeps_half_size_without_restarting(config):
    led = ledger(**guard("reduced", 0, False))
    a = rg.assess(led, 95500.0, config, ctx(config, prev_close_equity=95500.0))
    assert a.entries_allowed and a.entry_block_rule is None
    assert a.dd_guard_phase == "reduced" and a.dd_guard_armed is False
    assert a.risk_multiplier == 0.5 and a.stop_atr_multiple == 2.0
    assert not any(r.endswith("cooldown-start") for r in a.rules_fired)


def test_flat_book_resumes_trading_at_half_size(config):
    led = ledger(**guard("reduced", 0, False))
    v = one(config, buy("XLE"), led, equity=95500.0, prev_close_equity=95500.0)
    assert v.decision == "APPROVE"


def test_reduced_phase_returns_to_full_size_at_the_recovery_threshold(config):
    led = ledger(**guard("reduced", 0, False))
    a = rg.assess(led, 98000.0, config, ctx(config, prev_close_equity=98000.0))
    assert a.dd_guard_phase == "normal" and a.dd_guard_armed is True
    assert a.risk_multiplier == 1.0 and a.entries_allowed
    assert "drawdown_ladder[1]:recovered" in a.rules_fired


def test_coming_back_below_4pct_rearms_a_fresh_crossing(config):
    first = rg.assess(ledger(**guard("reduced", 0, False)), 96500.0, config,
                      ctx(config, prev_close_equity=96500.0))
    assert first.dd_guard_phase == "reduced" and first.dd_guard_armed is True

    second = rg.assess(ledger(drawdown_guard=rg.guard_record(first)), 95500.0, config,
                       ctx(config, prev_close_equity=95500.0, session_date=date(2026, 11, 19)))
    assert second.dd_guard_phase == "cooldown" and not second.entries_allowed
    assert second.dd_guard_cooldown_remaining == 1


def test_same_session_reruns_do_not_decrement_or_rearm(config):
    started = rg.assess(ledger(**guard()), 95500.0, config, ctx(config, prev_close_equity=95500.0))
    rerun_low = rg.assess(ledger(drawdown_guard=rg.guard_record(started)), 96500.0, config,
                          ctx(config, prev_close_equity=96500.0))
    assert rerun_low.dd_guard_phase == "cooldown"
    assert rerun_low.dd_guard_cooldown_remaining == 1
    assert rerun_low.dd_guard_armed is False
    assert not rerun_low.entries_allowed

    rerun_high = rg.assess(ledger(drawdown_guard=rg.guard_record(started)), 95500.0, config,
                           ctx(config, prev_close_equity=95500.0))
    assert rerun_high.dd_guard_phase == "cooldown"
    assert rerun_high.dd_guard_cooldown_remaining == 1
    assert not any(r.endswith("cooldown-start") for r in rerun_high.rules_fired)


def test_six_percent_fall_during_half_size_phase_still_kills(config):
    led = ledger(**guard("reduced", 0, False))
    a = rg.assess(led, 93500.0, config, ctx(config, prev_close_equity=93500.0))
    assert "kill_switches.drawdown" in a.rules_fired
    assert a.flatten_all and a.cancel_entries and a.control_state == "HALT"
    assert a.dd_guard_phase == "reduced"
    assert not any(r.endswith("cooldown-start") for r in a.rules_fired)


def test_a_one_session_cooldown_blocks_only_the_trigger_session():
    rung = {"trigger": "dd >= 4%", "action": "no_new_entries and stops tightened to 1 ATR",
            "cooldown_sessions": 1, "recover_dd_pct": 2, "recover_multiplier": 0.5}
    props = {"stop_atr": 1.0}
    first = rg.step_drawdown_guard(4.5, "2026-11-18", 1, 4.0, rung, props,
                                   "normal", 0, True, "2026-11-17", [])
    assert first["phase"] == "cooldown" and first["remaining"] == 0 and first["block"]
    second = rg.step_drawdown_guard(4.5, "2026-11-19", 1, 4.0, rung, props,
                                    "cooldown", 0, False, "2026-11-18", [])
    assert second["phase"] == "reduced" and second["block"] is False
    assert second["multiplier"] == 0.5


def test_missing_previous_close_reports_missing_and_blocks_entries(config):
    a = rg.assess(ledger(), 100000.0, config, ctx(config, prev_close_equity=None))
    assert a.day_pnl_pct is None
    assert not a.entries_allowed and a.entry_block_rule == "missing: previous session close equity"
    assert not any(r.startswith("drawdown_ladder[0]") for r in a.rules_fired)
    assert a.control_state == "RUN"


def test_peak_tracks_new_high(config):
    a = rg.assess(ledger(), 101000.0, config, ctx(config))
    assert a.peak_equity == 101000.0 and a.dd_pct == 0.0


# --- control_states -------------------------------------------------------------------------

def test_control_run_allows_entries(config):
    assert one(config, buy("XLE"), control_state="RUN").decision == "APPROVE"


def test_control_halt_exits_only(config):
    led = ledger(position("XLE"))
    assert one(config, buy("XLF"), led, control_state="HALT").rule == "control_states.HALT"
    assert one(config, sell("XLE"), led, control_state="HALT").decision == "APPROVE"


def test_control_frozen_no_orders(config):
    led = ledger(position("XLE"))
    for prop in (buy("XLF"), sell("XLE")):
        v = one(config, prop, led, control_state="FROZEN")
        assert (v.decision, v.rule) == ("REJECT", "control_states.FROZEN")


# --- kill_switches --------------------------------------------------------------------------

def test_kill_drawdown_sets_halt_and_flatten(config):
    a = rg.assess(ledger(), 93500.0, config, ctx(config, prev_close_equity=93500.0))
    assert "kill_switches.drawdown" in a.rules_fired
    assert a.control_state == "HALT" and a.flatten_all and a.cancel_entries


def test_kill_integrity_mcp_errors(config):
    assert rg.assess(ledger(), EQUITY, config, ctx(config, mcp_errors=3)).control_state == "FROZEN"
    assert rg.assess(ledger(), EQUITY, config, ctx(config, mcp_errors=2)).control_state == "RUN"


def test_kill_integrity_spy_stale(config):
    stale = {t: t == "SPY" for t in config.strategy["universe"]}
    assert rg.assess(ledger(), EQUITY, config, ctx(config, stale=stale)).control_state == "FROZEN"


def test_kill_integrity_half_universe_stale(config):
    others = [t for t in config.strategy["universe"] if t != "SPY"]
    half = len(config.strategy["universe"]) // 2
    below = {t: t in others[:half] for t in config.strategy["universe"]}
    at = {t: t in others[:half + 1] for t in config.strategy["universe"]}
    assert rg.assess(ledger(), EQUITY, config, ctx(config, stale=below)).control_state == "RUN"
    assert rg.assess(ledger(), EQUITY, config, ctx(config, stale=at)).control_state == "FROZEN"


def test_staleness_ignored_when_run_places_no_orders(config):
    stale = {t: True for t in config.strategy["universe"]}
    a = rg.assess(ledger(), EQUITY, config, ctx(config, stale=stale, check_staleness=False))
    assert a.control_state == "RUN"


def test_kill_integrity_broker_positions_mismatch(config):
    led = ledger(position("XLE", shares=10))
    assert rg.assess(led, EQUITY, config, ctx(config, broker_positions={"XLE": 9})).control_state == "FROZEN"
    assert rg.assess(led, EQUITY, config, ctx(config, broker_positions={"XLE": 10, "SPY": 0})).control_state == "RUN"
    assert rg.assess(led, EQUITY, config, ctx(config, broker_positions=None)).control_state == "RUN"


def test_kill_integrity_wrong_account(config):
    assert rg.assess(ledger(), EQUITY, config, ctx(config, account_id="9900003")).control_state == "FROZEN"


def test_kill_manual(config):
    a = rg.assess(ledger(), EQUITY, config, ctx(config, control_state="HALT"))
    assert a.control_state == "HALT" and "kill_switches.manual:HALT" in a.rules_fired
    assert rg.assess(ledger(), EQUITY, config, ctx(config, control_state="GARBAGE")).control_state == "FROZEN"


def test_stale_ticker_entry_rejected(config):
    stale = {t: t == "XLE" for t in config.strategy["universe"]}
    v = one(config, buy("XLE"), stale=stale)
    assert (v.decision, v.rule) == ("REJECT", "data.max_quote_age_min")


# --- invalidation ---------------------------------------------------------------------------

def test_invalidation_spy_below_both(config):
    a = rg.assess(ledger(), EQUITY, config, ctx(config, regime_state="below_both"))
    assert any(r.startswith("invalidation[0]") for r in a.rules_fired)


def test_invalidation_spy_below_both_rejects_non_defensive_buy(config):
    v = one(config, buy("XLE"), regime_state="below_both")
    assert (v.decision, v.rule) == ("REJECT", "invalidation[0]")


def test_invalidation_spy_below_both_halves_an_unscaled_defensive_buy(config):
    v = one(config, buy("GLD", shares=50), regime_state="below_both")
    assert (v.decision, v.shares, v.rule) == ("RESIZE", 25, "invalidation[0]")


def test_invalidation_spy_below_both_keeps_an_already_halved_defensive_buy(config):
    v = one(config, buy("GLD", shares=25, regime_multiplier=0.5), regime_state="below_both")
    assert (v.decision, v.shares, v.rule) == ("APPROVE", 25, None)


def test_invalidation_spy_below_both_still_allows_exits(config):
    v = one(config, sell("XLE"), ledger(position("XLE")), regime_state="below_both")
    assert v.decision == "APPROVE"


def test_ledger_risk_multiplier_is_a_record_not_an_input(config):
    a = rg.assess(ledger(risk_multiplier=0.1), EQUITY, config, ctx(config))
    assert a.risk_multiplier == 1.0


def _trades(n, wins, r_loss=-1.0):
    return [{"trade_id": f"t{i}", "pnl_net": 100.0 if i < wins else -100.0,
             "r_multiple": 1.0 if i < wins else r_loss} for i in range(n)]


def test_invalidation_losing_sample_stops_entries_and_escalates(config):
    a = rg.assess(ledger(closed_trades=_trades(8, 2)), EQUITY, config, ctx(config))
    assert not a.entries_allowed and a.entry_block_rule == "invalidation[1]" and a.escalate
    a7 = rg.assess(ledger(closed_trades=_trades(7, 1)), EQUITY, config, ctx(config))
    assert a7.entries_allowed and not a7.escalate


def test_invalidation_volatile_returns_halve_multiplier(config):
    hot = rg.assess(ledger(), EQUITY, config, ctx(config, daily_returns_pct=[0.1, 1.3, -1.5, 1.25]))
    calm = rg.assess(ledger(), EQUITY, config, ctx(config, daily_returns_pct=[1.3, 0.5, 1.5]))
    assert hot.risk_multiplier == 0.5 and calm.risk_multiplier == 1.0


# --- sells ----------------------------------------------------------------------------------

def test_sell_long_only(config):
    led = ledger(position("XLE", shares=10))
    v = one(config, sell("XLE", shares=15), led)
    assert (v.decision, v.shares) == ("RESIZE", 10)
    assert one(config, sell("XLF"), led).rule == "long_only: nothing to sell"


def test_missing_quote_rejected(config):
    quotes = {k: v for k, v in ctx(config).quotes.items() if k != "XLE"}
    v = one(config, buy("XLE"), quotes=quotes)
    assert v.decision == "REJECT" and v.rule.startswith("missing")
