import json
import math
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import nlv
import trade_journal

SGT = ZoneInfo("Asia/Singapore")


def _run_record(state: Path, session: str, when: str, total_asset: str,
                run: str = "daily_review", mode: str = "live") -> Path:
    folder = Path(state) / "run_records" / session / run / mode
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "work_started.json").write_text(json.dumps({"run": run, "session_date": session,
                                                          "mode": mode, "actual_sgt": when}))
    (folder / "cash-1.json").write_text(json.dumps(
        {"ret_code": 0, "data": {"total_asset": total_asset, "balance": total_asset}}))
    return folder


def _raw_cash(raw_root: Path, session: str, total_asset: float) -> None:
    folder = Path(raw_root) / session
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "broker_cash.json").write_text(json.dumps(
        {"acc_id": "9900001", "ret_code": 0, "data": {"total_asset": total_asset, "cash": total_asset}}))


def _raw_positions(raw_root: Path, session: str, rows: list[dict]) -> None:
    folder = Path(raw_root) / session
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "broker_positions.json").write_text(json.dumps({"ret_code": 0, "data": {"positions": rows}}))


def _equity(logs: Path, session: str, when: str, equity: float, source: str = "broker") -> None:
    trade_journal.append_equity({"ts_sgt": when, "session_date": session, "run": "daily_review",
                                 "equity": equity, "cash": equity, "source": source,
                                 "peak_equity": equity, "dd_pct": 0.0, "risk_multiplier": 1.0,
                                 "control_state": "RUN"}, logs_dir=logs)


def _fill(logs: Path, session: str, ticker: str = "GLD") -> None:
    trade_journal.append_fills([{"ts_sgt": f"{session}T23:00:00+08:00", "session_date": session,
                                 "ticker": ticker, "side": "BUY", "filled_qty": "1",
                                 "fill_price": "100", "test_fire": True}], logs_dir=logs)


def test_reply_value_accepts_documented_shapes():
    assert nlv.reply_value({"data": {"total_asset": "100000.614"}}) == 100000.614
    assert nlv.reply_value({"data": {"total_asset": 100000.0}}) == 100000.0
    assert nlv.reply_value({"total_asset": 7}) == 7.0
    assert nlv.reply_value({"data": {"total_asset": True}}) is None
    assert nlv.reply_value({"data": {"total_asset": "n/a"}}) is None
    assert nlv.reply_value({"data": {}}) is None


def test_capture_at_or_after_the_close_is_the_closing_nlv(config, tmp_path):
    _run_record(tmp_path, "2026-11-19", "2026-11-20T12:14:10+08:00", "100000.614")
    row = nlv.close_row(config, tmp_path, tmp_path / "logs", tmp_path / "raw", date(2026, 11, 19))
    assert row["status"] == "broker_close"
    assert row["nlv"] == pytest.approx(100000.614)
    assert row["after_close"] is True
    assert row["captured_sgt"] == "2026-11-20T12:14:10+08:00"
    assert row["evidence"][0].replace("\\", "/").endswith(
        "2026-11-19/daily_review/live/cash-1.json")


def test_capture_before_the_close_is_not_a_closing_nlv(config, tmp_path):
    _run_record(tmp_path, "2026-11-19", "2026-11-20T03:00:00+08:00", "100000.614")
    logs = tmp_path / "logs"
    _fill(logs, "2026-11-19")
    row = nlv.close_row(config, tmp_path, logs, tmp_path / "raw", date(2026, 11, 19))
    assert row["status"] == "missing"
    assert row["nlv"] is None


def test_equity_journal_broker_row_is_a_capture(config, tmp_path):
    logs = tmp_path / "logs"
    _equity(logs, "2026-11-19", "2026-11-20T06:00:00+08:00", 100000.614)
    row = nlv.close_row(config, tmp_path / "state", logs, tmp_path / "raw", date(2026, 11, 19))
    assert row["status"] == "broker_close"
    assert row["nlv"] == pytest.approx(100000.614)


def test_untimed_cash_is_used_only_when_flat_and_without_fills(config, tmp_path):
    raw = tmp_path / "raw"
    _raw_cash(raw, "2026-11-18", 100000.0)
    _raw_positions(raw, "2026-11-18", [])
    row = nlv.close_row(config, tmp_path / "state", tmp_path / "logs", raw, date(2026, 11, 18))
    assert row["status"] == "broker_cash_only"
    assert row["nlv"] == 100000.0
    assert row["captured_sgt"] is None
    assert "no positions and no fills" in row["note"]


def test_untimed_cash_with_open_positions_is_not_a_closing_nlv(config, tmp_path):
    raw = tmp_path / "raw"
    _raw_cash(raw, "2026-11-18", 100000.0)
    _raw_positions(raw, "2026-11-18", [{"symbol": "GLD", "qty": "6"}])
    row = nlv.close_row(config, tmp_path / "state", tmp_path / "logs", raw, date(2026, 11, 18))
    assert row["status"] == "starting_equity_flat"  # no fills through this session
    assert row["nlv"] == float(config.strategy["accounts"]["starting_equity_usd"])


def test_untimed_cash_with_fills_and_positions_is_missing(config, tmp_path):
    raw = tmp_path / "raw"
    _raw_cash(raw, "2026-11-18", 100000.0)
    _raw_positions(raw, "2026-11-18", [{"symbol": "GLD", "qty": "6"}])
    logs = tmp_path / "logs"
    _fill(logs, "2026-11-18")
    row = nlv.close_row(config, tmp_path / "state", logs, raw, date(2026, 11, 18))
    assert row["status"] == "missing"
    assert row["nlv"] is None


