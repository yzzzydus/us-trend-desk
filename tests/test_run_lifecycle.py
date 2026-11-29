"""Synthetic lifecycle records only; no production state, accounts or services."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

import run_lifecycle as lifecycle


DAY = date(2026, 11, 18)
NOW = datetime.fromisoformat("2026-11-18T23:59:00.123456+08:00")
LATER = datetime.fromisoformat("2026-11-19T01:35:00+08:00")


@pytest.fixture
def root(tmp_path):
    return tmp_path / "state" / "run_records"


@pytest.fixture
def calendar_config():
    return SimpleNamespace(strategy={"calendar": {
        "window": {"start": DAY, "end": DAY}, "us_closed": [],
    }})


@pytest.fixture
def schedule():
    return {"timezone": "Asia/Singapore", "runs": {
        "pre_market": {"time": "21:30", "session_offset": 0},
        "us_open": {"time": "22:50", "session_offset": 0},
        "us_mid": {"time": "01:30", "session_offset": 1},
        "us_close": {"time": "04:30", "session_offset": 1},
        "daily_review": {"time": "09:00", "session_offset": 1},
    }}


def marker(root, name="started", run="us_open", day=DAY, mode="dry"):
    return root / day.isoformat() / run / mode / f"{name}.json"


def snapshot(root):
    """Include bytes and modification times to detect rewrites on no-op paths."""
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in root.rglob("*") if path.is_file()}


def write_marker(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")


def finish(root, run="us_open", day=DAY, mode="dry"):
    lifecycle.begin(root, run, day, mode, NOW)
    return lifecycle.complete(root, run, day, mode, LATER, {"result": "synthetic"})


def test_begin_persists_actual_timestamp_and_explicit_key(root):
    admitted = lifecycle.begin(root, "us_open", DAY, "dry", NOW)
    assert admitted == {
        "run": "us_open", "session_date": DAY.isoformat(), "mode": "dry",
        "status": "admitted", "started_at": NOW.isoformat(), "retry": False,
    }
    assert json.loads(marker(root).read_text()) == {**admitted, "status": "started"}
    assert not marker(root, "completed").exists()


@pytest.mark.parametrize("retry", [False, True])
def test_missing_retry_is_admitted_only_once(root, retry):
    assert lifecycle.begin(root, "us_open", DAY, "dry", NOW, retry)["status"] == "admitted"
    before = snapshot(root)
    blocked = lifecycle.begin(root, "us_open", DAY, "dry", LATER, retry=True)
    assert blocked["status"] == "started"
    assert blocked["retry"] is retry
    assert blocked["started_at"] == NOW.isoformat()
    assert snapshot(root) == before


def test_completed_begin_is_true_noop_even_for_retry(root, monkeypatch):
    completed = finish(root)
    before = snapshot(root)
    original_open = Path.open

    def read_only(path, mode="r", *args, **kwargs):
        assert not any(flag in mode for flag in "wax+")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read_only)
    assert lifecycle.begin(root, "us_open", DAY, "dry", LATER, retry=True) == completed
    assert snapshot(root) == before


@pytest.mark.parametrize("contents", ["", "{", "{}", "null", "[]", '{"status":"completed"}'])
def test_existing_partial_start_always_blocks(root, contents):
    write_marker(marker(root), contents)
    before = snapshot(root)
    blocked = lifecycle.begin(root, "us_open", DAY, "dry", NOW, retry=True)
    assert blocked == {
        "run": "us_open", "session_date": DAY.isoformat(), "mode": "dry",
        "status": "started", "started_at": "missing", "retry": True,
    }
    assert snapshot(root) == before


def test_unreadable_start_always_blocks(root, monkeypatch):
    lifecycle.begin(root, "us_open", DAY, "dry", NOW)
    before = snapshot(root)
    original_read = Path.read_text

    def deny_start(path, *args, **kwargs):
        if path == marker(root):
            raise PermissionError("synthetic read failure")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_start)
    blocked = lifecycle.begin(root, "us_open", DAY, "dry", LATER, retry=True)
    assert blocked["status"] == "started"
    assert blocked["started_at"] == "missing"
    assert snapshot(root) == before


def test_failed_start_write_keeps_blocking_marker(root, monkeypatch):
    def fail_write(*args, **kwargs):
        raise OSError("synthetic write failure")

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle.json, "dump", fail_write)
        with pytest.raises(OSError, match="synthetic"):
            lifecycle.begin(root, "us_open", DAY, "dry", NOW)
    assert marker(root).read_bytes() == b""
    assert lifecycle.begin(root, "us_open", DAY, "dry", LATER, retry=True)["status"] == "started"
    assert not marker(root, "completed").exists()


def test_modes_runs_and_dates_are_separate_keys(root):
    finish(root)
    cases = [("us_open", DAY, "live"), ("us_mid", DAY, "dry"),
             ("us_open", DAY + timedelta(days=1), "dry")]
    for run, day, mode in cases:
        assert lifecycle.begin(root, run, day, mode, LATER)["status"] == "admitted"
    assert lifecycle.begin(root, "us_open", DAY, "dry", LATER)["status"] == "completed"
    assert not marker(root, "completed", mode="live").exists()


def test_simultaneous_begin_has_exactly_one_admission(root):
    workers = 16
    barrier = Barrier(workers)

    def attempt(_):
        barrier.wait(timeout=10)
        return lifecycle.begin(root, "us_open", DAY, "dry", NOW, retry=True)["status"]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        statuses = list(pool.map(attempt, range(workers)))
    assert statuses.count("admitted") == 1
    assert statuses.count("started") == workers - 1
    stored = json.loads(marker(root).read_text())
    assert stored["status"] == "started"
    assert stored["retry"] is True


def test_explicit_ny_session_survives_sgt_midnight(root):
    admitted = lifecycle.begin(root, "us_open", DAY, "dry", NOW)
    blocked = lifecycle.begin(root, "us_open", DAY, "dry", LATER, retry=True)
    assert blocked["status"] == "started"
    completed = lifecycle.complete(root, "us_open", DAY, "dry", LATER, {})
    assert completed["session_date"] == DAY.isoformat()
    assert completed["started_at"] == admitted["started_at"]
    assert completed["completed_at"] == LATER.isoformat()
    assert sorted(path.name for path in root.iterdir()) == [DAY.isoformat()]


@pytest.mark.parametrize("contents", ["", "{", "{}", "null", "[]"])
def test_corrupt_completed_fails_closed_without_any_writes(root, contents):
    write_marker(marker(root, "completed"), contents)
    before = snapshot(root)
    with pytest.raises(ValueError, match="missing"):
        lifecycle.begin(root, "us_open", DAY, "dry", NOW, retry=True)
    assert snapshot(root) == before
    assert not marker(root).exists()


@pytest.mark.parametrize("field,value", [
    ("run", "us_mid"), ("session_date", "2026-11-19"), ("mode", "live"),
    ("status", "started"), ("started_at", "missing"), ("retry", "true"),
    ("completed_at", "2026-11-19T01:35:00"), ("evidence", None),
])
def test_completed_must_have_valid_matching_fields(root, field, value):
    record = finish(root)
    record[field] = value
    marker(root, "completed").write_text(json.dumps(record), encoding="utf-8")
    before = snapshot(root)
    with pytest.raises(ValueError, match="missing"):
        lifecycle.begin(root, "us_open", DAY, "dry", LATER, retry=True)
    with pytest.raises(ValueError, match="missing"):
        lifecycle.complete(root, "us_open", DAY, "dry", LATER, {})
    assert snapshot(root) == before


def test_cannot_complete_without_start(root):
    with pytest.raises(ValueError, match="missing.*started"):
        lifecycle.complete(root, "us_open", DAY, "dry", LATER, {})
    assert not root.exists()


@pytest.mark.parametrize("contents", ["", "{", "{}", "null", "[]"])
def test_cannot_complete_partial_start(root, contents):
    write_marker(marker(root), contents)
    before = snapshot(root)
    with pytest.raises(ValueError, match="missing.*started"):
        lifecycle.complete(root, "us_open", DAY, "dry", LATER, {})
    assert snapshot(root) == before


@pytest.mark.parametrize("field,value", [
    ("run", "us_mid"), ("session_date", "2026-11-19"), ("mode", "live"),
    ("status", "admitted"), ("started_at", "missing"), ("retry", None),
])
def test_cannot_complete_mismatched_start(root, field, value):
    lifecycle.begin(root, "us_open", DAY, "dry", NOW)
    stored = json.loads(marker(root).read_text())
    stored[field] = value
    marker(root).write_text(json.dumps(stored), encoding="utf-8")
    before = snapshot(root)
    with pytest.raises(ValueError, match="missing.*started"):
        lifecycle.complete(root, "us_open", DAY, "dry", LATER, {})
    assert snapshot(root) == before
    assert lifecycle.begin(root, "us_open", DAY, "dry", LATER)["status"] == "started"


def test_complete_uses_same_directory_atomic_replace(root, monkeypatch):
    lifecycle.begin(root, "us_open", DAY, "dry", NOW, retry=True)
    started_bytes = marker(root).read_bytes()
    evidence = {"summary": "synthetic", "artifacts": ["test-result.json"], "ok": True}
    original_replace = lifecycle.os.replace
    replacements = []

    def inspect_replace(source, destination):
        assert source.parent == destination.parent == marker(root).parent
        assert source != destination
        assert not destination.exists()
        pending = json.loads(source.read_text())
        assert pending["status"] == "completed"
        assert pending["evidence"] == evidence
        replacements.append((source, destination))
        return original_replace(source, destination)

    monkeypatch.setattr(lifecycle.os, "replace", inspect_replace)
    completed = lifecycle.complete(root, "us_open", DAY, "dry", LATER, evidence)
    assert completed["started_at"] == NOW.isoformat()
    assert completed["completed_at"] == LATER.isoformat()
    assert completed["retry"] is True
    assert completed["evidence"] == evidence
    assert json.loads(marker(root, "completed").read_text()) == completed
    assert marker(root).read_bytes() == started_bytes
    assert len(replacements) == 1
    assert not replacements[0][0].exists()
    assert {p.name for p in marker(root).parent.iterdir()} == {"started.json", "completed.json"}


def test_repeated_completion_returns_original_bytes_and_evidence(root, monkeypatch):
    completed = finish(root)
    before = snapshot(root)

    def no_replace(*args, **kwargs):
        pytest.fail("Repeated completion must not replace a marker")

    monkeypatch.setattr(lifecycle.os, "replace", no_replace)
    result = lifecycle.complete(root, "us_open", DAY, "dry", LATER + timedelta(hours=1),
                                {"would_fail_serialization": object()})
    assert result == completed
    assert snapshot(root) == before


@pytest.mark.parametrize("evidence,error", [
    ({"not_json": object()}, TypeError), ({"not_finite": float("nan")}, ValueError),
    ([], ValueError),
])
def test_failed_completion_serialization_leaves_no_marker_or_temp(root, evidence, error):
    lifecycle.begin(root, "us_open", DAY, "dry", NOW)
    before = snapshot(root)
    with pytest.raises(error):
        lifecycle.complete(root, "us_open", DAY, "dry", LATER, evidence)
    assert snapshot(root) == before
    assert list(marker(root).parent.iterdir()) == [marker(root)]
    assert lifecycle.begin(root, "us_open", DAY, "dry", LATER, retry=True)["status"] == "started"


def test_failed_replace_cleans_temp_and_keeps_start(root, monkeypatch):
    lifecycle.begin(root, "us_open", DAY, "dry", NOW)
    before = snapshot(root)

    def fail_replace(source, destination):
        assert source.exists()
        assert source.parent == destination.parent
        raise OSError("synthetic replace failure")

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle.os, "replace", fail_replace)
        with pytest.raises(OSError, match="synthetic"):
            lifecycle.complete(root, "us_open", DAY, "dry", LATER, {})
    assert snapshot(root) == before
    assert list(marker(root).parent.iterdir()) == [marker(root)]
    assert lifecycle.complete(root, "us_open", DAY, "dry", LATER, {})["status"] == "completed"


def test_missed_reports_started_but_incomplete_and_never_writes(root, calendar_config, schedule):
    lifecycle.begin(root, "us_open", DAY, "dry", NOW)
    finish(root, run="pre_market", mode="live")
    before = snapshot(root)
    now = datetime.fromisoformat("2026-11-19T05:00:00+08:00")
    missing = lifecycle.missed(root, now, calendar_config, schedule)
    assert [row["run"] for row in missing] == ["us_open", "us_mid", "us_close"]
    assert all(row["mode"] == "dry" and row["session_date"] == DAY.isoformat() for row in missing)
    assert missing[0]["expected_sgt"] == "2026-11-18T22:50:00+08:00"
    assert snapshot(root) == before


def test_missed_does_not_create_root_or_include_future_and_test_fire(root, calendar_config, schedule):
    schedule["runs"]["test_fire"] = {}  # Must be ignored even without a schedule time.
    due = datetime.fromisoformat("2026-11-18T21:30:00+08:00")
    assert lifecycle.missed(root, due - timedelta(microseconds=1), calendar_config, schedule) == []
    rows = lifecycle.missed(root, due, calendar_config, schedule)
    assert rows == [{"run": "pre_market", "session_date": DAY.isoformat(), "mode": "live",
                     "expected_sgt": due.isoformat(timespec="seconds")}]
    assert not root.exists()


@pytest.mark.parametrize("run,mode,other", [
    ("us_open", "live", "dry"), ("pre_market", "dry", "live"),
    ("us_mid", "live", "dry"), ("us_close", "live", "dry"),
    ("daily_review", "dry", "live"),
])
def test_missed_respects_configured_modes(root, calendar_config, schedule, run, mode, other):
    schedule["runs"] = {run: {**schedule["runs"][run], "mode": mode}}
    now = datetime.fromisoformat("2026-11-19T10:00:00+08:00")
    finish(root, run=run, mode=other)
    rows = lifecycle.missed(root, now, calendar_config, schedule)
    assert [row["mode"] for row in rows] == [mode]


def test_missed_uses_a_session_date_override(root, calendar_config, schedule):
    schedule["runs"]["us_mid"] = {**schedule["runs"]["us_mid"], "mode": "dry"}
    schedule["date_overrides"] = {DAY.isoformat(): {"us_mid": "live"}}
    now = datetime.fromisoformat("2026-11-19T10:00:00+08:00")
    finish(root, run="us_mid", mode="dry")
    rows = [row for row in lifecycle.missed(root, now, calendar_config, schedule) if row["run"] == "us_mid"]
    assert [row["mode"] for row in rows] == ["live"]
    finish(root, run="us_mid", mode="live")
    assert [row for row in lifecycle.missed(root, now, calendar_config, schedule) if row["run"] == "us_mid"] == []


@pytest.mark.parametrize("run,mode", [
    ("us_open", "dry"), ("us_mid", "dry"), ("us_close", "dry"),
    ("pre_market", "live"), ("daily_review", "live"),
])
def test_missed_uses_default_mode(root, calendar_config, schedule, run, mode):
    schedule["runs"] = {run: schedule["runs"][run]}
    now = datetime.fromisoformat("2026-11-19T10:00:00+08:00")
    assert lifecycle.missed(root, now, calendar_config, schedule)[0]["mode"] == mode
    finish(root, run=run, mode=mode)
    assert lifecycle.missed(root, now, calendar_config, schedule) == []


@pytest.mark.parametrize("contents", ["", "{}", '{"status":"completed"}'])
def test_missed_treats_corrupt_completion_as_missing(root, calendar_config, schedule, contents):
    schedule["runs"] = {"us_open": schedule["runs"]["us_open"]}
    write_marker(marker(root, "completed"), contents)
    before = snapshot(root)
    rows = lifecycle.missed(root, LATER, calendar_config, schedule)
    assert [row["run"] for row in rows] == ["us_open"]
    assert snapshot(root) == before


def test_missed_only_inclusive_window_trading_days_not_holiday_or_weekend(root, calendar_config):
    calendar_config.strategy["calendar"] = {
        "window": {"start": date(2026, 11, 20), "end": date(2026, 11, 27)},
        "us_closed": [date(2026, 11, 26)],
    }
    schedule = {"runs": {"us_open": {"time": "22:50", "session_offset": 0}}}
    before = datetime.fromisoformat("2026-11-19T23:00:00+08:00")
    after = datetime.fromisoformat("2026-11-30T23:00:00+08:00")
    assert lifecycle.missed(root, before, calendar_config, schedule) == []
    rows = lifecycle.missed(root, after, calendar_config, schedule)
    assert [row["session_date"] for row in rows] == [
        "2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27",
    ]
    assert not root.exists()


def test_missed_includes_after_midnight_occurrence_for_last_window_day(root, calendar_config):
    schedule = {"runs": {"us_mid": {"time": "01:30", "session_offset": 1}}}
    assert lifecycle.missed(root, NOW, calendar_config, schedule) == []
    rows = lifecycle.missed(root, LATER, calendar_config, schedule)
    assert rows == [{"run": "us_mid", "session_date": DAY.isoformat(), "mode": "dry",
                     "expected_sgt": "2026-11-19T01:30:00+08:00"}]


def test_caller_supplied_validation_root_is_separate(root, tmp_path, calendar_config, schedule):
    validation_root = tmp_path / "validation" / "run_records"
    finish(validation_root)
    assert not root.exists()
    schedule["runs"] = {"us_open": schedule["runs"]["us_open"]}
    assert lifecycle.missed(validation_root, LATER, calendar_config, schedule) == []
    assert lifecycle.missed(root, LATER, calendar_config, schedule)[0]["run"] == "us_open"
    assert not root.exists()
    assert lifecycle.begin(root, "us_open", DAY, "dry", NOW)["status"] == "admitted"
    assert lifecycle.begin(validation_root, "us_open", DAY, "dry", NOW)["status"] == "completed"
    assert not marker(root, "completed").exists()


def acknowledge(root, entries):
    root.mkdir(parents=True, exist_ok=True)
    (root / "acknowledged.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")


def test_acknowledged_keys_are_skipped_exactly(root, calendar_config, schedule):
    schedule["runs"] = {run: schedule["runs"][run] for run in ("pre_market", "us_open", "us_mid")}
    acknowledge(root, [{"session_date": DAY.isoformat(), "run": "us_open", "mode": "dry"},
                       {"session_date": DAY.isoformat(), "run": "pre_market", "mode": "live"}])
    assert lifecycle.missed(root, LATER, calendar_config, schedule) == [
        {"run": "us_mid", "session_date": DAY.isoformat(), "mode": "dry",
         "expected_sgt": "2026-11-19T01:30:00+08:00"}]

    # The same run in another mode is a different key and still alerts.
    schedule["runs"]["us_open"]["mode"] = "live"
    assert [row["run"] + ":" + row["mode"]
            for row in lifecycle.missed(root, LATER, calendar_config, schedule)] == [
        "us_open:live", "us_mid:dry"]


@pytest.mark.parametrize("contents", [
    "", "{", "{}", "[]", '{"entries": {}}', '{"entries": [{"run": "us_open"}]}',
    '{"entries": [{"session_date": "2026-11-18", "run": "us_open", "mode": 1}]}',
])
def test_unreadable_acknowledgements_silence_nothing(root, calendar_config, schedule, contents):
    schedule["runs"] = {"us_open": schedule["runs"]["us_open"]}
    root.mkdir(parents=True, exist_ok=True)
    (root / "acknowledged.json").write_text(contents, encoding="utf-8")
    assert [row["run"] for row in lifecycle.missed(root, LATER, calendar_config, schedule)] == ["us_open"]
