import json
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import bars, write_raw

import market_data as md
import signal_engine as se
from desk_common import MissingData

TODAY = date(2026, 11, 18)


# --- market-data ----------------------------------------------------------------------------

def test_completed_bars_drop_current_session():
    series = [{"date": d} for d in ("2026-11-16", "2026-11-17", "2026-11-18")]
    assert [b["date"] for b in md.completed_bars(series, TODAY)] == ["2026-11-16", "2026-11-17"]


def test_quote_age_flags_stale(config):
    now = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
    ms = lambda dt: int(dt.timestamp() * 1000)  # noqa: E731
    quotes = {"SPY": {"update_time_ms": ms(now - timedelta(minutes=6))},
              "QQQ": {"update_time_ms": ms(now - timedelta(minutes=1))}}
    ages = md.quote_ages(quotes, ["SPY", "QQQ", "IWM"], now, config.strategy["data"]["max_quote_age_min"])
    assert ages["SPY"]["stale"] and not ages["QQQ"]["stale"]
    assert ages["IWM"] == {"age_min": None, "stale": True}


def test_kline_name_must_match():
    doc = {"ret_code": 0, "data": {"kline_list": [{"name": "Other", "date": 20261117,
                                                   "open_price": 1, "high_price": 1,
                                                   "low_price": 1, "close_price": 1, "volume": 1}]}}
    with pytest.raises(MissingData):
        md.parse_klines(doc, "Expected")
    assert md.parse_klines(doc, "other")[0]["date"] == "2026-11-17"


def test_snapshot_error_is_missing():
    with pytest.raises(MissingData):
        md.parse_snapshot({"ret_code": -1, "ret_msg": "boom"}, ["SPY"])


def test_ingest_lists_missing(tmp_path, config):
    now = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
    write_raw(tmp_path, config, now, TODAY)
    (tmp_path / "klines" / "GE.json").unlink()
    market = md.ingest(tmp_path, config.strategy["universe"], TODAY)
    assert market["missing"] == ["GE: klines missing"] and "GE" not in market["bars"]
    assert market["bars"]["SPY"][-1]["date"] == "2026-11-17"


# --- signal-engine --------------------------------------------------------------------------

def test_params_parsed_from_wording(config):
    p = se.parse_params(config.strategy, config.risk)
    assert (p.ema_fast, p.ema_slow, p.macd_fast, p.macd_slow, p.macd_signal) == (20, 50, 12, 26, 9)
    assert (p.rsi_len, p.rsi_lo, p.rsi_hi, p.rs_len, p.rs_benchmark, p.vol_len, p.atr_len) == (14, 50, 70, 20, "SPY", 20, 14)
    assert (p.ma_fast, p.ma_slow) == (20, 50)


def test_unparseable_wording_raises(config):
    bad = {**config.strategy, "technical_score": {**config.strategy["technical_score"], "rsi": "rsi looks fine"}}
    with pytest.raises(ValueError):
        se.parse_params(bad, config.risk)


def test_below_both_rule(config):
    assert se.below_both_rule(config.strategy) == ("defensive_assets", 0.5)


def test_regime_states(config):
    p = se.parse_params(config.strategy, config.risk)
    assert se.regime(bars(80), config.strategy, p)["state"] == "above_both"
    down = se.regime(bars(80, growth=0.997), config.strategy, p)
    assert down["state"] == "below_both" and down["multiplier"] == 0.0
    with pytest.raises(MissingData):
        se.regime(bars(10), config.strategy, p)


def test_score_components(config):
    p = se.parse_params(config.strategy, config.risk)
    bench = bars(80)
    strong = bars(80, growth=1.004)
    strong[-1]["volume"] = 5e6
    s = se.score("NVDA", strong, bench, p)
    c = s["components"]
    assert c["trend"] == 1 and c["relative_strength"] == 1 and c["volume"] == 1
    assert c["rsi"] == int(50 <= s["rsi"] <= 70)
    assert c["macd"] == int(s["macd_hist"] > 0 and s["macd_hist"] > s["macd_hist_prev"])
    assert s["score"] == sum(c.values())
    assert se.score("SPY", bench, bench, p)["components"]["relative_strength"] == 0


