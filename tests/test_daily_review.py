import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import daily_review  # noqa: E402
import finalize_run  # noqa: E402
from load_config import load_config  # noqa: E402


def test_proposal_none_and_valid_advisory():
    config = load_config()
    assert daily_review.check_proposal(None, config) == {"status": "none"}
    ok = daily_review.check_proposal({"field": "entry.min_technical_score", "after": 4,
                                      "evidence": ["t1"], "why": "w", "expected": "e"}, config)
    assert ok["status"] == "advisory" and ok["after"] == 4


def test_proposal_rejections():
    config = load_config()
    assert daily_review.check_proposal({"field": "limits.max_positions", "after": 9,
                                        "evidence": ["t1"]}, config)["status"] == "rejected"
    assert daily_review.check_proposal({"field": "entry.min_technical_score", "after": 9,
                                        "evidence": ["t1"]}, config)["status"] == "rejected"
    assert daily_review.check_proposal({"field": "entry.min_technical_score", "after": 4.5,
                                        "evidence": ["t1"]}, config)["status"] == "rejected"
    assert daily_review.check_proposal({"field": "exit.stop_atr_multiple", "after": 2.5},
                                       config)["status"] == "rejected"


def test_close_out_trades_keeps_last_five_in_order():
    ledger = {"closed_trades": [{"trade_id": str(i), "exit_date": f"2026-11-{10 + i:02d}"}
                                for i in range(8)]}
    rows = daily_review.close_out_trades(ledger)
    assert [r["trade_id"] for r in rows] == ["3", "4", "5", "6", "7"]
    assert daily_review.close_out_trades({}) == []


def test_advice_markdown_marks_advisory_proposal():
    text = daily_review.advice_markdown("2026-11-18", {"market_summary": "quiet", "discipline_notes": ["a"]},
                                        {"status": "advisory", "field": "per_trade.risk_pct", "after": 0.5,
                                         "evidence": ["t1"]})
    assert "## Proposal: advisory" in text and "per_trade.risk_pct -> 0.5" in text


def test_finalize_preflight_needs_competition_account(tmp_path):
    config = load_config()
    (tmp_path / "broker_cash.json").write_text('{"acc_id": "9999999", "fetched_at": "2026-11-18T05:00:00Z"}')
    (tmp_path / "broker_positions.json").write_text('{"acc_id": "9999999", "fetched_at": "2026-11-18T05:00:00Z"}')
    check = finalize_run.preflight("us_open", tmp_path, config)
    assert check["ok"] is False and any("9999999" in p for p in check["problems"])


def test_finalize_preflight_ok_and_frozen(tmp_path):
    config = load_config()
    for name, body in (("broker_cash.json", {"acc_id": config.account_id, "fetched_at": "t"}),
                       ("broker_positions.json", {"acc_id": config.account_id, "fetched_at": "t"})):
        (tmp_path / name).write_text(__import__("json").dumps(body))
    (tmp_path / "CONTROL.md").write_text("RUN\n")
    assert finalize_run.preflight("us_open", tmp_path, config)["ok"] is True
    (tmp_path / "CONTROL.md").write_text("FROZEN\n")
    check = finalize_run.preflight("us_open", tmp_path, config)
    assert check["ok"] is False and any("FROZEN" in p for p in check["problems"])


