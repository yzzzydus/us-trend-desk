import copy
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import scheduled_run as runner
from conftest import write_raw
from desk_common import MissingData

NOW = datetime.fromisoformat("2026-11-20T09:00:00+08:00")
IDENTITY = {"run": "daily_review", "session_date": "2026-11-19", "mode": "live"}


def put(path, doc):
    runner.automation_run.atomic_json(Path(path), doc)


@pytest.fixture
def setup(tmp_path, monkeypatch, config):
    state = tmp_path / "state"
    state.mkdir()
    folder = state / "run_records" / IDENTITY["session_date"] / IDENTITY["run"] / IDENTITY["mode"]
    folder.mkdir(parents=True)
    monkeypatch.setattr(runner, "STATE_DIR", state)
    monkeypatch.setenv("FTSD_SESSION_DATE", IDENTITY["session_date"])
    monkeypatch.setattr(runner, "user_environment", lambda run: None)
    monkeypatch.setattr(runner, "utc_now", lambda: NOW)
    monkeypatch.setattr(runner, "invoke", Mock(side_effect=AssertionError("unexpected lifecycle call")))
    monkeypatch.setattr(runner.time, "sleep", Mock())
    raw = tmp_path / "raw"
    write_raw(raw, config, NOW, date.fromisoformat(IDENTITY["session_date"]))
    account = {"account_id": config.account_id, "account_title": runner.ACCOUNT_TITLE,
               "account_type": 2, "market_id": runner.US_ACCOUNT_MARKET}
    plan = {"identity": IDENTITY, "raw_dir": str(raw)}
    return SimpleNamespace(state=state, folder=folder, raw=raw, account=account, plan=plan)


def test_account_before_broker_then_market_then_execute(setup, config, monkeypatch):
    s = setup
    out = runner.queue(s.plan, "account", [runner.request(s.folder, "account", "sim_trade_account_list", {}, NOW)], s.folder)
    put(out["requests"][0]["save_to"], {"ret_code": 0, "data": {"accounts": [s.account]}})
    code, out = runner.advance(IDENTITY, s.folder, config, NOW)
    assert code == 0
    assert [r["tool"] for r in out["requests"]] == ["mcp__moomoo__sim_trade_cash_info", "mcp__moomoo__sim_trade_position_list"]
    assert all(r["arguments"]["acc_id"] == config.account_id for r in out["requests"])
    put(out["requests"][0]["save_to"], {"ret_code": 0, "data": {"cash": 100000, "total_asset": 100000}})
    put(out["requests"][1]["save_to"], {"ret_code": 0, "data": {"position_list": []}})
    code, out = runner.advance(IDENTITY, s.folder, config, NOW)
    assert code == 0
    assert [r["name"] for r in out["requests"]] == ["snapshot"]
    snapshot = json.loads(next(s.raw.glob("snapshot_*.json")).read_text())
    put(out["requests"][0]["save_to"], snapshot)
    runner.invoke.side_effect = [(0, {"status": "done"}), (0, {"status": "completed"})]
    code, out = runner.advance(IDENTITY, s.folder, config, NOW)
    assert code == out["execute_exit_code"] == out["finish_exit_code"] == 0
    assert [call.args[0] for call in runner.invoke.call_args_list] == ["execute", "finish"]
    assert "check --run daily_review --session-date 2026-11-19" in out["checker_command"]
    assert json.loads((s.state / "broker_cash.json").read_text())["run_key"] == "2026-11-19:daily_review"
    with pytest.raises(MissingData, match="recognized capture phase"):
        runner.advance(IDENTITY, s.folder, config, NOW)
    assert runner.invoke.call_count == 2


@pytest.mark.parametrize("field,value", [("account_id", "9900002"), ("account_type", 1),
                                          ("market_id", 1), ("account_title", "Wrong")])