def test_score_missing_when_too_few_bars(config):
    p = se.parse_params(config.strategy, config.risk)
    assert se.score("NVDA", bars(30), bars(80), p)["score"] is None
    shifted = bars(80, end=date(2026, 11, 16))
    assert se.score("NVDA", bars(80), shifted, p)["score"] is None


def sig(score=5, ret=5.0):
    return {"score": score, "components": {}, "atr": 2.0, "close": 100.0, "ret": ret, "bench_ret": 1.0}


CAT = {"score": 1, "reason": "r", "sources": ["u"], "label": "SOFT",
       "as_of": "2026-11-17T21:30:00+08:00", "next_earnings_sessions": None}


def screen(config, signals, *, reg=None, catalysts="default", ledger=None, ages=None, quotes=None, **kw):
    tickers = list(signals)
    if catalysts == "default":
        catalysts = {t: dict(CAT) for t in tickers}
    quotes = quotes or {t: {"last_price": 100.0, "open_price": 100.0} for t in tickers}
    ages = ages or {t: {"stale": False} for t in tickers}
    reg = reg or {"state": "above_both", "multiplier": 1.0}
    rows = se.screen_entries(signals, quotes, ages, reg, catalysts, ledger or {}, config.strategy, TODAY, **kw)
    return {r["ticker"]: (r["action"], r["rule_fired"]) for r in rows}, rows


def test_screen_min_technical_score(config):
    out, _ = screen(config, {"XLE": sig(3)})
    assert out["XLE"] == ("SKIP", "entry.min_technical_score")


def test_screen_event_blocks(config):
    out, _ = screen(config, {"NVDA": sig(), "XLE": sig()}, blocked_clusters={"ai_megacap"})
    assert out["NVDA"] == ("SKIP", "calendar.event_blocks") and out["XLE"] == ("CANDIDATE", None)


def test_screen_below_both_defensive_only_at_half_size(config):
    out, rows = screen(config, {"XLE": sig(), "GLD": sig()}, reg={"state": "below_both", "multiplier": 0.0})
    assert out["XLE"] == ("SKIP", "regime.below_both") and out["GLD"] == ("CANDIDATE", None)
    assert next(r for r in rows if r["ticker"] == "GLD")["regime_multiplier"] == 0.5


def test_screen_catalyst_rules(config):
    assert screen(config, {"XLE": sig()}, catalysts=None)[0]["XLE"] == ("SKIP", "missing: catalyst score")
    neg = {"XLE": {"score": -1, "next_earnings_sessions": None}}
    assert screen(config, {"XLE": sig()}, catalysts=neg)[0]["XLE"] == ("SKIP", "entry.min_catalyst_score")
    no_date = {"XLE": {"score": 1, "label": "SOFT", "sources": ["u"], "as_of": "t"}}
    assert screen(config, {"XLE": sig()}, catalysts=no_date)[0]["XLE"] == ("SKIP", "missing: earnings date")


def test_screen_earnings_blackout(config):
    n = config.strategy["entry"]["earnings_blackout_sessions"]
    near = {"XLE": {"score": 1, "label": "SOFT", "sources": ["u"], "as_of": "t", "next_earnings_sessions": n}}
    far = {"XLE": {"score": 1, "label": "SOFT", "sources": ["u"], "as_of": "t", "next_earnings_sessions": n + 1}}
    assert screen(config, {"XLE": sig()}, catalysts=near)[0]["XLE"] == ("SKIP", "entry.earnings_blackout_sessions")
    assert screen(config, {"XLE": sig()}, catalysts=far)[0]["XLE"] == ("CANDIDATE", None)


