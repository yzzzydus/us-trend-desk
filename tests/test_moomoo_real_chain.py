"""Capture -> normalise -> preview on the verbatim Moomoo replies saved 2026-11-20.

tests/fixtures/moomoo_real/ holds copies of state/run_records/2026-11-20/us_open/dry/
(snapshot, account, cash, positions and five kline replies) exactly as the tools returned
them: kline rows carry open_price/high_price/low_price/close_price, never short aliases.
No cloud seat is called; Scout and Skeptic are stubbed and, on this real data, are never
reached because SPY closed below both regime averages on 2026-11-19.
"""

import copy
import json
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import automation_run
import local_ops
import market_data as md
import premarket
import run_cycle
import scheduled_run as runner
import seat_call
from desk_common import MissingData
from load_config import Config

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "moomoo_real"
SESSION = date(2026, 11, 20)
SESSION_TEXT = SESSION.isoformat()
TICKERS = ["SPY", "AAPL", "NVDA", "HD", "WMT"]
SPY_BELOW_BOTH = "regime.below_both"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def capture_time() -> datetime:
    items = fixture("snapshot.json")["data"]["snapshot_list"]
    return datetime.fromtimestamp(max(i["update_time"] for i in items) / 1000, timezone.utc) + timedelta(seconds=30)


def trimmed(config) -> Config:
    strategy = copy.deepcopy(config.strategy)
    strategy["universe"] = list(TICKERS)
    return Config(strategy=strategy, risk=config.risk, account_id=config.account_id)


@pytest.fixture
def desk(tmp_path, monkeypatch, config):
    state, raw = tmp_path / "state", tmp_path / "raw"
    now = capture_time()
    cfg = trimmed(config)
    monkeypatch.setattr(runner, "STATE_DIR", state)
    monkeypatch.setattr(runner, "utc_now", lambda: now)
    monkeypatch.setattr(runner, "invoke", Mock(return_value=(0, {"status": "completed"})))
    monkeypatch.setenv("FTSD_SESSION_DATE", SESSION_TEXT)
    assert md.session_date(now, cfg.strategy) == SESSION

    def stage(run_name: str):
        """Queue account -> broker and stop with the market requests pending."""
        mode = "live" if run_name == "pre_market" else "dry"
        identity = {"run": run_name, "session_date": SESSION_TEXT, "mode": mode}
        folder = state / "run_records" / SESSION_TEXT / run_name / mode
        folder.mkdir(parents=True)
        shutil.copyfile(FIXTURES / "account.json", folder / "account-1.json")
        plan = {"identity": identity, "raw_dir": str(raw)}
        runner.queue(plan, "account",
                     [runner.request(folder, "account", "sim_trade_account_list", {}, now)], folder)
        code, out = runner.advance(identity, folder, cfg, now)
        assert code == 0 and out["status"] == "capture_required"
        for request, source in zip(out["requests"], ("cash.json", "positions.json")):
            shutil.copyfile(FIXTURES / source, request["save_to"])
        code, out = runner.advance(identity, folder, cfg, now)
        assert code == 0 and [r["name"] for r in out["requests"]] == \
            ["snapshot"] + [f"bars_{t}" for t in TICKERS]
        return identity, folder, out

    def finish(identity, folder, out):
        for request in out["requests"]:
            source = "snapshot.json" if request["name"] == "snapshot" \
                else f"bars_{request['name'].removeprefix('bars_')}.json"
            shutil.copyfile(FIXTURES / source, request["save_to"])
        return runner.advance(identity, folder, cfg, now)

    return SimpleNamespace(state=state, raw=raw, now=now, config=cfg, stage=stage, finish=finish)


