from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import local_ops


SGT = ZoneInfo("Asia/Singapore")


def at(text):
    return datetime.fromisoformat(text)


def test_schedule_has_every_run():
    sched = local_ops.load_schedule()
    assert set(sched["runs"]) == set(local_ops.RUN_ORDER)
    assert sched["timezone"] == "Asia/Singapore"
    assert sched["late_grace_min"] == 15


def test_open_runs_belong_to_the_same_ny_date():
    sched = local_ops.load_schedule()
    assert local_ops.expected_time("pre_market", datetime(2026, 11, 18).date(), sched) == \
        at("2026-11-18T21:30:00+08:00")
    assert local_ops.expected_time("us_open", datetime(2026, 11, 18).date(), sched) == \
        at("2026-11-18T22:50:00+08:00")


def test_after_midnight_runs_belong_to_the_previous_ny_date():
    sched = local_ops.load_schedule()
    assert local_ops.expected_time("us_mid", datetime(2026, 11, 18).date(), sched) == \
        at("2026-11-19T01:30:00+08:00")
    now = at("2026-11-19T01:30:00+08:00")
    assert local_ops.session_day_for("us_mid", now, sched).isoformat() == "2026-11-18"
    assert local_ops.session_day_for("us_open", now, sched).isoformat() == "2026-11-19"


@pytest.mark.parametrize("run, expression", [
    ("pre_market", "42 21 * * 1-5"), ("us_open", "2 23 * * 1-5"),
    ("us_mid", "42 1 * * 2-6"), ("us_close", "42 4 * * 2-6"),
])
def test_retry_schedules(run, expression):
    assert local_ops.retry_schedule(run) == {
        "kind": "cron", "expression": expression, "timeZone": "Asia/Singapore"}


def test_review_has_no_retry():
    with pytest.raises(ValueError, match="no retry"):
        local_ops.retry_schedule("daily_review")


def test_order_runs_are_live_and_the_final_day_override_is_kept():
    from datetime import date

    sched = local_ops.load_schedule()
    assert sched["date_overrides"] == {"2026-11-27": {"us_open": "live", "us_mid": "live",
                                                      "us_close": "dry"}}
    for day in (date(2026, 11, 20), date(2026, 11, 23), date(2026, 11, 27)):
        assert local_ops.mode_for("us_open", day, sched) == "live"
        assert local_ops.mode_for("us_mid", day, sched) == "live"
        assert local_ops.mode_for("pre_market", day, sched) == "live"
    for day in (date(2026, 11, 20), date(2026, 11, 23)):
        assert local_ops.mode_for("us_close", day, sched) == "live"
    assert local_ops.mode_for("us_close", date(2026, 11, 27), sched) == "dry"
    assert local_ops.mode_for("daily_review", date(2026, 11, 23), sched) == "live"


def test_explicit_session_binding_preserves_real_clock(monkeypatch):
    import desk_common

    now = at("2026-11-19T09:00:00+08:00")
    monkeypatch.setenv("FTSD_SESSION_DATE", "2026-11-18")
    config = local_ops.load_config()
    assert desk_common.session_date(now, config.strategy).isoformat() == "2026-11-18"
    assert local_ops.session_day_for("daily_review", now).isoformat() == "2026-11-18"
    assert not desk_common.in_regular_session(now, config.strategy)


def test_late_is_measured_against_the_grace_minutes():
    config = local_ops.load_config()
    on_time = local_ops.check_start("us_open", at("2026-11-18T22:50:00+08:00"), config)
    assert on_time["late"] is False and on_time["late_min"] == 0.0
    edge = local_ops.check_start("us_open", at("2026-11-18T23:05:00+08:00"), config)
    assert edge["late"] is False and edge["late_min"] == 15.0
    late = local_ops.check_start("us_open", at("2026-11-18T23:06:00+08:00"), config)
    assert late["late"] is True and late["late_min"] == 16.0


def test_closed_days_are_flagged_not_trading(tmp_path, monkeypatch):
    monkeypatch.setattr(local_ops, "STARTS_DIR", tmp_path)
    config = local_ops.load_config()
    closed = local_ops.check_start("pre_market", at("2026-11-26T21:30:00+08:00"), config)
    assert closed["trading_day"] is False


def test_missing_runs_requires_completion_not_start(tmp_path, monkeypatch):
    import run_lifecycle

    monkeypatch.setattr(local_ops, "STARTS_DIR", tmp_path)
    monkeypatch.setattr(local_ops, "STATE_DIR", tmp_path)
    config = local_ops.load_config()
    now = at("2026-11-19T05:00:00+08:00")
    expected = ["pre_market", "us_open", "us_mid", "us_close"]
    assert [m["run"] for m in local_ops.missing_runs(now, config, lookback_sessions=0)] == expected
    started = local_ops.check_start("us_open", at("2026-11-18T22:50:00+08:00"), config)
    local_ops.record_start(started)
    day = at("2026-11-18").date()
    root = tmp_path / "run_records"
    mode = local_ops.load_schedule()["runs"]["us_open"]["mode"]
    run_lifecycle.begin(root, "us_open", day, mode, now)
    assert [m["run"] for m in local_ops.missing_runs(now, config, lookback_sessions=0)] == expected
    run_lifecycle.complete(root, "us_open", day, mode, now, {"status": "done"})
    assert [m["run"] for m in local_ops.missing_runs(now, config, lookback_sessions=0)] == \
        ["pre_market", "us_mid", "us_close"]


def test_start_report_flags_missing_and_late(tmp_path, monkeypatch):
    monkeypatch.setattr(local_ops, "STARTS_DIR", tmp_path)
    monkeypatch.setattr(local_ops, "STATE_DIR", tmp_path)
    report = local_ops.start_report("us_open", at("2026-11-18T23:30:00+08:00"))
    assert report["late"] is True
    assert any("late start" in a for a in report["alerts"])
    assert (tmp_path / "last_start.json").exists()


def test_slack_reports_missing_url_without_echoing_anything(monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    assert local_ops.slack("hello") == {"posted": False, "error": "missing: SLACK_WEBHOOK_URL"}


def test_commit_refuses_paths_outside_state_and_logs():
    assert local_ops._bad_paths(["state/a.json", "logs/b.log"]) == []
    assert local_ops._bad_paths(["scripts/run_cycle.py"]) == ["scripts/run_cycle.py"]


class _Reply:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_slack_prefix_is_opt_in_and_never_leaks_the_url(monkeypatch):
    sent = []

    def fake_urlopen(req, timeout=0):
        sent.append(req.data.decode("utf-8"))
        return _Reply()

    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://example.invalid/hook")
    monkeypatch.setattr(local_ops.urllib.request, "urlopen", fake_urlopen)
    assert local_ops.slack("US Trend Desk line")["posted"] is True
    assert sent[-1] == '{"text": "US Trend Desk line"}'
    monkeypatch.setenv("FTSD_SLACK_PREFIX", "[REHEARSAL] ")
    assert local_ops.slack("US Trend Desk line")["posted"] is True
    assert sent[-1] == '{"text": "[REHEARSAL] US Trend Desk line"}'