def test_account_mismatch_stops_before_queries(setup, config, field, value):
    row = {**setup.account, field: value}
    with pytest.raises(MissingData):
        runner.account_row({"ret_code": 0, "data": {"accounts": [row]}}, config)
    runner.invoke.assert_not_called()


@pytest.mark.parametrize("marker", ["work_started.json", "completed.json"])
def test_no_work_replay(setup, config, marker):
    put(setup.folder / "capture_plan.json", setup.plan)
    put(setup.folder / marker, {})
    with pytest.raises(MissingData, match="no replay"):
        runner.advance(IDENTITY, setup.folder, config, NOW)
    runner.invoke.assert_not_called()


def test_only_failed_query_retried_with_configured_delay(setup, config):
    s = setup
    plan = {**s.plan, "account": s.account}
    requests = runner.broker_requests(plan, s.folder, NOW)
    runner.queue(plan, "broker", requests, s.folder)
    put(requests[0]["save_to"], {"ret_code": 0, "data": {"cash": 1, "total_asset": 1}})
    put(requests[1]["save_to"], {"ret_code": 429, "ret_msg": "rate limited"})
    assert runner.consume(plan, s.folder, config, NOW) is False
    assert [r["name"] for r in plan["requests"]] == ["positions"]
    assert plan["requests"][0]["attempt"] == 2
    assert "cash" in plan["responses"]
    runner.time.sleep.assert_called_once_with(config.strategy["data"]["retry"]["backoff_seconds"][0])


def test_denial_is_not_retried(setup, config):
    req = runner.request(setup.folder, "account", "sim_trade_account_list", {}, NOW)
    plan = {**setup.plan, "requests": [req], "phase": "account"}
    put(req["save_to"], {"ret_code": 403, "ret_msg": "permission denied"})
    with pytest.raises(MissingData):
        runner.consume(plan, setup.folder, config, NOW)
    runner.time.sleep.assert_not_called()


def test_stale_broker_rejected(setup, config):
    plan = {**setup.plan, "account": setup.account, "responses": {}}
    for name, data in [("cash", {"cash": 1, "total_asset": 1}), ("positions", {"position_list": []})]:
        path = setup.folder / f"{name}.json"
        put(path, {"ret_code": 0, "data": data})
        plan["responses"][name] = {"path": str(path), "issued_at": (NOW - timedelta(days=1)).isoformat()}
    with pytest.raises(MissingData, match="stale"):
        runner.normalize_broker(plan, NOW, config)
    assert not (setup.state / "broker_cash.json").exists()


def test_no_finish_after_execute_failure(setup, monkeypatch, config):
    monkeypatch.setattr(runner.broker_snapshot, "require_fresh", Mock())
    runner.invoke.side_effect = [(1, {"status": "failed"})]
    code, out = runner.execute(IDENTITY, setup.raw, runner.market_data.latest_snapshot(setup.raw), config)
    assert code == 1 and "finish_exit_code" not in out
    runner.invoke.assert_called_once_with("execute", IDENTITY)


@pytest.mark.parametrize("status,exit_code", [("completed", 0), ("started", 1)])
def test_start_never_takes_over(setup, status, exit_code, capsys):
    runner.invoke.side_effect = [(exit_code, {"status": status})]
    assert runner.main(["start", "--run", "daily_review"]) == exit_code
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == status
    assert out["checker_command"].endswith("--session-date 2026-11-19")
    assert not (setup.folder / "capture_plan.json").exists()


def test_start_has_no_historical_override(setup):
    with pytest.raises(SystemExit):
        runner.main(["start", "--run", "daily_review", "--session-date", "2026-11-19"])
    runner.invoke.assert_not_called()


def test_missing_capture_returns_checker(setup, config, capsys):
    code = runner.main(["advance", "--run", "daily_review", "--session-date", IDENTITY["session_date"]])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["exit_code"] == 1
    assert out["checker_command"].endswith("--session-date 2026-11-19")


