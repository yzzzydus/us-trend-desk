"""Wrapper safety with temporary state and the real, offline cycle implementation."""

import json
from datetime import datetime
from unittest.mock import Mock

import pytest

from conftest import confirmed, write_skeptic
from desk_common import session_date, ts_sgt, write_json
import local_ops
import order_run
import run_cycle as rc
from test_run_cycle import WED_10ET, force, kill_setup, read, setup, snapshot_files


@pytest.fixture
def bind(monkeypatch):
    # No subprocesses, cloud sync, webhook or broker calls may escape these tests.
    monkeypatch.setattr(local_ops.subprocess, "run", Mock(side_effect=AssertionError("no subprocess")))
    monkeypatch.setattr(local_ops.urllib.request, "urlopen", Mock(side_effect=AssertionError("no network")))
    monkeypatch.setattr(rc.sync_memory, "sync_from_env", Mock(side_effect=AssertionError("no cloud")))
    slack = Mock(return_value={"posted": True})
    monkeypatch.setattr(local_ops, "slack", slack)

    def attach(paths, config):
        monkeypatch.setattr(order_run, "STATE_DIR", paths.state)
        monkeypatch.setattr(order_run, "load_config", lambda: config)
        monkeypatch.setattr(local_ops, "STATE_DIR", paths.state)
        monkeypatch.setattr(local_ops, "STARTS_DIR", paths.logs / "run_starts")
        start = Mock(wraps=local_ops.start_report)
        monkeypatch.setattr(local_ops, "start_report", start)

        def cycle(run, *, dry_run, now, session_day):
            assert session_day == session_date(now, config.strategy).isoformat()
            lines = []
            code = rc.cycle(run, dry_run=dry_run, config=config, now=now,
                            tickers=list(config.strategy["universe"]), paths=paths, log=lines.append)
            return code, "\n".join(lines), paths.logs / "cycle.log"

        child = Mock(side_effect=cycle)
        monkeypatch.setattr(local_ops, "run_cycle", child)
        return child, start, slack

    return attach


def invoke(capsys, now=WED_10ET, *, dry=False, run="us_open"):
    args = ["--run", run, "--now", now.isoformat()]
    code = order_run.main(args + (["--dry-run"] if dry else []))
    return code, json.loads(capsys.readouterr().out)


def seed_artifacts(paths, config, now=WED_10ET, *, dry=False):
    """Deliberately hazardous old output, even matching this invocation's timestamp."""
    identity = {"session_date": session_date(now, config.strategy).isoformat(), "run": "us_open",
                "dry_run": dry, "ts_sgt": ts_sgt(now)}
    summary = {**identity, "status": "done", "exit_code": 0, "control_state": "RUN",
               "counts": {"tickets_ready": 1}, "warnings": []}
    approach = {**identity, "orders_allowed": True,
                "tickets": [{"status": "ready", "approval_id": "old-ready"}],
                "cancels": [{"tool": "sim_trade_modify_order", "args": {"order_id": "old-cancel"}}]}
    write_json(paths.state / "run_summary.json", summary)
    write_json(paths.state / "approved_orders.json", approach)
    write_json(paths.state / "candidates.json", {**identity, "rows": [{"action": "CANDIDATE"}]})
    return summary, approach


def assert_no_actions(out):
    assert out["tickets"] == []
    assert out["cancels"] == []
    assert out["next"].startswith("nothing")


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("second_now", [WED_10ET, datetime.fromisoformat("2026-11-19T01:30:00+08:00")])
def test_second_real_us_open_is_noop_even_with_ready_ticket(
        tmp_path, config, bind, capsys, dry, second_now):
    c = confirmed(config)
    paths = kill_setup(tmp_path, c, WED_10ET, "us_open")
    child, start, slack = bind(paths, c)
    code, first = invoke(capsys)
    assert code == 0 and first["status"] == "done"
    orders = read(paths, "approved_orders.json")
    assert first["tickets"] == orders["tickets"]
    assert first["tickets"] and all(t["status"] == "ready" for t in first["tickets"])
    assert first["cancels"] == orders["cancels"] == []
    assert [r["key"] for r in read(paths, "runs.json")] == ["2026-11-18:us_open"]
    assert read(paths, "ledger.json")["pending_orders"]
    before = snapshot_files(tmp_path)

    code, second = invoke(capsys, second_now, dry=dry)
    assert code == 0 and second["status"] == "duplicate"
    assert second["session_date"] == "2026-11-18"
    assert second["counts"] is None and second["equity"] is None
    assert_no_actions(second)
    # Includes ledger, runs, approved orders, summary, candidates and pending reports.
    assert snapshot_files(tmp_path) == before
    child.assert_called_once()
    start.assert_called_once()
    slack.assert_called_once()


@pytest.mark.parametrize("old_key", ["2026-11-17:us_open", "2026-11-18:us_mid"])
def test_other_run_key_does_not_block_normal_entry(tmp_path, config, monkeypatch, bind, capsys, old_key):
    c = confirmed(config)
    paths = setup(tmp_path, c, WED_10ET)
    force(monkeypatch, {"NVDA": {}})
    write_skeptic(paths.state, "2026-11-18", {"NVDA": {"vote": "BUY"}})
    write_json(paths.state / "runs.json", [{"key": old_key}])
    seed_artifacts(paths, c)
    bind(paths, c)
    code, out = invoke(capsys)
    assert code == 0 and out["status"] == "done"
    assert [(t["ticker"], t["status"]) for t in out["tickets"]] == [("NVDA", "ready")]
    assert out["cancels"] == []
    assert [r["key"] for r in read(paths, "runs.json")] == [old_key, "2026-11-18:us_open"]