def preview(desk, tmp_path, run_name: str):
    (desk.state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
    paths = run_cycle.Paths(state=desk.state, logs=tmp_path / "logs", raw=desk.raw,
                            dashboard=tmp_path / "dashboard", bars_cache=desk.state / "market_data")
    return run_cycle.cycle(run_name, dry_run=True, config=desk.config, now=desk.now,
                           tickers=list(TICKERS), paths=paths, log=lambda _: None)


def test_pre_market_capture_normalise_preview(desk, tmp_path, monkeypatch):
    identity, folder, out = desk.stage("pre_market")
    code, out = desk.finish(identity, folder, out)
    assert code == out["execute_exit_code"] == out["finish_exit_code"] == 0
    assert runner.invoke.call_args_list[0].args[0] == "execute"
    (desk.state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")

    calls = []
    monkeypatch.setattr(local_ops, "start_report", lambda run, now=None, config=None: {
        "run": run, "session_date": SESSION_TEXT, "trading_day": True, "alerts": []})
    monkeypatch.setattr(local_ops, "slack", lambda text: {"posted": False, "error": "test"})
    monkeypatch.setattr(premarket, "STATE_DIR", desk.state)
    monkeypatch.setattr(premarket, "load_config", lambda: desk.config)

    def fake_cycle(run, *, dry_run, now=None, session_day=None):
        paths = run_cycle.Paths(state=desk.state, logs=tmp_path / "logs", raw=desk.raw,
                                dashboard=tmp_path / "dashboard",
                                bars_cache=desk.state / "market_data")
        return run_cycle.cycle(run, dry_run=dry_run, config=desk.config, now=now,
                               tickers=list(TICKERS), paths=paths, log=calls.append), "", Path("x")

    monkeypatch.setattr(local_ops, "run_cycle", fake_cycle)
    seat = Mock(side_effect=AssertionError("no cloud seat on this data"))
    monkeypatch.setattr(seat_call, "run_seat", seat)

    assert premarket.run(desk.now, dry_run=False) == 0
    seat.assert_not_called()
    plan = json.loads((desk.state / "plan.json").read_text(encoding="utf-8"))
    assert plan["status"] == "no_candidates"
    assert plan["candidates"] == []
    assert any("no ticker passed the technical gate" in alert for alert in plan["alerts"])

    screen = json.loads((desk.state / "candidates.json").read_text(encoding="utf-8"))
    rows = {row["ticker"]: row for row in screen["rows"]}
    by_code = {item["code"]: item for item in fixture("snapshot.json")["data"]["snapshot_list"]}
    assert screen["missing"] == [] and list(rows) == TICKERS
    assert rows["WMT"]["technical_score"] == 4  # real 2026-11-19 bars
    assert rows["WMT"]["rule_fired"] == SPY_BELOW_BOTH
    for ticker in TICKERS:
        assert rows[ticker]["last_price"] == by_code[f"US.{ticker}"]["last_price"]


def test_us_open_capture_normalise_preview_with_mocked_seats(desk, tmp_path):
    identity, folder, out = desk.stage("us_open")
    code, out = desk.finish(identity, folder, out)
    assert code == 0 and out["status"] == "completed"

    scores = {t: {"score": 1, "label": "SOFT", "sources": ["mock"], "as_of": desk.now.isoformat(),
                  "reason": "mock scout", "next_earnings_sessions": None} for t in TICKERS}
    (desk.state / "catalysts.json").write_text(
        json.dumps({"session_date": SESSION_TEXT, "scores": scores}), encoding="utf-8")
    (desk.state / "skeptic.json").write_text(json.dumps(
        {"session_date": SESSION_TEXT, "run": "pre_market",
         "votes": {"WMT": {"vote": "BUY", "reason": "mock skeptic"}}}), encoding="utf-8")

    assert preview(desk, tmp_path, "us_open") == 0
    screen = json.loads((desk.state / "candidates.json").read_text(encoding="utf-8"))
    rows = {row["ticker"]: row for row in screen["rows"]}
    assert screen["missing"] == [] and screen["stale"] == []
    assert rows["WMT"]["rule_fired"] == SPY_BELOW_BOTH
    assert screen["skeptic"] == {"available": True, "votes": 1}
    assert json.loads((desk.state / "approved_orders.json").read_text(encoding="utf-8"))["orders_allowed"] is True


def test_capture_failure_with_modified_raw_reply_writes_checker_result(desk, monkeypatch, capsys):
    identity, folder, out = desk.stage("pre_market")
    for request in out["requests"]:
        source = "snapshot.json" if request["name"] == "snapshot" \
            else f"bars_{request['name'].removeprefix('bars_')}.json"
        shutil.copyfile(FIXTURES / source, request["save_to"])
    wmt = Path(out["requests"][-1]["save_to"])
    assert wmt.name == "bars_WMT-1.json"
    edited = json.loads(wmt.read_text(encoding="utf-8"))
    for row in edited["data"]["kline_list"]:
        row["open"], row["high"], row["low"], row["close"] = (
            row["open_price"], row["high_price"], row["low_price"], row["close_price"])
    wmt.write_text(json.dumps(edited), encoding="utf-8")
    (folder / "started.json").write_text(json.dumps(
        {**identity, "status": "started", "started_at": desk.now.isoformat(), "retry": False}),
        encoding="utf-8")

    monkeypatch.setattr(runner, "user_environment", lambda run: None)
    monkeypatch.setattr(runner, "load_config", lambda: desk.config)
    args = ["advance", "--run", "pre_market", "--session-date", SESSION_TEXT]
    assert runner.main(args) == 1
    capsys.readouterr()

    failed = json.loads((folder / "capture_failed.json").read_text(encoding="utf-8"))
    result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
    assert failed["status"] == "missing" and "modified" in failed["error"]
    assert result["status"] == "failed"
    assert all(result[k] == identity[k] for k in identity)
    assert "modified" in result["error"]

    checked = automation_run.check_result(folder, identity, "scheduled_run")
    assert checked["status"] == "failed" and "modified" in checked["error"]


def test_raw_reply_guard_rejects_aliases_and_legacy_documents():
    doc = fixture("bars_SPY.json")
    md.assert_raw_kline_reply(doc)
    assert md.completed_bars(md.parse_klines(doc, "SPDR S&P 500 ETF"), SESSION)[-1]["close"] == 715.87

    edited = copy.deepcopy(doc)
    edited["data"]["kline_list"][0]["open"] = edited["data"]["kline_list"][0]["open_price"]
    with pytest.raises(MissingData, match="was modified"):
        md.assert_raw_kline_reply(edited)

    legacy = copy.deepcopy(doc)
    for row in legacy["data"]["kline_list"]:
        row["open"], row["high"] = row.pop("open_price"), row.pop("high_price")
        row["low"], row["close"] = row.pop("low_price"), row.pop("close_price")
    with pytest.raises(MissingData, match="was modified"):
        md.assert_raw_kline_reply(legacy)
    assert md.completed_bars(md.parse_klines(legacy, None), SESSION)[-1]["close"] == 715.87

    broken = copy.deepcopy(doc)
    broken["data"]["kline_list"][0].pop("open_price")
    with pytest.raises(MissingData, match="has no open"):
        md.parse_klines(broken, None)
