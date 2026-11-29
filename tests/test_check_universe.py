import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_universe as cu  # noqa: E402


def make_snap(code, name, price, mcap, status="NORMAL"):
    return {"code": code, "name": name, "last_price": price, "total_market_val": mcap, "sec_status": status}


def make_kline(name, n, end_date=20260630):
    bars = [
        {"name": name, "date": end_date - (n - 1) + i, "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5, "volume": 1000}
        for i in range(n)
    ]
    return ("synthetic.txt", {"data": {"kline_list": bars}})


def test_thresholds_parsed_from_risk_yaml():
    risk = cu.load_yaml(ROOT / "config" / "risk.yaml")
    assert cu.parse_thresholds(risk) == (1.0, 500_000_000.0)


def test_thresholds_reject_unparseable():
    with pytest.raises(ValueError):
        cu.parse_thresholds({"competition_rules": {"instruments": "no numbers here"}})


def test_symbol_format():
    assert cu.symbol_ok("V")
    assert cu.symbol_ok("GOOGL")
    assert not cu.symbol_ok("spy")
    assert not cu.symbol_ok("US.SPY")
    assert not cu.symbol_ok("TOOLONGTICKER")


def test_norm_name():
    assert cu.norm_name("The Technology Select Sector SPDR\u00ae Fund") == cu.norm_name(
        "The Technology Select Sector SPDR Fund"
    )


def test_evaluate_all_pass():
    universe = ["AAA", "BBB"]
    snaps = [make_snap("US.AAA", "Alpha", 50.0, 1e9), make_snap("US.BBB", "Beta", 20.0, 2e9)]
    docs = [make_kline("Alpha", 130), make_kline("Beta", 125)]
    rows, errors = cu.evaluate(universe, snaps, docs, 1.0, 5e8, 120)
    assert errors == []
    assert [r["bars"] for r in rows] == [130, 125]
    assert all(not r["fails"] for r in rows)


def test_evaluate_flags_problems():
    universe = ["AAA", "BBB", "CCC"]
    snaps = [
        make_snap("US.AAA", "Alpha", 0.5, 1e9),
        make_snap("US.BBB", "Beta", 20.0, 4e8, status="SUSPENDED"),
    ]
    docs = [make_kline("Alpha", 50), make_kline("Beta", 200)]
    rows, errors = cu.evaluate(universe, snaps, docs, 1.0, 5e8, 120)
    by_t = {r["ticker"]: r for r in rows}
    assert "price <= 1 USD" in by_t["AAA"]["fails"]
    assert "50 bars < 120" in by_t["AAA"]["fails"]
    assert any("sec_status" in f for f in by_t["BBB"]["fails"])
    assert "market cap below floor" in by_t["BBB"]["fails"]
    assert by_t["CCC"]["fails"] == ["missing in snapshot"]
    assert any("snapshot missing" in e for e in errors)


def test_evaluate_flags_duplicate_universe_and_extra_code():
    universe = ["AAA", "AAA"]
    snaps = [make_snap("US.AAA", "Alpha", 50.0, 1e9), make_snap("US.ZZZ", "Zeta", 30.0, 1e9)]
    rows, errors = cu.evaluate(universe, snaps, [make_kline("Alpha", 200)], 1.0, 5e8, 120)
    assert any("duplicates" in e for e in errors)
    assert any("outside universe" in e for e in errors)
    assert all(not r["fails"] for r in rows)


def test_evaluate_flags_stale_and_unsorted_bars():
    universe = ["AAA"]
    snaps = [make_snap("US.AAA", "Alpha", 50.0, 1e9)]
    stale = [make_kline("Alpha", 200)[1] for _ in range(1)][0]
    fresh = make_kline("Beta", 200)[1]
    fresh["data"]["kline_list"][-1]["date"] += 1
    rows, _ = cu.evaluate(universe, snaps, [("s.txt", stale), ("f.txt", fresh)], 1.0, 5e8, 120)
    assert any("!= latest" in f for f in rows[0]["fails"])

    unsorted = make_kline("Alpha", 200)[1]
    unsorted["data"]["kline_list"][10]["date"] = unsorted["data"]["kline_list"][11]["date"]
    rows, _ = cu.evaluate(universe, snaps, [("u.txt", unsorted)], 1.0, 5e8, 120)
    assert "bar dates not strictly increasing" in rows[0]["fails"]


def test_delay_bounds():
    readings = {
        "readings": [
            {"before": "2026-11-17T18:26:12.946Z", "data_time": "2026-11-17T18:26:20.217Z", "after": "2026-11-17T18:26:29.682Z"},
            {"before": "2026-11-17T18:27:30.000Z", "data_time": "2026-11-17T18:27:00.000Z", "after": "2026-11-17T18:27:40.000Z"},
        ]
    }
    d = cu.delay_bounds(readings)
    assert d[0]["lower_s"] == 0.0
    assert d[0]["upper_s"] == pytest.approx(9.465)
    assert d[1]["lower_s"] == pytest.approx(30.0)
    assert d[1]["upper_s"] == pytest.approx(40.0)


def test_real_snapshot_and_klines_pass():
    strategy = cu.load_yaml(ROOT / "config" / "strategy.yaml")
    risk = cu.load_yaml(ROOT / "config" / "risk.yaml")
    min_price, min_mcap = cu.parse_thresholds(risk)
    base = ROOT / "data" / "market_data" / "2026-11-17"
    import json

    with (base / "snapshot.txt").open(encoding="utf-8") as f:
        snap_items = json.load(f)["data"]["snapshot_list"]
    docs = []
    for path in sorted((base / "klines").glob("*.txt")):
        with path.open(encoding="utf-8") as f:
            docs.append((path.name, json.load(f)))

    rows, errors = cu.evaluate(strategy["universe"], snap_items, docs, min_price, min_mcap, 120)
    assert errors == []
    assert len(rows) == len(strategy["universe"]) == 33
    assert all(not r["fails"] for r in rows), [r for r in rows if r["fails"]]