def test_dry_previews_never_emit_ready_tickets_or_cancels(tmp_path, config, bind, capsys):
    c = confirmed(config)
    paths = kill_setup(tmp_path, c, WED_10ET, "us_open")
    seed_artifacts(paths, c)
    _, _, slack = bind(paths, c)
    names = ("ledger.json", "runs.json", "order_reports.json", "run_summary.json")
    before = {n: (paths.state / n).read_bytes() for n in names}
    for _ in range(2):
        code, out = invoke(capsys, dry=True)
        assert code == 0 and out["status"] == "dry_run"
        assert out["tickets"] and all(t["status"] == "dry_run" for t in out["tickets"])
        assert out["cancels"] == []
        assert read(paths, "approved_orders.json")["cancel_working_entries"] is True
        assert out["next"] == "nothing: dry run"
        assert {n: (paths.state / n).read_bytes() for n in names} == before
    slack.assert_not_called()


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("exit_code", [0, 1, 2, 3])
def test_unchanged_same_timestamp_artifacts_never_leak_on_return(
        tmp_path, config, bind, capsys, dry, exit_code):
    c = confirmed(config)
    paths = setup(tmp_path, c, WED_10ET)
    seed_artifacts(paths, c, dry=dry)
    child, _, _ = bind(paths, c)
    child.side_effect = None
    child.return_value = (exit_code, "early return", paths.logs / "cycle.log")
    before = snapshot_files(paths.state)
    code, out = invoke(capsys, dry=dry)
    assert code == exit_code
    assert out["status"] == ("failed" if exit_code else "missing")
    assert out["counts"] is None and out["equity"] is None
    assert_no_actions(out)
    assert {p: p.read_bytes() for p in before} == before


def test_real_missing_data_failure_cannot_replay_old_actions(tmp_path, config, bind, capsys):
    c = confirmed(config)
    paths = setup(tmp_path, c, WED_10ET)
    seed_artifacts(paths, c)
    for path in paths.raw.glob("snapshot_*.json"):
        path.unlink()
    bind(paths, c)
    before = snapshot_files(paths.state)
    code, out = invoke(capsys)
    assert code == 1 and out["status"] == "failed"
    assert_no_actions(out)
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize("now,dry", [("2026-11-26T15:00:00+00:00", False),
                                     ("2026-11-26T15:00:00+00:00", True),
                                     ("2026-11-30T15:00:00+00:00", False)])
def test_real_calendar_early_return_cannot_replay_old_actions(tmp_path, config, bind, capsys, now, dry):
    c = confirmed(config)
    now = datetime.fromisoformat(now)
    paths = setup(tmp_path, c, now)
    seed_artifacts(paths, c, now, dry=dry)
    bind(paths, c)
    before = snapshot_files(paths.state)
    code, out = invoke(capsys, now, dry=dry)
    assert code == 0 and out["status"] == "missing"
    assert_no_actions(out)
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize("artifact,field,value", [
    ("approved_orders.json", "session_date", "2026-11-17"),
    ("approved_orders.json", "run", "us_mid"),
    ("approved_orders.json", "ts_sgt", "2026-11-18T22:50:00+08:00"),
    ("approved_orders.json", "dry_run", True),
    ("approved_orders.json", "orders_allowed", False),
    ("run_summary.json", "status", "running"),
    ("run_summary.json", "exit_code", 1),
    ("run_summary.json", "run", "us_mid"),
    ("runs.json", "key", "2026-11-17:us_open"),
    ("runs.json", "ts_sgt", "2026-11-18T22:50:00+08:00"),
])
def test_new_files_still_need_structured_completion_match(
        tmp_path, config, bind, capsys, artifact, field, value):
    c = confirmed(config)
    paths = setup(tmp_path, c, WED_10ET)
    child, _, _ = bind(paths, c)

    def mismatched_cycle(*args, **kwargs):
        summary, _ = seed_artifacts(paths, c)
        write_json(paths.state / "runs.json", [{"key": "2026-11-18:us_open",
                   **{k: summary[k] for k in ("run", "session_date", "ts_sgt")}}])
        doc = read(paths, artifact)
        (doc[0] if artifact == "runs.json" else doc)[field] = value
        write_json(paths.state / artifact, doc)
        return 0, "done", paths.logs / "cycle.log"

    child.side_effect = mismatched_cycle
    code, out = invoke(capsys)
    assert code == 0 and out["status"] == "missing"
    assert_no_actions(out)


def test_duplicate_committed_after_precheck_with_identical_now_is_suppressed(tmp_path, config, bind, capsys):
    c = confirmed(config)
    paths = kill_setup(tmp_path, c, WED_10ET, "us_open")
    child, _, slack = bind(paths, c)
    real_cycle = child.side_effect
    committed = {}

    def racing_cycle(*args, **kwargs):
        # The other invocation commits after the wrapper's precheck/snapshot.
        assert real_cycle(*args, **kwargs)[0] == 0
        committed.update(snapshot_files(paths.state))
        return real_cycle(*args, **kwargs)  # This invocation's child really skips.

    child.side_effect = racing_cycle
    code, out = invoke(capsys)
    assert code == 0 and out["status"] == "duplicate"
    assert_no_actions(out)
    assert snapshot_files(paths.state) == committed
    assert read(paths, "approved_orders.json")["tickets"]
    assert read(paths, "approved_orders.json")["cancel_working_entries"] is True
    slack.assert_not_called()