def test_screen_reentry_cooldown(config):
    recent = {"last_exit_dates": {"XLE": "2026-11-17"}}
    older = {"last_exit_dates": {"XLE": "2026-11-12"}}
    assert screen(config, {"XLE": sig()}, ledger=recent)[0]["XLE"] == ("SKIP", "entry.reentry_cooldown_sessions")
    assert screen(config, {"XLE": sig()}, ledger=older)[0]["XLE"] == ("CANDIDATE", None)


def test_screen_held_pending_stale(config):
    led = {"positions": [{"ticker": "XLE"}], "pending_orders": [{"ticker": "XLF"}]}
    out, _ = screen(config, {"XLE": sig(), "XLF": sig(), "XLV": sig()}, ledger=led,
                    ages={"XLE": {"stale": False}, "XLF": {"stale": False}, "XLV": {"stale": True}})
    assert out == {"XLE": ("SKIP", "already_held"), "XLF": ("SKIP", "order_pending"),
                   "XLV": ("SKIP", "data.max_quote_age_min")}


def test_screen_gap_filter(config):
    quotes = {"XLE": {"last_price": 103.0, "open_price": 103.0}}
    assert screen(config, {"XLE": sig()}, quotes=quotes)[0]["XLE"] == ("SKIP", "entry.max_gap_atr")
    assert screen(config, {"XLE": sig()}, quotes=quotes, check_gap=False)[0]["XLE"] == ("CANDIDATE", None)


def test_screen_top_n(config):
    names = ["XLE", "XLF", "XLV", "XLI", "XLY"]
    out, _ = screen(config, {t: sig(ret=float(i)) for i, t in enumerate(names)})
    cands = [t for t, (a, _) in out.items() if a == "CANDIDATE"]
    assert sorted(cands) == ["XLI", "XLV", "XLY"]
    assert out["XLE"] == ("SKIP", "entry.max_new_positions_per_run")


def test_catalysts_for_another_day_ignored(tmp_path):
    path = tmp_path / "catalysts.json"
    path.write_text('{"session_date": "2026-11-17", "scores": {"XLE": {"score": 1}}}')
    assert se.load_catalysts(path, TODAY) is None
    assert se.load_catalysts(path, date(2026, 11, 17)) == {"XLE": {"score": 1}}


# --- catalyst labels and the skeptic gate ---------------------------------------------------

def test_catalyst_label_rules(config):
    base = {"score": 1, "reason": "r", "sources": ["u"], "as_of": "2026-11-17T21:30:00+08:00",
            "next_earnings_sessions": None}

    def run(**over):
        return screen(config, {"XLE": sig()}, catalysts={"XLE": {**base, **over}})[0]["XLE"]

    assert run(label="HARD") == ("CANDIDATE", None)
    assert run(label="SOFT") == ("CANDIDATE", None)
    assert run(label="RUMOR") == ("SKIP", "catalyst.label: RUMOR")
    assert run() == ("SKIP", "missing: catalyst label")
    assert run(label="MAYBE") == ("SKIP", "catalyst.label")
    assert run(label="SOFT", sources=[]) == ("SKIP", "missing: catalyst source")
    assert run(label="SOFT", as_of="  ") == ("SKIP", "missing: catalyst time")


def test_zero_score_catalyst_needs_no_label(config):
    zero = {"score": 0, "reason": "nothing material", "sources": [], "next_earnings_sessions": None}
    assert screen(config, {"XLE": sig()}, catalysts={"XLE": zero})[0]["XLE"] == ("CANDIDATE", None)
    rumor = {**zero, "label": "RUMOR"}
    assert screen(config, {"XLE": sig()}, catalysts={"XLE": rumor})[0]["XLE"] == ("SKIP", "catalyst.label: RUMOR")


