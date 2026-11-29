"""Capture-race reliability: a half-written raw reply is retried once; a zero-action run
whose only failure was that race finishes on its own capture without new broker calls."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import automation_run
import local_ops
import order_completion as completion
import scheduled_run as runner
from desk_common import MissingData, ts_sgt

SESSION = "2026-11-23"
IDENTITY = {"run": "us_open", "session_date": SESSION, "mode": "live"}
EXECUTED = datetime.fromisoformat("2026-11-23T14:45:00+00:00")
FINISHED = EXECUTED + timedelta(seconds=60)
HISTORY_AT = EXECUTED + timedelta(seconds=65)
LATE = EXECUTED + timedelta(minutes=40)
HISTORY = {"ret_code": 0, "ret_msg": "success", "data": {"orders": []},
           "pagination": {"has_more": False, "next_key": "0"}}
POSITIONS = {"ret_code": 0, "ret_msg": "success", "data": {"positions": []}}
TRUNCATED = {**IDENTITY, "status": "missing", "exit_code": 1,
             "error": "Expecting ',' delimiter: line 1 column 63 (char 62)",
             "error_kind": "truncated-reply"}


def put(path: Path, doc) -> None:
    automation_run.atomic_json(path, doc)


@pytest.fixture
def record(tmp_path, monkeypatch, config):
    state, logs, raw = tmp_path / "state", tmp_path / "logs", tmp_path / "raw"
    for folder in (state, logs, raw):
        folder.mkdir()
    folder = state / "run_records" / SESSION / IDENTITY["run"] / IDENTITY["mode"]
    folder.mkdir(parents=True)
    (raw / "klines").mkdir()
    (state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
    monkeypatch.setattr(runner, "STATE_DIR", state)
    monkeypatch.setattr(runner.time, "sleep", Mock())
    monkeypatch.setattr(local_ops, "slack", Mock(return_value={"posted": True, "error": None}))

    account = {"account_id": config.account_id, "account_title": completion.ACCOUNT_TITLE,
               "account_type": 2, "market_id": runner.US_ACCOUNT_MARKET}
    artifact = {"session_date": SESSION, "run": IDENTITY["run"], "ts_sgt": ts_sgt(EXECUTED),
                "dry_run": False, "orders_allowed": True, "tickets": [], "cancels": []}
    ledger = {"positions": [], "pending_orders": [], "closed_trades": [], "realized_losses": 0,
              "peak_equity": 100000.0, "risk_multiplier": 1.0, "fees_paid": 0.0,
              "realized_pnl": 0.0, "orders_by_date": {}, "last_exit_dates": {},
              "flatten_pending": False}
    output = {"run": IDENTITY["run"], "session_date": SESSION, "dry_run": False,
              "status": "done", "exit_code": 0, "tickets": [], "cancels": []}
    put(state / "ledger.json", ledger)
    put(state / "approved_orders.json", artifact)
    put(folder / "result.json", {**IDENTITY, "status": "done", "exit_code": 0, "output": output,
                                 "executed_at": ts_sgt(EXECUTED), "finished_at": ts_sgt(FINISHED),
                                 "order_artifact": artifact,
                                 "ledger_sha256": completion.ledger_digest(state)})
    put(folder / "work_started.json", {**IDENTITY, "actual_sgt": ts_sgt(EXECUTED)})

    history_path = folder / "order_history_1-1.json"
    positions_path = folder / "order_positions-1.json"
    put(history_path, HISTORY)
    put(positions_path, POSITIONS)
    plan = {"identity": IDENTITY, "raw_dir": str(raw), "supervised": True, "account": account,
            "broker_stamp": ts_sgt(EXECUTED),
            "responses": {"positions": {"path": str(positions_path), "issued_at": ts_sgt(EXECUTED)}},
            "requests": [{"name": "order_history_1", "tool": "sim_trade_history_order_list",
                          "arguments": {"acc_id": config.account_id, "market": 100,
                                        "next_key": "0", "page_size": 100},
                          "issued_at": ts_sgt(HISTORY_AT), "save_to": str(history_path),
                          "attempt": 0}],
            "order_phase": {"actions": [], "cancel_working_entries": False, "stage": "history",
                            "pages": [], "page_count": 0, "next_key": "0", "final": False,
                            "request_names": ["order_history_1"]},
            "phase": "confirm"}
    put(folder / "capture_plan.json", plan)
    put(folder / "capture_failed.json", TRUNCATED)

    def fake_invoke(action, identity):
        assert action == "finish" and identity == IDENTITY
        out = completion.complete(folder, state, logs, identity, config, LATE)
        return (0 if out["status"] == "reconciled" else 1), out

    monkeypatch.setattr(runner, "invoke", Mock(side_effect=fake_invoke))
    return SimpleNamespace(state=state, logs=logs, folder=folder, config=config,
                           history=history_path, positions=positions_path)


def test_zero_action_truncated_capture_finishes_reconciled(record):
    code, out = runner.advance(IDENTITY, record.folder, record.config, LATE)
    assert code == 0 and out["finish"]["status"] == "reconciled", out
    assert not (record.folder / "capture_failed.json").exists()
    assert (record.folder / "capture_failed.recovered.json").exists()
    plan = json.loads((record.folder / "capture_plan.json").read_text())
    assert plan["capture_recovery"]["at"] == LATE.isoformat()
    evidence = json.loads((record.folder / "broker_evidence.json").read_text())
    assert evidence["zero_action_confirmation"] is True
    assert evidence["positions"] == POSITIONS
    assert (record.state / "CONTROL.md").read_text().strip() == "RUN"


def test_zero_action_envelope_refusal_also_recovers(record):
    put(record.folder / "capture_failed.json",
        {**IDENTITY, "status": "missing", "exit_code": 1,
         "error": "missing: paper order history pagination"})
    code, out = runner.advance(IDENTITY, record.folder, record.config, LATE)
    assert code == 0 and out["finish"]["status"] == "reconciled", out
    assert (record.state / "CONTROL.md").read_text().strip() == "RUN"


def test_stale_evidence_without_the_recovery_flag_still_halts(record):
    marker = record.folder / "capture_failed.json"
    marker.unlink()
    plan = json.loads((record.folder / "capture_plan.json").read_text())
    plan["reuse_run_positions"] = True
    put(record.folder / "capture_plan.json", plan)
    code, out = runner.advance(IDENTITY, record.folder, record.config, LATE)
    assert code == 1 and out["finish"]["status"] == "UNRESOLVED"
    assert "fresh broker evidence" in out["finish"]["reason"]
    assert (record.state / "CONTROL.md").read_text().strip() == "HALT"


def test_recovery_refuses_a_failure_that_is_not_truncation(record):
    put(record.folder / "capture_failed.json",
        {**IDENTITY, "status": "missing", "exit_code": 1, "error": "missing: raw response object"})
    with pytest.raises(MissingData, match="capture already failed"):
        runner.advance(IDENTITY, record.folder, record.config, LATE)
    assert (record.folder / "capture_failed.json").exists()


def test_recovery_refuses_a_run_with_orders(record):
    artifact = json.loads((record.state / "approved_orders.json").read_text())
    artifact["tickets"] = [{"approval_id": "x", "status": "refused"}]
    put(record.state / "approved_orders.json", artifact)
    with pytest.raises(MissingData, match="run with orders"):
        runner.advance(IDENTITY, record.folder, record.config, LATE)


def test_recovery_refuses_a_run_with_claims(record):
    claims = record.state / "orders" / "claims" / SESSION / IDENTITY["run"]
    claims.mkdir(parents=True)
    put(claims / "place-abc.json", {"kind": "place", "approval_id": "abc"})
    with pytest.raises(MissingData, match="order claims"):
        runner.advance(IDENTITY, record.folder, record.config, LATE)


def test_truncated_raw_reply_is_retried_once(record, monkeypatch):
    text = json.dumps(HISTORY)
    record.history.write_text(text[:60], encoding="utf-8")
    waits = []
    monkeypatch.setattr(runner.time, "sleep",
                        lambda seconds: (waits.append(seconds), record.history.write_text(text)))
    plan = json.loads((record.folder / "capture_plan.json").read_text())
    assert runner.consume(plan, record.folder, record.config, LATE) is True
    assert waits == [runner.TRUNCATED_REPLY_RETRY_SECONDS]
    assert plan["responses"]["order_history_1"]["path"] == str(record.history)


def test_still_truncated_raw_reply_fails_after_one_retry(record, monkeypatch):
    record.history.write_text(json.dumps(HISTORY)[:60], encoding="utf-8")
    monkeypatch.setattr(runner.time, "sleep", Mock())
    plan = json.loads((record.folder / "capture_plan.json").read_text())
    with pytest.raises(json.JSONDecodeError):
        runner.consume(plan, record.folder, record.config, LATE)


def test_a_rewritten_reply_is_still_rejected_after_the_retry(record, monkeypatch):
    alias = {"ret_code": 0, "ret_msg": "success", "orders": [], "has_more": False}
    record.history.write_text(json.dumps(alias)[:20], encoding="utf-8")
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: record.history.write_text(json.dumps(alias)))
    with pytest.raises(MissingData, match="rewritten"):
        runner.advance(IDENTITY, record.folder, record.config, LATE)
