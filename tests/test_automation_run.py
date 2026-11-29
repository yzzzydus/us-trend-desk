"""Automation contracts with synthetic artifacts, isolated roots and no external calls.

Orders are dry-only. Research stdout has status/session_date, not a run field;
its on-disk plan/advice carries the full identity. Completion must not accept a
'done' envelope whose exit code or embedded output contradicts success. No owner
token, mutex, takeover or replay is assumed. Real subprocesses below run only a
copied CLI in tmp_path, with its Slack/network/worker subprocess calls mocked.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import sys
import uuid
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import automation_run as automation
import desk_common
import load_config
import local_ops
import run_lifecycle


ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 11, 18)
NOW = datetime.fromisoformat("2026-11-19T01:35:00+08:00")
STAMP = desk_common.ts_sgt(NOW)
NAMESPACE = "automation-contract-tests"
REAL_SUBPROCESS_RUN = subprocess.run
RESULT_RUN_MODES = (("pre_market", "live"), ("us_open", "dry"), ("us_mid", "dry"),
                    ("us_close", "dry"), ("daily_review", "live"))
FAILURE_LABEL = f"US Trend Desk [validation:{NAMESPACE}]"


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def snapshot(root):
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in root.rglob("*") if path.is_file()}


def order_output(run="us_open"):
    return {"run": run, "session_date": DAY.isoformat(), "dry_run": True,
            "status": "dry_run", "exit_code": 0, "tickets": [], "cancels": []}


def order_artifact(run="us_open"):
    return {"run": run, "session_date": DAY.isoformat(), "ts_sgt": STAMP,
            "dry_run": True, "tickets": [], "cancels": []}


def research_artifact(run, mode="dry", status="dry_run"):
    return {"run": run, "session_date": DAY.isoformat(), "generated_at_sgt": STAMP,
            "dry_run": mode == "dry", "status": status}


def research_name(run):
    return "plan.json" if run == "pre_market" else "advice.json"


@pytest.fixture(autouse=True)
def external_calls(monkeypatch):
    """Unexpected subprocesses/network fail immediately, including on retry paths."""
    worker = Mock(side_effect=AssertionError("unexpected worker subprocess"))
    network = Mock(side_effect=AssertionError("unexpected network access"))
    slack = Mock(return_value={"posted": True})
    monkeypatch.setattr(automation.subprocess, "run", worker)
    monkeypatch.setattr(local_ops.urllib.request, "urlopen", network)
    monkeypatch.setattr(socket, "create_connection", network)
    monkeypatch.setattr(socket.socket, "connect", network)
    monkeypatch.setattr(local_ops, "slack", slack)
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("QODER_PAT", raising=False)
    monkeypatch.setenv("FTSD_VALIDATION", NAMESPACE)
    monkeypatch.setenv("FTSD_SESSION_DATE", DAY.isoformat())
    yield SimpleNamespace(worker=worker, network=network, slack=slack)
    network.assert_not_called()


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys, config, external_calls):
    root = tmp_path / "project"
    root.mkdir()
    runtime = root / "data" / "validation" / NAMESPACE
    paths = {"ROOT": root, "RUNTIME_ROOT": runtime, "STATE_DIR": runtime / "state",
             "LOGS_DIR": runtime / "logs", "DATA_DIR": runtime / "data",
             "DASHBOARD_DIR": runtime / "dashboard"}
    for name, value in paths.items():
        monkeypatch.setattr(desk_common, name, value)
        if hasattr(local_ops, name):
            monkeypatch.setattr(local_ops, name, value)
    monkeypatch.setattr(desk_common, "VALIDATION", NAMESPACE)
    monkeypatch.setattr(desk_common, "utc_now", lambda: NOW)
    monkeypatch.setattr(local_ops, "STARTS_DIR", runtime / "logs" / "run_starts")
    monkeypatch.setattr(local_ops, "RUNS_DIR", runtime / "logs" / "runs")
    schedule = copy.deepcopy(local_ops.load_schedule())
    for run in automation.ORDER_RUNS:
        schedule["runs"][run]["mode"] = "dry"  # In-memory only; never write production config.
    monkeypatch.setattr(local_ops, "load_schedule", lambda: schedule)
    monkeypatch.setattr(load_config, "load_config", lambda: config)
    missed = Mock(return_value=[])
    monkeypatch.setattr(run_lifecycle, "missed", missed)
    seed = Mock(wraps=automation.seed_validation)
    monkeypatch.setattr(automation, "seed_validation", seed)

    def invoke(action, *, run="us_open", mode="dry", retry=False, error=None):
        args = [action, "--run", run, "--mode", mode, "--session-date", DAY.isoformat()]
        if retry:
            args.append("--retry")
        if error is not None:
            args += ["--error", error]
        code = automation.main(args)
        return code, json.loads(capsys.readouterr().out)

    def record(name, run="us_open", mode="dry"):
        return runtime / "state" / "run_records" / DAY.isoformat() / run / mode / name

    def successful_worker(run="us_open", mode="dry"):
        assert mode == "dry" or run not in automation.ORDER_RUNS

        def child(command, **kwargs):
            script = ("order_run.py" if run in automation.ORDER_RUNS else
                      "premarket.py" if run == "pre_market" else "daily_review.py")
            assert command[:2] == [sys.executable, str(root / "scripts" / script)]
            assert ("--dry-run" in command) is (mode == "dry")
            assert command[command.index("--now") + 1] == NOW.isoformat()
            assert kwargs["cwd"] == root
            assert os.environ["FTSD_VALIDATION"] == NAMESPACE
            assert os.environ["FTSD_SESSION_DATE"] == DAY.isoformat()
            if run in automation.ORDER_RUNS:
                assert command[command.index("--run") + 1] == run
                output, artifact, name = order_output(run), order_artifact(run), "approved_orders.json"
            else:
                status = "dry_run" if mode == "dry" else "planned" if run == "pre_market" else "done"
                artifact, name = research_artifact(run, mode, status), research_name(run)
                output = {"session_date": DAY.isoformat(), "status": status}
            write_json(runtime / "state" / name, artifact)
            return subprocess.CompletedProcess(command, 0, json.dumps(output), "")
        external_calls.worker.side_effect = child

    return SimpleNamespace(root=root, runtime=runtime, state=runtime / "state", invoke=invoke,
                           record=record, successful_worker=successful_worker, seed=seed,
                           missed=missed, **vars(external_calls))


@pytest.mark.parametrize("run", automation.ORDER_RUNS)
def test_validate_fresh_dry_order_artifact(tmp_path, run):
    artifact = order_artifact(run)
    write_json(tmp_path / "approved_orders.json", artifact)
    before = snapshot(tmp_path)
    assert automation.validate_result(run, "dry", DAY, STAMP, order_output(run), tmp_path) == artifact
    assert snapshot(tmp_path) == before


def test_live_execute_saves_immutable_intent_and_ledger_digest(cli, capsys):
    from order_completion import ledger_digest
    local_ops.load_schedule()["runs"]["us_open"]["mode"] = "live"
    args = ["--run", "us_open", "--mode", "live", "--session-date", DAY.isoformat()]
    assert automation.main(["begin", *args]) == 0
    capsys.readouterr()
    artifact = {**order_artifact(), "dry_run": False, "orders_allowed": True}
    output = {**order_output(), "dry_run": False, "status": "done"}

    def worker(command, **kwargs):
        assert "--dry-run" not in command
        write_json(cli.state / "approved_orders.json", artifact)
        write_json(cli.state / "ledger.json", {"positions": [], "pending_orders": []})
        return subprocess.CompletedProcess(command, 0, json.dumps(output), "")

    cli.worker.side_effect = worker
    assert automation.main(["execute", *args]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["order_artifact"] == artifact
    assert result["ledger_sha256"] == ledger_digest(cli.state)
    assert read_json(cli.state / "run_records" / DAY.isoformat() / "us_open" / "live" / "result.json") == result


def test_saved_intent_validation_ignores_later_preview(tmp_path):
    saved = {**order_artifact(), "dry_run": False}
    write_json(tmp_path / "approved_orders.json", order_artifact("us_close"))
    before = snapshot(tmp_path)
    output = {**order_output(), "dry_run": False, "status": "done"}
    assert automation.validate_result("us_open", "live", DAY, STAMP, output, tmp_path, artifact=saved) == saved
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("field,value", [
    ("session_date", "2026-11-17"), ("run", "us_mid"), ("status", "failed"),
    ("status", "missing"), ("status", "duplicate"), ("status", "done"),
    ("exit_code", 1), ("exit_code", None), ("dry_run", False),
    ("tickets", [{"status": "ready"}]), ("cancels", [{"test_cancel": True}]),
])
def test_validate_order_rejects_failed_or_mismatched_stdout(tmp_path, field, value):
    write_json(tmp_path / "approved_orders.json", order_artifact())
    result = {**order_output(), field: value}
    with pytest.raises(ValueError):
        automation.validate_result("us_open", "dry", DAY, STAMP, result, tmp_path)


@pytest.mark.parametrize("field,value", [
    ("session_date", "2026-11-17"), ("run", "us_mid"),
    ("ts_sgt", "2026-11-18T22:50:00+08:00"), ("ts_sgt", None), ("dry_run", False),
])
def test_validate_order_rejects_stale_or_mismatched_artifact(tmp_path, field, value):
    write_json(tmp_path / "approved_orders.json", {**order_artifact(), field: value})
    with pytest.raises(ValueError, match="fresh order artifact"):
        automation.validate_result("us_open", "dry", DAY, STAMP, order_output(), tmp_path)


@pytest.mark.parametrize("run", ["us_open", "pre_market", "daily_review"])
@pytest.mark.parametrize("contents", [None, "{"])
def test_validate_requires_readable_artifact(tmp_path, run, contents):
    name = "approved_orders.json" if run in automation.ORDER_RUNS else research_name(run)
    if contents is not None:
        (tmp_path / name).write_text(contents, encoding="utf-8")
    with pytest.raises((OSError, ValueError)):
        automation.validate_result(run, "dry", DAY, STAMP, order_output(run), tmp_path)


@pytest.mark.parametrize("run,mode,status", [
    ("pre_market", "dry", "dry_run"), ("pre_market", "dry", "closed"),
    ("daily_review", "dry", "dry_run"), ("daily_review", "dry", "closed"),
    ("pre_market", "live", "planned"), ("pre_market", "live", "no_candidates"),
    ("pre_market", "live", "closed"), ("daily_review", "live", "done"),
    ("daily_review", "live", "closed"),
])
def test_validate_research_uses_matching_plan_or_advice(tmp_path, run, mode, status):
    artifact = research_artifact(run, mode, status)
    write_json(tmp_path / research_name(run), artifact)
    result = {"session_date": DAY.isoformat(), "status": status}
    assert automation.validate_result(run, mode, DAY, STAMP, result, tmp_path) == artifact


@pytest.mark.parametrize("run", ["pre_market", "daily_review"])
@pytest.mark.parametrize("field,value", [
    ("session_date", "2026-11-17"), ("run", "us_open"), ("dry_run", False),
    ("generated_at_sgt", "2026-11-18T22:50:00+08:00"),
    ("generated_at_sgt", None), ("status", "failed"), ("status", "missing"),
    ("status", "running"), ("status", "planned"),
])
def test_validate_research_rejects_wrong_artifact_identity_or_status(tmp_path, run, field, value):
    write_json(tmp_path / research_name(run), {**research_artifact(run), field: value})
    with pytest.raises(ValueError, match="fresh successful research output"):
        automation.validate_result(run, "dry", DAY, STAMP,
                                   {"session_date": DAY.isoformat(), "status": "dry_run"}, tmp_path)


@pytest.mark.parametrize("run", ["pre_market", "daily_review"])
@pytest.mark.parametrize("status", ["failed", "missing", None, "closed"])
def test_validate_research_rejects_stdout_status_not_matching_artifact(tmp_path, run, status):
    write_json(tmp_path / research_name(run), research_artifact(run))
    result = {"session_date": DAY.isoformat(), "status": status}
    with pytest.raises(ValueError):
        automation.validate_result(run, "dry", DAY, STAMP, result, tmp_path)


def test_seed_validation_copies_inputs_not_production_lifecycle_or_runs(tmp_path):
    production, runtime = tmp_path / "production", tmp_path / "validation"
    for name in ("CONTROL.md", "ledger.json", "catalysts.json", "skeptic.json", "plan.json"):
        write_json(production / "state" / name, {"synthetic_input": name})
    for name in ("runs.json", "run_records/prior/started.json", "run_records/prior/completed.json",
                 "approved_orders.json", "order_reports.json"):
        write_json(production / "state" / name, {"production_only": name})
    write_json(production / "logs" / "runs" / "prior.json", {"production_only": True})
    write_json(production / "logs" / "run_starts" / "prior.json", {"production_only": True})
    write_json(production / "data" / "raw" / DAY.isoformat() / "input.json", {"synthetic": True})
    write_json(production / "state" / "market_data" / "input.json", {"synthetic": True})
    write_json(runtime / "state" / "run_records" / "own" / "started.json", {"own_marker": True})
    write_json(runtime / "state" / "ledger.json", {"validation_only": True})
    before = snapshot(production)
    automation.seed_validation(production, runtime, DAY)
    assert snapshot(production) == before
    assert read_json(runtime / "state" / "ledger.json") == {"validation_only": True}
    assert read_json(runtime / "state" / "run_records" / "own" / "started.json") == {"own_marker": True}
    for name in ("CONTROL.md", "catalysts.json", "skeptic.json", "plan.json"):
        assert (runtime / "state" / name).read_bytes() == (production / "state" / name).read_bytes()
    for name in ("runs.json", "run_records/prior", "approved_orders.json", "order_reports.json"):
        assert not (runtime / "state" / name).exists()
    assert not (runtime / "logs" / "runs").exists()
    assert not (runtime / "logs" / "run_starts").exists()
    assert read_json(runtime / "data" / "raw" / DAY.isoformat() / "input.json") == {"synthetic": True}
    assert read_json(runtime / "state" / "market_data" / "input.json") == {"synthetic": True}
    assert all((runtime / folder).is_dir() for folder in ("state", "logs", "data", "dashboard"))
    seeded = snapshot(runtime)
    automation.seed_validation(production, runtime, DAY)
    assert snapshot(runtime) == seeded
    write_json(runtime / "state" / "plan.json", {"validation_changed": True})
    assert snapshot(production) == before


def test_begin_then_retry_started_is_alert_only(cli):
    code, first = cli.invoke("begin")
    assert code == 0 and first["status"] == "admitted"
    before = snapshot(cli.root)
    cli.seed.reset_mock()
    code, retry = cli.invoke("begin", retry=True)
    assert code == 1 and retry["status"] == "started"
    assert retry["started_at"] == first["started_at"]
    assert retry["retry"] is False  # Persist original admission, not retry's request.
    assert snapshot(cli.root) == before
    cli.seed.assert_not_called()
    cli.worker.assert_not_called()
    cli.slack.assert_called_once()
    assert "started without completion" in cli.slack.call_args.args[0]
    assert not cli.record("completed.json").exists()


@pytest.mark.parametrize("contents", ["", "{", "{}"])
def test_partial_started_retry_never_executes_or_repairs(cli, contents):
    path = cli.record("started.json")
    path.parent.mkdir(parents=True)
    path.write_text(contents, encoding="utf-8")
    before = snapshot(cli.root)
    code, result = cli.invoke("begin", retry=True)
    assert code == 1 and result["status"] == "started"
    assert result["started_at"] == "missing"
    assert snapshot(cli.root) == before
    cli.seed.assert_not_called()
    cli.worker.assert_not_called()
    cli.slack.assert_called_once()


def test_missing_primary_retry_admits_exactly_once(cli):
    code, first = cli.invoke("begin", retry=True)
    assert code == 0 and first["status"] == "admitted" and first["retry"] is True
    cli.slack.assert_called_once_with("RETRY: primary run failed to start")
    before = snapshot(cli.root)
    code, second = cli.invoke("begin", retry=True)
    assert code == 1 and second["status"] == "started" and second["retry"] is True
    assert snapshot(cli.root) == before
    cli.seed.assert_called_once()
    cli.worker.assert_not_called()
    assert [call.args[0] for call in cli.slack.call_args_list].count("RETRY: primary run failed to start") == 1


@pytest.mark.parametrize("run", [*automation.ORDER_RUNS, "pre_market", "daily_review"])
def test_begin_execute_finish_then_completed_retry_is_byte_identical_noop(cli, run):
    cli.successful_worker(run)
    assert cli.invoke("begin", run=run)[1]["status"] == "admitted"
    assert cli.invoke("execute", run=run)[1]["status"] == "done"
    assert cli.invoke("finish", run=run)[1]["status"] == "completed"
    assert read_json(cli.record("completed.json", run))["evidence"]["output"]["status"] == "dry_run"
    before = snapshot(cli.root)
    cli.seed.reset_mock()
    cli.worker.reset_mock(side_effect=True)
    cli.worker.side_effect = AssertionError("completed retry must not execute")
    cli.slack.reset_mock()
    for action in ("begin", "execute", "finish"):
        code, result = cli.invoke(action, run=run, retry=True)
        assert code == 0 and result["status"] == "completed"
        assert snapshot(cli.root) == before
    cli.seed.assert_not_called()
    cli.worker.assert_not_called()
    cli.slack.assert_not_called()


@pytest.mark.parametrize("run", ["pre_market", *automation.ORDER_RUNS])
def test_cli_natural_ny_key_survives_sgt_midnight(cli, monkeypatch, capsys, run):
    args = ["begin", "--run", run, "--mode", "dry"]
    monkeypatch.delenv("FTSD_SESSION_DATE", raising=False)
    monkeypatch.setattr(desk_common, "utc_now", lambda: datetime.fromisoformat("2026-11-18T23:30:00+08:00"))
    assert automation.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    monkeypatch.delenv("FTSD_SESSION_DATE", raising=False)
    monkeypatch.setattr(desk_common, "utc_now", lambda: datetime.fromisoformat("2026-11-19T01:30:00+08:00"))
    assert automation.main(args + ["--retry"]) == 1
    retry = json.loads(capsys.readouterr().out)
    assert retry["session_date"] == first["session_date"] == DAY.isoformat()
    assert retry["status"] == "started"
    assert retry["records_dir"] == first["records_dir"]
    cli.worker.assert_not_called()


def test_execute_explicit_session_date_overrides_stale_inherited_worker_date(cli, monkeypatch):
    cli.successful_worker()
    cli.invoke("begin")
    monkeypatch.setenv("FTSD_SESSION_DATE", "2026-11-17")
    code, result = cli.invoke("execute")
    assert code == 0 and result["status"] == "done"
    assert result["session_date"] == DAY.isoformat()
    assert os.environ["FTSD_SESSION_DATE"] == DAY.isoformat()
    cli.worker.assert_called_once()  # Worker also checks inherited date and namespace.


def test_execute_requires_start_and_duplicate_work_guard_never_replays(cli):
    with pytest.raises((OSError, ValueError)):
        cli.invoke("execute")
    cli.worker.assert_not_called()
    cli.successful_worker()
    cli.invoke("begin")
    cli.invoke("execute")
    assert cli.record("work_started.json").exists()
    before = snapshot(cli.root)
    with pytest.raises(ValueError, match="already attempted"):
        cli.invoke("execute")
    assert snapshot(cli.root) == before
    cli.worker.assert_called_once()


@pytest.mark.parametrize("failure", ["exit", "invalid_json", "missing_artifact", "spawn_error"])
def test_failed_execution_retains_guard_and_cannot_be_replayed_or_finished(cli, failure):
    cli.invoke("begin")
    if failure == "spawn_error":
        cli.worker.side_effect = OSError("synthetic spawn failure")
    else:
        cli.worker.side_effect = None
        cli.worker.return_value = subprocess.CompletedProcess(
            ["synthetic"], 7 if failure == "exit" else 0,
            "{" if failure == "invalid_json" else json.dumps(order_output()), "synthetic stderr")
    if failure == "exit":
        code, result = cli.invoke("execute")
        assert code == 7 and result["status"] == "failed"
        assert read_json(cli.record("result.json"))["exit_code"] == 7
    else:
        with pytest.raises((OSError, ValueError)):
            cli.invoke("execute")
    assert cli.record("work_started.json").exists()
    before = snapshot(cli.root)
    with pytest.raises(ValueError, match="already attempted"):
        cli.invoke("execute", retry=True)
    with pytest.raises((OSError, ValueError)):
        cli.invoke("finish")
    assert snapshot(cli.root) == before
    assert not cli.record("completed.json").exists()
    cli.worker.assert_called_once()


@pytest.mark.parametrize("contents", [None, "{", "{}"])
def test_finish_rejects_missing_or_unreadable_result(cli, contents):
    cli.invoke("begin")
    if contents is not None:
        cli.record("result.json").write_text(contents, encoding="utf-8")
    before = snapshot(cli.root)
    with pytest.raises((OSError, ValueError)):
        cli.invoke("finish")
    assert snapshot(cli.root) == before
    cli.worker.assert_not_called()
    assert not cli.record("completed.json").exists()


@pytest.mark.parametrize("field,value", [
    ("run", "us_mid"), ("session_date", "2026-11-17"), ("mode", "wrong-mode"),
    ("status", "failed"), ("exit_code", 1), ("exit_code", None), ("output", None),
    pytest.param("output", {**order_output(), "status": "failed"}, id="output-failed"),
    pytest.param("output", {**order_output(), "session_date": "2026-11-17"}, id="output-wrong-date"),
    pytest.param("output", {**order_output(), "run": "us_mid"}, id="output-wrong-run"),
])
def test_finish_rejects_failed_or_contradictory_result_evidence(cli, field, value):
    cli.successful_worker()
    cli.invoke("begin")
    cli.invoke("execute")
    evidence = read_json(cli.record("result.json"))
    evidence[field] = value
    write_json(cli.record("result.json"), evidence)
    before = snapshot(cli.root)
    with pytest.raises(ValueError):
        cli.invoke("finish")
    assert snapshot(cli.root) == before
    assert not cli.record("completed.json").exists()
    cli.worker.assert_called_once()


@pytest.mark.parametrize("raises", [False, True])
def test_slack_failure_after_completion_never_replays_work(cli, raises):
    cli.successful_worker()
    cli.invoke("begin")
    cli.invoke("execute")
    cli.missed.return_value = [{"session_date": DAY.isoformat(), "run": "pre_market", "mode": "live"}]
    if raises:
        cli.slack.side_effect = OSError("synthetic webhook failure")
        # Notification exceptions may propagate or be reported; neither grants replay.
        try:
            code, result = cli.invoke("finish")
        except OSError as exc:
            assert "synthetic" in str(exc)
        else:
            assert code == 0 and result["status"] == "completed"
    else:
        cli.slack.return_value = {"posted": False, "error": "synthetic webhook failure"}
        code, result = cli.invoke("finish")
        assert code == 0 and result["status"] == "completed"
        assert result["slack"]["posted"] is False
    assert cli.record("completed.json").exists()  # Durable before notification.
    before = snapshot(cli.root)
    for action in ("begin", "execute", "finish"):
        assert cli.invoke(action, retry=True)[1]["status"] == "completed"
        assert snapshot(cli.root) == before
    cli.worker.assert_called_once()
    cli.slack.assert_called_once()


@pytest.mark.parametrize("action,namespace", [("alarm", ""), ("alarm", NAMESPACE), ("finish", NAMESPACE)])
def test_missing_completion_alarm_identifies_validation_namespace(cli, monkeypatch, action, namespace):
    if action == "finish":
        cli.successful_worker()
        cli.invoke("begin")
        cli.invoke("execute")
    monkeypatch.setattr(desk_common, "VALIDATION", namespace)
    cli.missed.return_value = [{"session_date": DAY.isoformat(), "run": "us_mid", "mode": "dry"}]
    code, result = cli.invoke(action)
    assert code == 0 and result["slack"]["posted"] is True
    label = f"US Trend Desk [validation:{namespace}]" if namespace else "US Trend Desk"
    cli.slack.assert_called_once_with(f"{label}: missing completions\n{DAY.isoformat()} us_mid (dry)")


def test_slack_failure_on_missing_primary_retry_keeps_start_guard(cli):
    cli.slack.side_effect = OSError("synthetic webhook failure")
    try:
        code, result = cli.invoke("begin", retry=True)
    except OSError as exc:
        assert "synthetic" in str(exc)
    else:
        assert code == 0 and result["status"] == "admitted"
    assert read_json(cli.record("started.json"))["retry"] is True
    before = snapshot(cli.root)
    cli.slack.side_effect = None
    cli.slack.return_value = {"posted": False}
    code, result = cli.invoke("begin", retry=True)
    assert code == 1 and result["status"] == "started"
    assert snapshot(cli.root) == before
    cli.seed.assert_called_once()
    cli.worker.assert_not_called()


@pytest.fixture
def result_record(cli):
    """Real lifecycle evidence, but no worker, broker, cloud or finalizer calls."""
    def create(run="us_open", mode="dry"):
        identity = {"run": run, "session_date": DAY.isoformat(), "mode": mode}
        output = (order_output(run) if run in automation.ORDER_RUNS else
                  {"session_date": DAY.isoformat(),
                   "status": "planned" if run == "pre_market" else "done"})
        if run in automation.ORDER_RUNS and mode == "live":
            output.update(dry_run=False, status="done")
        result = {**identity, "status": "done", "exit_code": 0, "output": output,
                  "executed_at": STAMP, "finished_at": STAMP, "artifact_status": None}
        records = cli.state / "run_records"
        run_lifecycle.begin(records, run, DAY, mode, NOW)
        directory = cli.record("result.json", run, mode).parent
        write_json(directory / "result.json", result)
        run_lifecycle.complete(records, run, DAY, mode, NOW, result)
        return directory, identity, result
    return create


def assert_no_result_check_work(cli):
    cli.seed.assert_not_called()
    cli.worker.assert_not_called()
    cli.missed.assert_not_called()
    cli.network.assert_not_called()


def assert_failure_notification(cli, out, identity, directory, before):
    assert out["status"] == "failed"
    cli.slack.assert_called_once()
    message = cli.slack.call_args.args[0]
    prefix = (f"{FAILURE_LABEL} FAILURE run={identity['run']} "
              f"key={identity['session_date']}:{identity['run']}:{identity['mode']} error=")
    assert message.startswith(prefix)
    assert message.removeprefix(prefix).strip()
    assert "\n" not in message and "\r" not in message
    assert read_json(directory / "failure_alert.json") == out
    after = snapshot(cli.root)
    new_files = {str((directory / name).relative_to(cli.root)) for name in
                 ("failure_alert_started.json", "failure_alert.json")}
    assert set(after) - set(before) == new_files
    assert {name: value for name, value in after.items() if name not in new_files} == before
    assert_no_result_check_work(cli)
    return message.removeprefix(prefix)


@pytest.mark.parametrize("run,mode", RESULT_RUN_MODES)
@pytest.mark.parametrize("case", [
    "missing", "invalid-json", "non-object-list", "non-object-null", "non-object-string",
    "failed", "succeeded", "wrong-run", "wrong-date", "wrong-mode", "failed-exit",
])
def test_check_result_rejects_bad_result_even_with_completion(cli, result_record, run, mode, case):
    directory, identity, result = result_record(run, mode)
    path = directory / "result.json"
    raw = {"invalid-json": "{", "non-object-list": "[]", "non-object-null": "null",
           "non-object-string": '"done"'}
    if case == "missing":
        path.unlink()
    elif case in raw:
        path.write_text(raw[case], encoding="utf-8")
    else:
        field, value = {
            "failed": ("status", "failed"), "succeeded": ("status", "succeeded"),
            "wrong-run": ("run", "test_fire"), "wrong-date": ("session_date", "2026-11-17"),
            "wrong-mode": ("mode", "live" if mode == "dry" else "dry"),
            "failed-exit": ("exit_code", 7),
        }[case]
        result[field] = value
        write_json(path, result)
        # Matching evidence must not make a failed or wrong-key envelope successful.
        completed = read_json(directory / "completed.json")
        completed["evidence"] = result
        write_json(directory / "completed.json", completed)
    before = snapshot(cli.root)
    code, out = cli.invoke("check-result", run=run, mode=mode)
    assert code == 1
    assert_failure_notification(cli, out, identity, directory, before)


@pytest.mark.parametrize("field,value,remove", [
    ("exit_code", False, False), ("exit_code", 0.0, False), ("exit_code", "0", False),
    ("exit_code", None, False), ("exit_code", None, True),
    ("output", [], False), ("output", None, False), ("output", None, True),
    ("executed_at", "", False), ("executed_at", None, False), ("executed_at", None, True),
    ("run", None, True), ("session_date", None, True), ("mode", None, True),
    ("status", None, True),
])
def test_check_result_requires_complete_typed_success_envelope(cli, result_record, field, value, remove):
    directory, identity, result = result_record()
    if remove:
        result.pop(field)
    else:
        result[field] = value
    write_json(directory / "result.json", result)
    completed = read_json(directory / "completed.json")
    completed["evidence"] = result
    write_json(directory / "completed.json", completed)
    before = snapshot(cli.root)
    out = automation.check_result(directory, identity, FAILURE_LABEL)
    assert_failure_notification(cli, out, identity, directory, before)


@pytest.mark.parametrize("run,mode", RESULT_RUN_MODES)
def test_check_result_done_zero_without_completion_is_finalization_failure(cli, run, mode):
    cli.successful_worker(run, mode)
    assert cli.invoke("begin", run=run, mode=mode)[0] == 0
    assert cli.invoke("execute", run=run, mode=mode)[1]["status"] == "done"
    assert not cli.record("completed.json", run, mode).exists()
    cli.seed.reset_mock()
    cli.worker.reset_mock()
    before = snapshot(cli.root)
    code, out = cli.invoke("check-result", run=run, mode=mode)
    assert code == 1
    identity = {"run": run, "session_date": DAY.isoformat(), "mode": mode}
    reason = assert_failure_notification(cli, out, identity, cli.record("result.json", run, mode).parent, before)
    assert "complet" in reason.lower() or "finaliz" in reason.lower()


@pytest.mark.parametrize("run,mode", RESULT_RUN_MODES)
def test_check_result_actual_completed_success_is_read_only_even_with_error(cli, run, mode):
    cli.successful_worker(run, mode)
    for action, status in (("begin", "admitted"), ("execute", "done"), ("finish", "completed")):
        code, out = cli.invoke(action, run=run, mode=mode)
        assert code == 0 and out["status"] == status
    directory = cli.record("result.json", run, mode).parent
    result = read_json(directory / "result.json")
    completed = read_json(directory / "completed.json")
    assert completed["evidence"] == result
    cli.seed.reset_mock()
    cli.worker.reset_mock()
    cli.missed.reset_mock()
    cli.slack.reset_mock()
    before = snapshot(cli.root)
    identity = {"run": run, "session_date": DAY.isoformat(), "mode": mode}
    assert automation.check_result(directory, identity, FAILURE_LABEL)["status"] == "succeeded"
    for error in (None, "capture/finalization stage failed after successful completion"):
        code, out = cli.invoke("check-result", run=run, mode=mode, error=error)
        assert code == 0 and out["status"] == "succeeded"
        assert snapshot(cli.root) == before
    assert_no_result_check_work(cli)
    cli.slack.assert_not_called()


@pytest.mark.parametrize("case", [
    "invalid-json", "non-object", "wrong-run", "wrong-date", "wrong-mode", "wrong-status",
    "missing-started-at", "invalid-completed-at", "missing-completed-at", "invalid-retry",
    "missing-evidence", "non-object-evidence",
])
def test_check_result_requires_valid_lifecycle_completion(cli, result_record, case):
    directory, identity, _ = result_record()
    path = directory / "completed.json"
    if case in ("invalid-json", "non-object"):
        path.write_text("{" if case == "invalid-json" else "[]", encoding="utf-8")
    else:
        completed = read_json(path)
        if case.startswith("missing-"):
            completed.pop(case.removeprefix("missing-").replace("-", "_"))
        else:
            field, value = {
                "wrong-run": ("run", "us_mid"), "wrong-date": ("session_date", "2026-11-17"),
                "wrong-mode": ("mode", "live"), "wrong-status": ("status", "done"),
                "invalid-completed-at": ("completed_at", "not-a-timestamp"),
                "invalid-retry": ("retry", "false"), "non-object-evidence": ("evidence", []),
            }[case]
            completed[field] = value
        write_json(path, completed)
    before = snapshot(cli.root)
    code, out = cli.invoke("check-result")
    assert code == 1
    assert_failure_notification(cli, out, identity, directory, before)


@pytest.mark.parametrize("field", [
    "run", "session_date", "mode", "status", "exit_code", "output", "executed_at",
    "finished_at", "artifact_status", "additional_result_key",
])
def test_check_result_requires_every_result_key_in_completion_evidence(cli, result_record, field):
    directory, identity, result = result_record()
    # Null values must be present too; get(key) equality alone is insufficient.
    if field == "additional_result_key":
        result[field] = {"synthetic": "must match"}
        write_json(directory / "result.json", result)
    else:
        completed = read_json(directory / "completed.json")
        completed["evidence"].pop(field)
        write_json(directory / "completed.json", completed)
    before = snapshot(cli.root)
    out = automation.check_result(directory, identity, FAILURE_LABEL)
    assert_failure_notification(cli, out, identity, directory, before)


@pytest.mark.parametrize("field,value", [
    ("run", "us_mid"), ("session_date", "2026-11-17"), ("mode", "live"),
    ("status", "succeeded"), ("exit_code", 7), ("output", {"status": "failed"}),
    ("executed_at", "2026-11-18T22:50:00+08:00"), ("finished_at", "different"),
    ("artifact_status", "different"),
])
def test_check_result_rejects_contradictory_completed_evidence(cli, result_record, field, value):
    directory, identity, _ = result_record()
    completed = read_json(directory / "completed.json")
    completed["evidence"][field] = value
    write_json(directory / "completed.json", completed)
    before = snapshot(cli.root)
    out = automation.check_result(directory, identity, FAILURE_LABEL)
    assert_failure_notification(cli, out, identity, directory, before)


@pytest.mark.parametrize("confirmed", [False, True])
def test_check_result_live_order_requires_confirmation_without_doing_broker_work(
        cli, result_record, monkeypatch, confirmed):
    import order_completion
    directory, identity, result = result_record("us_open", "live")
    completed = read_json(directory / "completed.json")
    completed["evidence"] = {**result, "reconciliation": {**identity, "status": "reconciled",
                                                        "reports": {}, "broker_statuses": {}}}
    write_json(directory / "completed.json", completed)
    confirmation = Mock(return_value=confirmed)
    broker_work = Mock(side_effect=AssertionError("result check must never reconcile or trade"))
    monkeypatch.setattr(order_completion, "confirmed_completion", confirmation)
    monkeypatch.setattr(order_completion, "complete", broker_work)
    before = snapshot(cli.root)
    out = automation.check_result(directory, identity, FAILURE_LABEL)
    confirmation.assert_called_once_with(directory)
    broker_work.assert_not_called()
    if confirmed:
        assert out["status"] == "succeeded"
        assert snapshot(cli.root) == before
        cli.slack.assert_not_called()
        assert_no_result_check_work(cli)
    else:
        assert_failure_notification(cli, out, identity, directory, before)


@pytest.mark.parametrize("state", ["missing", "incomplete", "failed"])
def test_check_result_error_option_preserves_capture_or_finalization_detail(cli, result_record, state):
    if state != "missing":
        directory, identity, result = result_record()
        (directory / "completed.json").unlink()
        if state == "failed":
            result.update(status="failed", exit_code=7, error="earlier worker failure")
            write_json(directory / "result.json", result)
        error = "finalization stage failed: synthetic report capture unavailable"
    else:
        directory = cli.record("result.json").parent
        identity = {"run": "us_open", "session_date": DAY.isoformat(), "mode": "dry"}
        error = "capture stage failed: synthetic market data unavailable"
    before = snapshot(cli.root)
    code, out = cli.invoke("check-result", error=error)
    assert code == 1
    reason = assert_failure_notification(cli, out, identity, directory, before)
    assert error in reason


@pytest.mark.parametrize("run,mode", RESULT_RUN_MODES)
def test_check_result_cli_requires_explicit_session_date_despite_environment(cli, capsys, run, mode):
    assert os.environ["FTSD_SESSION_DATE"] == DAY.isoformat()
    before = snapshot(cli.root)
    with pytest.raises(SystemExit) as exc:
        automation.main(["check-result", "--run", run, "--mode", mode])
    assert exc.value.code == 2
    assert "--session-date" in capsys.readouterr().err
    assert snapshot(cli.root) == before
    assert_no_result_check_work(cli)
    cli.slack.assert_not_called()


@pytest.mark.parametrize("delivery", ["posted", "offline", "exception"])
@pytest.mark.parametrize("marker_contents", [None, "", "{", "[]"])
def test_check_result_failure_attempt_is_never_retried_or_repaired(cli, delivery, marker_contents):
    directory = cli.record("result.json").parent
    identity = {"run": "us_open", "session_date": DAY.isoformat(), "mode": "dry"}

    def notify(message):
        assert (directory / "failure_alert_started.json").is_file()
        assert not (directory / "failure_alert.json").exists()
        if delivery == "exception":
            raise OSError("synthetic private Slack exception detail must not be exposed")
        return {"posted": delivery == "posted", **({"error": "synthetic offline"} if delivery == "offline" else {})}

    cli.slack.side_effect = notify
    before = snapshot(cli.root)
    code, out = cli.invoke("check-result", error="capture stage failed")
    assert code == 1
    assert_failure_notification(cli, out, identity, directory, before)
    assert out["slack"]["posted"] is (delivery == "posted")
    if delivery == "exception":
        assert out["slack"] == {"posted": False, "error": "OSError"}
        assert "private Slack exception" not in json.dumps(out)
    if marker_contents is not None:
        (directory / "failure_alert_started.json").write_text(marker_contents, encoding="utf-8")
    before = snapshot(cli.root)
    cli.slack.reset_mock()
    cli.slack.side_effect = AssertionError("an alert attempt must never be repeated")
    repeated = automation.check_result(directory, identity, FAILURE_LABEL, error="different failure detail")
    assert repeated["status"] == "failed" and repeated["alert"] == "already_attempted"
    code, repeated = cli.invoke("check-result", retry=True, error="another failure detail")
    assert code == 1 and repeated["status"] == "failed" and repeated["alert"] == "already_attempted"
    assert snapshot(cli.root) == before
    assert_no_result_check_work(cli)
    cli.slack.assert_not_called()


@pytest.mark.parametrize("contents", ["", "{", "[]", "{}"])
def test_check_result_partial_attempt_without_saved_alert_blocks_all_writes(cli, contents):
    directory = cli.record("failure_alert_started.json").parent
    directory.mkdir(parents=True)
    (directory / "failure_alert_started.json").write_text(contents, encoding="utf-8")
    before = snapshot(cli.root)
    code, out = cli.invoke("check-result")
    assert code == 1 and out["status"] == "failed" and out["alert"] == "already_attempted"
    assert snapshot(cli.root) == before
    assert not (directory / "failure_alert.json").exists()
    assert_no_result_check_work(cli)
    cli.slack.assert_not_called()


def test_check_result_exclusive_marker_precedes_slack_and_blocks_reentrant_attempt(cli, monkeypatch):
    directory = cli.record("result.json").parent
    identity = {"run": "us_open", "session_date": DAY.isoformat(), "mode": "dry"}
    marker = directory / "failure_alert_started.json"
    original_open = Path.open
    marker_modes = []

    def track_open(path, mode="r", *args, **kwargs):
        if path == marker and any(flag in mode for flag in "wax+"):
            marker_modes.append(mode)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)

    def notify(message):
        assert marker.exists()
        assert marker_modes and all("x" in mode for mode in marker_modes)
        before = snapshot(cli.root)
        out = automation.check_result(directory, identity, FAILURE_LABEL, error="overlapping checker")
        assert out["status"] == "failed" and out["alert"] == "already_attempted"
        assert snapshot(cli.root) == before
        return {"posted": True}

    cli.slack.side_effect = notify
    before = snapshot(cli.root)
    out = automation.check_result(directory, identity, FAILURE_LABEL)
    assert_failure_notification(cli, out, identity, directory, before)
    assert marker_modes and all("x" in mode for mode in marker_modes)


@pytest.fixture
def unsafe_error(monkeypatch):
    # Only synthetic env values are used; never read or expose host credentials.
    webhook = "https://hooks.invalid/" + uuid.uuid4().hex
    pat = uuid.uuid4().hex
    monkeypatch.setenv("SLACK_WEBHOOK_URL", webhook)
    monkeypatch.setenv("QODER_PAT", pat)
    mentions = ("<@U_TEST>", "<!here>", "<!channel>", "<!everyone>",
                "<!subteam^S_TEST|@test-team>", "@here", "@channel", "@everyone")
    text = (f"capture stage failed: {webhook} {pat}\r\nnext detail\t"
            "https://example.invalid/private http://example.invalid/plain "
            "<https://example.invalid/linked|click> " + " ".join(mentions))
    return SimpleNamespace(text=text, forbidden=(webhook, pat, "https://", "http://", "example.invalid", *mentions))


def assert_sanitized(text, unsafe_error):
    assert "capture stage failed" in text and "next detail" in text
    assert "\n" not in text and "\r" not in text
    for forbidden in unsafe_error.forbidden:
        assert forbidden not in text


@pytest.mark.parametrize("source", ["cli-error", "result-error"])
def test_check_result_redacts_environment_secrets_urls_mentions_and_newlines(cli, unsafe_error, source):
    directory = cli.record("result.json").parent
    identity = {"run": "us_open", "session_date": DAY.isoformat(), "mode": "dry"}
    if source == "result-error":
        write_json(directory / "result.json", {**identity, "status": "failed", "exit_code": 7,
                                               "error": unsafe_error.text})
    before = snapshot(cli.root)
    code, out = cli.invoke("check-result", error=unsafe_error.text if source == "cli-error" else None)
    assert code == 1
    reason = assert_failure_notification(cli, out, identity, directory, before)
    assert_sanitized(reason, unsafe_error)
    for text in (json.dumps(out), (directory / "failure_alert.json").read_text(encoding="utf-8")):
        for forbidden in unsafe_error.forbidden:
            assert forbidden not in text


@pytest.mark.parametrize("source", ["structured-error", "last-alert", "generic", "invalid-json"])
def test_execute_nonzero_persists_clear_sanitized_error_for_result_alert(cli, unsafe_error, source):
    cli.invoke("begin")
    output = {"status": "failed"}
    if source == "structured-error":
        output.update(error=unsafe_error.text, alerts=["older alert must not replace structured error"])
    elif source == "last-alert":
        output["alerts"] = ["older alert", unsafe_error.text]
    cli.worker.side_effect = None
    cli.worker.return_value = subprocess.CompletedProcess(
        ["synthetic"], 7, "{" if source == "invalid-json" else json.dumps(output), "synthetic stderr")
    code, out = cli.invoke("execute")
    assert code == 7 and out["status"] == "failed"
    saved = read_json(cli.record("result.json"))
    assert saved["status"] == "failed" and saved["exit_code"] == 7
    assert saved["error"] and out["error"] == saved["error"]
    if source in ("structured-error", "last-alert"):
        assert_sanitized(saved["error"], unsafe_error)
        assert "older alert" not in saved["error"]
    else:
        assert "worker" in saved["error"].lower() and "7" in saved["error"]
    cli.worker.assert_called_once()
    cli.seed.reset_mock()
    cli.worker.reset_mock()
    before = snapshot(cli.root)
    code, checked = cli.invoke("check-result")
    assert code == 1
    identity = {"run": "us_open", "session_date": DAY.isoformat(), "mode": "dry"}
    reason = assert_failure_notification(cli, checked, identity, cli.record("result.json").parent, before)
    assert saved["error"] in reason


@pytest.mark.parametrize("failure", ["spawn", "parse", "validation"])
def test_execute_exception_persists_failed_result_then_reraises_without_allowing_replay(
        cli, monkeypatch, unsafe_error, failure):
    cli.invoke("begin")
    if failure == "spawn":
        cli.worker.side_effect = OSError(unsafe_error.text)
        expected = OSError
    else:
        cli.worker.side_effect = None
        cli.worker.return_value = subprocess.CompletedProcess(
            ["synthetic"], 0, "{" if failure == "parse" else json.dumps(order_output()), "")
        expected = ValueError
        if failure == "validation":
            monkeypatch.setattr(automation, "validate_result", Mock(side_effect=ValueError(unsafe_error.text)))
    with pytest.raises(expected):
        cli.invoke("execute")
    result = read_json(cli.record("result.json"))
    assert result["status"] == "failed" and result["error"]
    assert {key: result[key] for key in ("run", "session_date", "mode")} == {
        "run": "us_open", "session_date": DAY.isoformat(), "mode": "dry"}
    for forbidden in unsafe_error.forbidden:
        assert forbidden not in json.dumps(result)
    assert cli.record("work_started.json").exists()
    before = snapshot(cli.root)
    with pytest.raises(ValueError, match="already attempted"):
        cli.invoke("execute", retry=True)
    with pytest.raises((OSError, ValueError)):
        cli.invoke("finish")
    assert snapshot(cli.root) == before
    cli.worker.assert_called_once()
    cli.slack.assert_not_called()
    cli.seed.reset_mock()
    cli.worker.reset_mock()
    code, out = cli.invoke("check-result")
    assert code == 1
    identity = {"run": "us_open", "session_date": DAY.isoformat(), "mode": "dry"}
    assert_failure_notification(cli, out, identity, cli.record("result.json").parent, before)


# A new interpreter catches import-time namespace/date binding mistakes. Only a
# disposable copy of the CLI and its dependencies exists at the child ROOT.
CHILD_BOOTSTRAP = r'''
import json, os, runpy, socket, subprocess, sys, urllib.request
from pathlib import Path
from unittest.mock import Mock
root = Path(sys.argv[1])
action = sys.argv[2]
sys.path.insert(0, str(root / "scripts"))
import local_ops
blocked = Mock(side_effect=AssertionError("external work forbidden in CLI test"))
subprocess.run = blocked
urllib.request.urlopen = blocked
socket.create_connection = blocked
socket.socket.connect = blocked
local_ops.slack = Mock(return_value={"posted": False, "error": "synthetic offline"})
sys.argv = [str(root / "scripts" / "automation_run.py"), action,
            "--run", "us_mid", "--mode", "dry"] + sys.argv[3:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


@pytest.fixture
def copied_cli(tmp_path):
    root = tmp_path / "copied-project"
    (root / "scripts").mkdir(parents=True)
    (root / "config").mkdir()
    for name in ("automation_run.py", "desk_common.py", "local_ops.py", "load_config.py", "run_lifecycle.py"):
        shutil.copyfile(ROOT / "scripts" / name, root / "scripts" / name)
    for name in ("strategy.yaml", "risk.yaml", "schedule.yaml"):
        shutil.copyfile(ROOT / "config" / name, root / "config" / name)
    schedule_path = root / "config" / "schedule.yaml"
    lines = schedule_path.read_text(encoding="utf-8").splitlines()
    schedule_path.write_text("\n".join(
        ln.replace("mode: live", "mode: dry")
        if ln.strip().startswith(("us_open:", "us_mid:", "us_close:")) else ln
        for ln in lines) + "\n", encoding="utf-8")

    def invoke(action, *args, session=DAY.isoformat(), namespace=NAMESPACE):
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["FTSD_VALIDATION"] = namespace
        env["FTSD_SESSION_DATE"] = session
        env.pop("SLACK_WEBHOOK_URL", None)
        env.pop("QODER_PAT", None)
        process = REAL_SUBPROCESS_RUN(
            [sys.executable, "-I", "-B", "-c", CHILD_BOOTSTRAP, str(root), action, *args],
            cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert not process.stderr, process.stderr
        return process.returncode, json.loads(process.stdout)
    return root, invoke


def test_subprocess_namespace_and_explicit_date_bind_before_work(copied_cli):
    root, invoke = copied_cli
    # Deliberately disagree with the inherited occurrence; explicit CLI date wins.
    code, context = invoke("context", "--session-date", DAY.isoformat(), session="2026-11-17")
    assert code == 0
    runtime = root / "data" / "validation" / NAMESPACE
    assert context["namespace"] == NAMESPACE
    assert context["session_date"] == DAY.isoformat()
    assert Path(context["state_dir"]) == runtime / "state"
    assert Path(context["raw_dir"]) == runtime / "data" / "raw" / DAY.isoformat()
    assert Path(context["records_dir"]) == runtime / "state" / "run_records" / DAY.isoformat() / "us_mid" / "dry"
    assert not runtime.exists()  # Context is read-only.
    assert not (root / "state").exists()


def test_subprocess_env_date_keeps_retry_in_same_namespace_and_session(copied_cli):
    root, invoke = copied_cli
    code, first = invoke("begin")
    assert code == 0 and first["status"] == "admitted"
    before = snapshot(root)
    code, retry = invoke("begin", "--retry")
    assert code == 1 and retry["status"] == "started"
    assert retry["session_date"] == first["session_date"] == DAY.isoformat()
    assert retry["records_dir"] == first["records_dir"]
    assert snapshot(root) == before
    assert not (root / "state").exists()
    # A different namespace is a different run key, not a production fallback.
    code, separate = invoke("begin", namespace="automation-other-test")
    assert code == 0 and separate["status"] == "admitted"
    assert separate["records_dir"] != first["records_dir"]
    assert not (root / "state").exists()
