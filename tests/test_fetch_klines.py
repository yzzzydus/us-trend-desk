import json
import subprocess
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

import fetch_klines as fk
import market_data as md
from conftest import write_raw
from desk_common import MissingData, session_date

NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
NY = ZoneInfo("America/New_York")
DAY = datetime(2026, 11, 16, 14, 30, tzinfo=timezone.utc)


def row(when, close=100.0):
    return {"time_key": int(when.timestamp() * 1000), "open_price": close - 1, "high_price": close + 1,
            "low_price": close - 2, "close_price": close, "volume": 1e6, "turnover": 1e8}


def fake_run(rows, code=0, stderr=""):
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, code, stdout=json.dumps({"kline_list": rows}), stderr=stderr)
    return run


def test_rows_of_unwraps_shapes():
    assert fk.rows_of([{"a": 1}]) == [{"a": 1}]
    assert fk.rows_of({"kline_list": [1]}) == [1]
    assert fk.rows_of({"data": {"kline_list": [2]}}) == [2]
    assert fk.rows_of({"data": {"items": [3]}}) == [3]
    with pytest.raises(MissingData, match="no kline_list"):
        fk.rows_of({"data": {}})
    with pytest.raises(MissingData, match="ret_code -1"):
        fk.rows_of({"ret_code": -1, "ret_msg": "bad"})


def test_normalise_converts_fields_and_ny_date():
    rows = [row(DAY), row(DAY.replace(day=17))]
    bars = fk.normalise(rows, "SPY Name", NY)
    assert [b["date"] for b in bars] == [20261116, 20261117]
    assert bars[0]["name"] == "SPY Name"
    assert bars[0]["open"] == 99.0 and bars[0]["close"] == 100.0 and bars[0]["volume"] == 1e6
    with pytest.raises(MissingData, match="sorted"):
        fk.normalise([row(DAY.replace(day=17)), row(DAY)], "SPY Name", NY)
    no_close = row(DAY)
    del no_close["close_price"]
    with pytest.raises(MissingData, match="no numeric close"):
        fk.normalise([no_close], "SPY Name", NY)


def test_main_writes_ingestable_raw_files(tmp_path, config, monkeypatch, capsys):
    raw = tmp_path / "raw"
    write_raw(raw, config, NOW, session_date(NOW, config.strategy))
    rows = [row(DAY), row(DAY.replace(day=17)), row(DAY.replace(day=15, month=11))]
    monkeypatch.setattr(fk.subprocess, "run", fake_run(sorted(rows, key=lambda r: r["time_key"])))
    args = ["--raw-dir", str(raw), "--now", NOW.isoformat(), "--tickers", "SPY,QQQ", "--cli", "fake"]
    assert fk.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["written"] == ["SPY", "QQQ"] and out["failed"] == []
    doc = json.loads((raw / "klines" / "SPY.json").read_text())
    assert doc["ret_code"] == 0 and len(doc["data"]["kline_list"]) == 3
    market = md.ingest(raw, ["SPY", "QQQ"], session_date(NOW, config.strategy))
    assert market["missing"] == []
    assert [b["date"] for b in market["bars"]["SPY"]] == ["2026-11-15", "2026-11-16", "2026-11-17"]


def test_main_reports_missing_cli_and_snapshot(tmp_path, config, monkeypatch, capsys):
    monkeypatch.setattr(fk, "cli_path", lambda explicit=None: None)
    raw = tmp_path / "raw"
    assert fk.main(["--raw-dir", str(raw), "--now", NOW.isoformat()]) == 3
    assert "missing: moomoo CLI" in capsys.readouterr().out
    monkeypatch.setattr(fk, "cli_path", lambda explicit=None: "fake")
    assert fk.main(["--raw-dir", str(raw), "--now", NOW.isoformat()]) == 3
    assert "snapshot required" in capsys.readouterr().out


def test_main_keeps_going_when_one_call_fails(tmp_path, config, monkeypatch, capsys):
    raw = tmp_path / "raw"
    write_raw(raw, config, NOW, session_date(NOW, config.strategy))

    def run(cmd, **kwargs):
        if "US.SPY" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not logged in")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"kline_list": [row(DAY)]}), stderr="")

    monkeypatch.setattr(fk.subprocess, "run", run)
    args = ["--raw-dir", str(raw), "--now", NOW.isoformat(), "--tickers", "SPY,QQQ", "--cli", "fake"]
    assert fk.main(args) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["written"] == ["QQQ"]
    assert out["failed"] and "SPY" in out["failed"][0] and "not logged in" in out["failed"][0]