def test_windows_user_only_environment(monkeypatch):
    class Key:
        def __enter__(self): return self
        def __exit__(self, *args): pass
    registry = SimpleNamespace(HKEY_CURRENT_USER="HKCU", REG_SZ=1, REG_EXPAND_SZ=2,
                               OpenKey=Mock(return_value=Key()),
                               QueryValueEx=Mock(return_value=("user-test-only", 1)))
    monkeypatch.setitem(sys.modules, "winreg", registry)
    for name in ("FTSD_SESSION_DATE", "FTSD_VALIDATION", "QODER_PAT", "SLACK_WEBHOOK_URL"):
        monkeypatch.setenv(name, "inherited-test-only")
    monkeypatch.delenv("FTSD_VALIDATION")
    runner.user_environment("us_open")
    assert "QODER_PAT" not in os.environ and "FTSD_VALIDATION" not in os.environ
    assert "FTSD_SESSION_DATE" not in os.environ
    assert os.environ["SLACK_WEBHOOK_URL"] == "user-test-only"
    registry.OpenKey.assert_called_once_with("HKCU", "Environment")


def test_validation_namespace_and_date_survive_the_environment_load(monkeypatch):
    class Key:
        def __enter__(self): return self
        def __exit__(self, *args): pass
    registry = SimpleNamespace(HKEY_CURRENT_USER="HKCU", REG_SZ=1, REG_EXPAND_SZ=2,
                               OpenKey=Mock(return_value=Key()),
                               QueryValueEx=Mock(return_value=("user-test-only", 1)))
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setenv("FTSD_VALIDATION", "rehearsal-test")
    monkeypatch.setenv("FTSD_SESSION_DATE", "2026-11-23")
    monkeypatch.setenv("QODER_PAT", "inherited-test-only")
    runner.user_environment("us_open")
    assert os.environ["FTSD_VALIDATION"] == "rehearsal-test"
    assert os.environ["FTSD_SESSION_DATE"] == "2026-11-23"
    assert "QODER_PAT" not in os.environ


def test_live_order_mode_requires_a_confirmed_account(setup, monkeypatch, capsys):
    import load_config
    from conftest import confirmed
    schedule = copy.deepcopy(runner.local_ops.load_schedule())
    schedule["runs"]["us_open"]["mode"] = "live"
    monkeypatch.setattr(runner.local_ops, "load_schedule", lambda: schedule)
    monkeypatch.setattr(runner, "load_config",
                        lambda: confirmed(load_config.load_config(), "unconfirmed"))
    assert runner.main(["start", "--run", "us_open"]) == 1
    assert "unconfirmed" in capsys.readouterr().out
    runner.invoke.assert_not_called()


@pytest.mark.parametrize("ret_code,attempt", [(403, 1), (429, 4)])
def test_failed_capture_cannot_be_replaced_and_advanced(setup, config, capsys, ret_code, attempt):
    s = setup
    put(s.folder / "started.json", {**IDENTITY, "status": "started", "started_at": NOW.isoformat()})
    req = runner.request(s.folder, "account", "sim_trade_account_list", {}, NOW)
    req["attempt"] = attempt
    runner.queue(s.plan, "account", [req], s.folder)
    put(req["save_to"], {"ret_code": ret_code, "ret_msg": "rate limited" if ret_code == 429 else "denied"})
    args = ["advance", "--run", "daily_review", "--session-date", IDENTITY["session_date"]]
    assert runner.main(args) == 1
    before = (s.folder / "capture_failed.json").read_bytes()
    put(req["save_to"], {"ret_code": 0, "data": {"accounts": [s.account]}})
    assert runner.main(args) == 1
    assert (s.folder / "capture_failed.json").read_bytes() == before
    assert "capture already failed" in capsys.readouterr().out
    runner.invoke.assert_not_called()