@pytest.fixture
def review_run(monkeypatch, tmp_path):
    from desk_common import ts_sgt

    now = datetime.fromisoformat("2026-11-19T01:00:00.123456+00:00")
    summary = {"session_date": "2026-11-18", "run": "daily_review", "status": "done",
               "exit_code": 0, "ts_sgt": ts_sgt(now)}
    cycles, seats, posted = [], [], []
    coach = {"text": json.dumps({"market_summary": "fixture review", "config_proposal": None}),
             "session_id": "coach-fixture", "credits": 1.5, "status": "idle", "alert": False}
    monkeypatch.setattr(daily_review, "STATE_DIR", tmp_path)
    monkeypatch.setattr(daily_review, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(daily_review.local_ops, "start_report", lambda *args: {
        "session_date": "2026-11-18", "trading_day": True, "alerts": []})
    monkeypatch.setattr(daily_review.local_ops, "run_cycle", lambda *args, **kwargs:
                        (cycles.append((args, kwargs)) or (0, "", None)))
    ledger = {"closed_trades": [
        {"trade_id": f"t{i}", "exit_date": f"2026-11-{10 + i:02d}", "ticker": "AAA",
         "pnl_net": 1.0, "r_multiple": 0.5, "exit_type": "target"} for i in range(5)]}
    monkeypatch.setattr(daily_review, "read_json", lambda path, default=None:
                        summary if path.name == "run_summary.json"
                        else ledger if path.name == "ledger.json" else default)
    monkeypatch.setattr(daily_review.local_ops, "slack", lambda text:
                        (posted.append(text) or {"posted": True, "error": None}))

    def seat(name, *args, **kwargs):
        seats.append(name)
        return coach

    monkeypatch.setattr(daily_review.seat_call, "run_seat", seat)
    return {"now": now, "summary": summary, "cycles": cycles, "seats": seats,
            "posted": posted, "coach": coach, "path": tmp_path}


def test_review_current_success_reports_flat_cloud_credits(review_run):
    run = review_run
    assert daily_review.run(run["now"], dry_run=False) == 0
    assert run["cycles"] == [(("daily_review",), {
        "dry_run": False, "now": run["now"], "session_day": "2026-11-18"})]
    assert run["seats"] == ["coach"]
    out = json.loads((run["path"] / "advice.json").read_text())
    assert out["status"] == "done" and out["slack"]["posted"] is True
    assert out["cloud"] == {k: run["coach"][k] for k in ("session_id", "credits", "status", "alert")}
    assert len(run["posted"]) == 1
    assert f"cloud {run['coach']['credits']} cr" in run["posted"][0]
    assert "fixture review" in (run["path"] / "logs" / "reviews" / "2026-11-18.md").read_text()


@pytest.mark.parametrize("field, value", [
    ("session_date", "2026-11-17"),
    ("run", "us_close"),
    ("status", "running"),
    ("status", "missing"),
    ("status", None),
    ("exit_code", 1),
    ("exit_code", None),
    ("ts_sgt", "2026-11-19T08:59:00+08:00"),
    ("ts_sgt", None),
])
def test_review_rejects_incomplete_or_stale_summary(review_run, field, value):
    run = review_run
    if value is None:
        run["summary"].pop(field)
    else:
        run["summary"][field] = value

    assert daily_review.run(run["now"], dry_run=False) == 1
    assert len(run["cycles"]) == 1
    assert run["seats"] == []
    out = json.loads((run["path"] / "advice.json").read_text())
    assert out["status"] == "missing" and out["advice"] is None
    assert any("run_summary.json" in alert for alert in out["alerts"])
    assert len(run["posted"]) == 1 and "missing" in run["posted"][0] and "WARN" in run["posted"][0]
    assert not (run["path"] / "logs").exists()


def test_coach_progress_counts_only_new_non_test_fire_trades():
    ledger = {"closed_trades": [
        {"trade_id": "a", "exit_date": "2026-11-10"},
        {"trade_id": "b", "exit_date": "2026-11-11"},
        {"trade_id": "c", "exit_date": "2026-11-12"},
        {"trade_id": "d", "exit_date": "2026-11-13"},
        {"trade_id": "e", "exit_date": "2026-11-14"},
        {"trade_id": "f", "exit_date": "2026-11-15", "test_fire": True},
        {"trade_id": "g"},
    ]}
    assert daily_review.coach_progress(ledger, None) == {
        "due": True, "new_trades": 5, "closed_total": 5, "trade_ids": ["a", "b", "c", "d", "e"]}
    assert daily_review.coach_progress(ledger, {"coach_marker": {"trade_ids": ["a", "b", "c", "d"]}}) == {
        "due": False, "new_trades": 1, "closed_total": 5, "trade_ids": ["a", "b", "c", "d", "e"]}
    assert daily_review.coach_progress({}, None)["due"] is False


def test_review_skips_coach_under_five_new_trades(review_run, monkeypatch):
    run = review_run
    monkeypatch.setattr(daily_review, "read_json", lambda path, default=None:
                        run["summary"] if path.name == "run_summary.json"
                        else {"closed_trades": [{"trade_id": "t1", "exit_date": "2026-11-18"}]}
                        if path.name == "ledger.json" else default)
    assert daily_review.run(run["now"], dry_run=False) == 0
    assert run["seats"] == []
    out = json.loads((run["path"] / "advice.json").read_text())
    assert out["status"] == "done" and out["cloud"]["skipped"] is True
    assert out["coach"]["new_trades"] == 1 and out["coach"]["min_new_trades"] == 5
    assert out["coach_marker"] == {"trade_ids": [], "run_at": None}
    assert "cloud skipped" in run["posted"][0]


def test_review_dry_run_needs_no_live_summary_or_cloud(review_run):
    run = review_run
    run["summary"].clear()
    assert daily_review.run(run["now"], dry_run=True) == 0
    assert len(run["cycles"]) == 1 and run["cycles"][0][1]["dry_run"] is True
    assert run["seats"] == [] and run["posted"] == []
    out = json.loads((run["path"] / "advice.json").read_text())
    assert out["status"] == "dry_run"