def test_skeptic_gate(config):
    votes = se.SkepticVotes(True, {"XLE": {"vote": "BUY", "reason": "clean"},
                                   "GLD": {"vote": "WAIT", "reason": "priced in"}})
    out, rows = screen(config, {"XLE": sig(), "GLD": sig()}, skeptic=votes)
    assert out["XLE"] == ("CANDIDATE", None)
    assert out["GLD"] == ("SKIP", "skeptic.vote")
    row = next(r for r in rows if r["ticker"] == "GLD")
    assert (row["skeptic_vote"], row["skeptic_reason"]) == ("WAIT", "priced in")


def test_skeptic_no_vote_or_missing_file_blocks(config):
    assert screen(config, {"XLE": sig()}, skeptic=se.SkepticVotes(True, {}))[0]["XLE"] == ("SKIP", "skeptic.no_vote")
    assert screen(config, {"XLE": sig()}, skeptic=se.SkepticVotes(False, {}))[0]["XLE"] == ("SKIP", "skeptic.missing")


def test_skeptic_veto_does_not_promote_another_name(config):
    names = ["XLE", "XLF", "XLV", "XLI", "XLY"]
    signals = {t: sig(ret=float(i)) for i, t in enumerate(names)}
    out, _ = screen(config, signals, skeptic=se.SkepticVotes(True, {
        "XLY": {"vote": "WAIT"}, "XLI": {"vote": "BUY"}, "XLV": {"vote": "BUY"}}))
    assert out["XLY"] == ("SKIP", "skeptic.vote")
    assert out["XLI"] == ("CANDIDATE", None) and out["XLV"] == ("CANDIDATE", None)
    assert out["XLF"] == ("SKIP", "entry.max_new_positions_per_run")


def test_skeptic_cannot_resize(config):
    out_off, rows_off = screen(config, {"XLE": sig()})
    votes = se.SkepticVotes(True, {"XLE": {"vote": "BUY", "reason": "ok",
                                           "shares": 1, "sized_shares": 1}})
    out_on, rows_on = screen(config, {"XLE": sig()}, skeptic=votes)
    off = next(r for r in rows_off if r["ticker"] == "XLE")
    on = next(r for r in rows_on if r["ticker"] == "XLE")
    for key in ("action", "technical_score", "atr", "last_price", "regime_multiplier", "catalyst_score"):
        assert off[key] == on[key]
    assert out_on["XLE"] == out_off["XLE"]
    assert "shares" not in on and "sized_shares" not in on


def test_skeptic_vote_loader(tmp_path):
    path = tmp_path / "skeptic.json"
    assert not se.load_skeptic_votes(path, TODAY).available
    path.write_text("{not json")
    assert not se.load_skeptic_votes(path, TODAY).available
    doc = {"session_date": TODAY.isoformat(), "votes": {
        "XLE": {"vote": "buy", "reason": "ok"},
        "XLF": {"vote": "YOLO"},
        "XLV": "nonsense",
        "XLI": {"vote": "BUY"},
        "XLY": {"vote": "BUY"}}}
    path.write_text(json.dumps(doc))
    votes = se.load_skeptic_votes(path, TODAY)
    assert votes.available
    assert list(votes.votes) == ["XLE", "XLF", "XLV"]
    assert votes.votes["XLE"]["vote"] == "BUY"
    assert votes.votes["XLF"]["vote"] == "WAIT"
    assert votes.votes["XLV"]["vote"] == "WAIT"
    assert not se.load_skeptic_votes(path, date(2026, 11, 19)).available


def test_replay_bypass_turns_off_both_gates(config):
    rumor = {**CAT, "label": "RUMOR"}
    assert screen(config, {"XLE": sig()}, catalysts={"XLE": rumor})[0]["XLE"] == ("SKIP", "catalyst.label: RUMOR")
    assert screen(config, {"XLE": sig()}, catalysts={"XLE": rumor},
                  replay_bypass=True)[0]["XLE"] == ("CANDIDATE", None)
    with pytest.raises(ValueError):
        screen(config, {"XLE": sig()}, replay_bypass=True, skeptic=se.SkepticVotes(True, {}))