def test_same_second_capture_is_selected_not_old_snapshot(setup, config):
    s = setup
    old = next(s.raw.glob("snapshot_*.json"))
    doc = json.loads(old.read_text())
    doc["data"]["snapshot_list"][0]["volume"] = 42
    path = s.folder / "snapshot.json"
    put(path, doc)
    plan = {**s.plan, "responses": {"snapshot": {"path": str(path), "issued_at": NOW.isoformat()}}}
    captured = runner.save_market(plan, config)
    assert captured != old and runner.market_data.latest_snapshot(s.raw) == captured
    selected = json.loads(captured.read_text())
    assert selected["data"]["snapshot_list"][0]["volume"] == 42


def test_freshness_rechecked_after_market_io(setup, config, monkeypatch):
    s = setup
    plan = {**s.plan, "account": s.account, "broker_stamp": NOW.isoformat(), "responses": {}}
    runner.queue(plan, "market", [], s.folder)
    later = NOW + timedelta(minutes=config.strategy["data"]["max_quote_age_min"], seconds=1)
    monkeypatch.setattr(runner, "save_market", lambda plan, config: s.raw / "snapshot.json")
    monkeypatch.setattr(runner, "utc_now", lambda: later)
    code, out = runner.advance(IDENTITY, s.folder, config, NOW)
    assert code == 0 and out["status"] == "capture_required"
    assert [r["name"] for r in out["requests"]] == ["cash", "positions"]
    assert all(Path(r["save_to"]).name.startswith("refresh-") for r in out["requests"])
    assert all(r["issued_at"] == later.isoformat() for r in out["requests"])
    runner.invoke.assert_not_called()


def test_worker_entry_requires_current_broker_and_same_snapshot(setup, config, monkeypatch):
    snapshot = runner.market_data.latest_snapshot(setup.raw)
    check = Mock(side_effect=MissingData("stale broker"))
    monkeypatch.setattr(runner.broker_snapshot, "require_fresh", check)
    with pytest.raises(MissingData, match="stale broker"):
        runner.execute(IDENTITY, setup.raw, snapshot, config)
    check.assert_called_once_with(setup.state, "daily_review", NOW, config, "live")
    runner.invoke.assert_not_called()
    with pytest.raises(MissingData, match="snapshot changed"):
        runner.execute(IDENTITY, setup.raw, setup.raw / "not-selected.json", config)


def test_market_requests_use_the_production_bar_count_and_explicit_forward_adjustment(
        tmp_path, monkeypatch, config):
    from fetch_klines import NUM_BARS
    monkeypatch.setattr(runner, "STATE_DIR", tmp_path / "state")
    plan = {"identity": {"session_date": "2026-11-23"}, "raw_dir": str(tmp_path / "raw")}
    requests = runner.market_requests(plan, tmp_path / "folder", NOW, config)
    klines = [r for r in requests if r["tool"] == "mcp__moomoo__quote_cur_kline"]
    assert len(klines) == len(config.strategy["universe"])
    assert {r["arguments"]["autype"] for r in klines} == {1}
    assert {r["arguments"]["num"] for r in klines} == {NUM_BARS}


def test_lifecycle_children_receive_the_validation_namespace(monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen["args"] = args
        return SimpleNamespace(stdout='{"status": "admitted"}', returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setenv("FTSD_VALIDATION", "rehearsal-test")
    code, doc = runner.invoke("begin", {"run": "pre_market", "session_date": "2026-11-23", "mode": "live"})
    assert code == 0 and doc["status"] == "admitted"
    assert seen["args"][-2:] == ["--validation", "rehearsal-test"]


def test_lifecycle_children_have_no_namespace_in_production(monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen["args"] = args
        return SimpleNamespace(stdout='{"status": "admitted"}', returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.delenv("FTSD_VALIDATION", raising=False)
    runner.invoke("begin", {"run": "pre_market", "session_date": "2026-11-23", "mode": "live"})
    assert "--validation" not in seen["args"]
