import json
import math
from datetime import date, datetime, timezone

import pytest

from conftest import ROOT, write_raw

from desk_common import MissingData
from signal_engine import parse_params, score_all

import replay

CAPTURE = ROOT / "data" / "market_data" / "2026-11-17"


def make_capture(path, config, now, session, last_closed, n=90):
    write_raw(path, config, now, session, n=n)
    snap = next(path.glob("snapshot_*.json"))
    (path / "snapshot.txt").write_text(snap.read_text(encoding="utf-8"), encoding="utf-8")
    for p in (path / "klines").glob("*.json"):
        (path / "klines" / f"{p.stem}.txt").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    (path / "meta.json").write_text(json.dumps({"last_closed_session": last_closed}), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def capture(config):
    return replay.load_committed(CAPTURE, config)


@pytest.fixture(scope="module")
def rep(config):
    return replay.run_replay(config, CAPTURE)


# --- helpers --------------------------------------------------------------------------------

def test_stop_fill_price():
    assert replay.stop_fill_price(100.0, 101.0, 95.0) is None
    assert replay.stop_fill_price(100.0, 94.0, 95.0) == 95.0
    assert replay.stop_fill_price(90.0, 89.0, 95.0) == 90.0


def test_gap_atr():
    assert replay.gap_atr(102.0, 100.0, 2.0) == 1.0
    assert replay.gap_atr(99.0, 100.0, 2.0) == -0.5
    assert replay.gap_atr(100.0, 100.0, 0.0) is None


def test_series_upto_and_bar():
    s = replay.Series([{"date": "2026-11-16"}, {"date": "2026-11-17"}, {"date": "2026-11-18"}])
    assert [b["date"] for b in s.upto("2026-11-17")] == ["2026-11-16", "2026-11-17"]
    assert s.bar("2026-11-18")["date"] == "2026-11-18"
    assert s.bar("2026-11-19") is None


def test_neutral_catalysts_pass_the_gate(config):
    cats = replay.neutral_catalysts(config.strategy["universe"])
    assert set(cats) == set(config.strategy["universe"])
    assert {c["score"] for c in cats.values()} == {0}
    assert all(c["next_earnings_sessions"] is None for c in cats.values())


# --- committed capture ----------------------------------------------------------------------

def test_capture_covers_the_universe(capture, config):
    assert set(capture.bars) == set(config.strategy["universe"])
    assert capture.dates == sorted(capture.dates)
    assert capture.dates[-1] == "2026-11-13" == capture.last_closed
    assert len(capture.ignored) == 1
    assert all(b["date"] <= capture.last_closed for bars in capture.bars.values() for b in bars)


# --- capture integrity ----------------------------------------------------------------------

def test_duplicate_klines_fail_the_load(tmp_path, config):
    make_capture(tmp_path, config, datetime(2026, 11, 17, 18, 0, tzinfo=timezone.utc),
                 date(2026, 11, 17), "2026-11-13")
    src = next((tmp_path / "klines").glob("*.txt"))
    (tmp_path / "klines" / f"copy_{src.name}").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(MissingData, match="duplicate klines for"):
        replay.load_committed(tmp_path, config)


def test_a_bar_after_the_last_closed_session_is_never_used(tmp_path, config):
    make_capture(tmp_path, config, datetime(2026, 11, 17, 18, 0, tzinfo=timezone.utc),
                 date(2026, 11, 17), "2026-11-13")
    loaded = replay.load_committed(tmp_path, config)
    assert loaded.dates[-1] == "2026-11-13" == loaded.last_closed
    assert all(b["date"] <= "2026-11-13" for bars in loaded.bars.values() for b in bars)
    signals = score_all(loaded.bars, config.strategy["universe"],
                        parse_params(config.strategy, config.risk))
    assert {s["as_of"] for s in signals.values()} == {"2026-11-13"}
    rep = replay.run_replay(config, tmp_path)
    assert rep["last_day"] == "2026-11-13" and rep["sessions"] == len(loaded.dates)


# --- replay invariants ----------------------------------------------------------------------

def test_window_and_warmup(rep):
    assert rep["sessions"] == 120
    assert (rep["first_day"], rep["last_day"]) == ("2026-05-27", "2026-11-13")
    assert rep["evaluated"] + rep["missing_regime"] == rep["sessions"]
    assert rep["regimes"]["missing"] == rep["missing_regime"]
    assert sum(rep["regimes"].values()) == rep["sessions"]


def test_every_entry_is_closed_or_still_open(rep):
    buys = [f for f in rep["fills"] if f["side"] == "BUY"]
    assert sum(rep["entries_by_regime"].values()) == len(buys)
    assert sum(rep["entries_approved_by_regime"].values()) == len(buys) + rep["gap_cancelled"]
    assert len(buys) == len(rep["trades"]) + len(rep["open_positions"])


def test_every_sell_closes_a_real_entry(rep):
    buy_ids = {f["approval_id"] for f in rep["fills"] if f["side"] == "BUY"}
    sells = [f for f in rep["fills"] if f["side"] == "SELL"]
    assert sells
    assert all(f["trade_id"] in buy_ids for f in sells)


def test_ledger_reconciles(rep):
    open_mark = sum(p["shares"] * (p["last_close"] - p["entry_price"])
                    for p in rep["open_positions"])
    assert rep["final_equity"] == pytest.approx(
        rep["start_equity"] + rep["realized_pnl"] - rep["fees_paid"] + open_mark)
    assert rep["total_return_pct"] == pytest.approx(
        (rep["final_equity"] / rep["start_equity"] - 1) * 100)


def test_trade_arithmetic(rep):
    assert rep["trades"]
    for t in rep["trades"]:
        assert t["pnl_net"] == pytest.approx(t["pnl_gross"] - t["fees"])
        assert math.isfinite(t["r_multiple"])
    assert sum(t["pnl_gross"] for t in rep["trades"]) == pytest.approx(rep["realized_pnl"])
    open_fees = sum(p["entry_fees"] + p["exit_fees"] for p in rep["open_positions"])
    assert sum(t["fees"] for t in rep["trades"]) + open_fees == pytest.approx(rep["fees_paid"])


def test_trades_are_grouped_consistently(rep):
    assert sum(s["trades"] for s in rep["by_exit"].values()) == rep["overall"]["trades"]
    assert sum(s["trades"] for s in rep["by_symbol"].values()) == rep["overall"]["trades"]
    assert list(rep["by_market"]) == ["US"]


def test_risk_rules_actually_fire(rep):
    fired = rep["risk_fired"]
    assert fired.get("verdict: APPROVE", 0) > 0
    assert not any(k.startswith("drawdown_ladder") and "dd >= 2%" in k for k in fired)
    assert "invalidation[0]:SPY below both moving averages" in fired
    assert rep["controls_seen"]["RUN"] == rep["evaluated"]


def test_drawdown_guard_is_persisted_and_stays_normal_below_4pct(rep):
    evaluated = [r for r in rep["rows"] if r["regime"] != "missing"]
    assert evaluated
    assert {r["dd_guard_phase"] for r in evaluated} == {"normal"}
    assert not any("cooldown" in k or "reduced" in k for k in rep["risk_fired"])


def test_replay_is_deterministic(config, rep):
    again = replay.run_replay(config, CAPTURE)
    assert json.dumps(again, sort_keys=True, default=str) == json.dumps(rep, sort_keys=True, default=str)


def test_report_has_the_required_sections(rep, config):
    text = replay.render(rep, config)
    for heading in ("## Headline", "## Regime", "## Rule firing, `config/risk.yaml`",
                    "## Rule firing, entry screen", "## Flags", "## Findings", "## Trades"):
        assert heading in text
    assert "never fired" in text
    assert "fired on more than half" in text