def test_starting_equity_only_before_any_fill(config, tmp_path):
    row = nlv.close_row(config, tmp_path / "state", tmp_path / "logs", tmp_path / "raw", date(2026, 11, 17))
    assert row["status"] == "starting_equity_flat"
    assert row["nlv"] == float(config.strategy["accounts"]["starting_equity_usd"])
    assert row["evidence"] == ["config/strategy.yaml", "logs/fills"]


def test_state_capture_with_matching_run_key(config, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "broker_cash.json").write_text(json.dumps(
        {"run_key": "2026-11-19:daily_review", "fetched_at": "2026-11-20T12:14:10+08:00",
         "data": {"total_asset": 100000.614}}))
    row = nlv.close_row(config, state, tmp_path / "logs", tmp_path / "raw", date(2026, 11, 19))
    assert row["status"] == "broker_close"
    assert row["nlv"] == pytest.approx(100000.614)
    other = nlv.close_row(config, state, tmp_path / "logs", tmp_path / "raw", date(2026, 11, 18))
    assert other["status"] == "starting_equity_flat"


def test_close_to_close_never_skips_a_missing_close():
    rows = [{"session_date": "2026-11-17", "nlv": 100.0},
            {"session_date": "2026-11-18", "nlv": None},
            {"session_date": "2026-11-19", "nlv": 101.0},
            {"session_date": "2026-11-20", "nlv": 102.0}]
    out = nlv.close_to_close(rows)
    assert [r["session_date"] for r in out] == ["2026-11-20"]
    assert out[0]["return"] == pytest.approx(102.0 / 101.0 - 1)


def test_sharpe_reports_daily_mean_and_sd():
    values = [0.0, 0.0, 0.00000614]
    stats = nlv.sharpe_stats([{"session_date": f"s{i}", "return": v} for i, v in enumerate(values)])
    mean = sum(values) / len(values)
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))
    assert stats["n"] == 3
    assert stats["risk_free_rate"] == 0.0
    assert stats["sd_ddof"] == 1
    assert stats["mean"] == pytest.approx(mean)
    assert stats["sd"] == pytest.approx(sd)
    assert stats["sharpe_daily"] == pytest.approx(mean / sd)
    assert stats["sharpe_annualised"] == pytest.approx(mean / sd * math.sqrt(252))


def test_sharpe_is_missing_with_fewer_than_two_returns_or_zero_volatility():
    assert nlv.sharpe_stats([])["sharpe_daily"] == "missing"
    flat = nlv.sharpe_stats([{"session_date": "a", "return": 0.0}, {"session_date": "b", "return": 0.0}])
    assert flat["mean"] == 0.0 and flat["sd"] == 0.0
    assert flat["sharpe_daily"] == "missing"


def test_window_sessions_waits_for_the_close(config):
    before_close = datetime(2026, 11, 20, 4, 0, tzinfo=SGT)
    assert nlv.window_sessions(config, before_close) == [date(2026, 11, 17), date(2026, 11, 18)]
    after_close = datetime(2026, 11, 20, 5, 30, tzinfo=SGT)
    assert nlv.window_sessions(config, after_close)[-1] == date(2026, 11, 19)
    weekend = datetime(2026, 11, 22, 12, 0, tzinfo=SGT)
    assert nlv.window_sessions(config, weekend) == [date(2026, 11, 17), date(2026, 11, 18),
                                                    date(2026, 11, 19), date(2026, 11, 20)]


def test_build_backfills_the_window(config, tmp_path):
    state, logs, raw = tmp_path / "state", tmp_path / "logs", tmp_path / "raw"
    _run_record(state, "2026-11-19", "2026-11-20T12:14:10+08:00", "100000.614")
    _run_record(state, "2026-11-20", "2026-11-21T09:01:25+08:00", "100000.614")
    _raw_cash(raw, "2026-11-18", 100000.0)
    _raw_positions(raw, "2026-11-18", [])
    doc = nlv.build(config, state, logs, raw, datetime(2026, 11, 21, 12, 0, tzinfo=SGT))
    assert [row["session_date"] for row in doc["sessions"]] == \
        ["2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"]
    assert [row["status"] for row in doc["sessions"]] == \
        ["starting_equity_flat", "broker_cash_only", "broker_close", "broker_close"]
    assert [row["nlv"] for row in doc["sessions"][:2]] == [100000.0, 100000.0]
    assert [row["nlv"] for row in doc["sessions"][2:]] == [pytest.approx(100000.614)] * 2
    assert len(doc["returns"]) == 3
    assert doc["missing"] == []
    assert doc["sharpe"]["n"] == 3


def test_build_reports_a_gap_instead_of_bridging_it(config, tmp_path):
    state, logs, raw = tmp_path / "state", tmp_path / "logs", tmp_path / "raw"
    _fill(logs, "2026-11-19")
    _run_record(state, "2026-11-20", "2026-11-21T09:01:25+08:00", "100000.614")
    doc = nlv.build(config, state, logs, raw, datetime(2026, 11, 21, 12, 0, tzinfo=SGT))
    statuses = {row["session_date"]: row["status"] for row in doc["sessions"]}
    assert statuses["2026-11-17"] == "starting_equity_flat"
    assert statuses["2026-11-18"] == "starting_equity_flat"
    assert statuses["2026-11-19"] == "missing"
    assert statuses["2026-11-20"] == "broker_close"
    assert doc["missing"] == ["2026-11-19"]
    assert [r["session_date"] for r in doc["returns"]] == ["2026-11-18"]
