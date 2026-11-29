"""Offline watchdog tests: registry and delivery are always mocked."""

import builtins
import copy
import importlib.util
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

import watchdog

DAY = date(2026, 11, 19)
EXPIRY = datetime.fromisoformat("2026-11-28T06:00:00+08:00")
SECRET = "https://hooks.slack.com/services/EXAMPLE/EXAMPLE/EXAMPLE"
REAL_POST = watchdog.post_slack


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    registry = SimpleNamespace(HKEY_CURRENT_USER=object(), KEY_READ=1, REG_SZ=1, REG_EXPAND_SZ=2,
                               OpenKey=MagicMock(), QueryValueEx=Mock(side_effect=FileNotFoundError(SECRET)))
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(watchdog, "post_slack", Mock(side_effect=AssertionError("unexpected delivery")))
    monkeypatch.setattr(watchdog.urllib.request.OpenerDirector, "open",
                        Mock(side_effect=AssertionError("network forbidden")))
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://example.invalid/process-only")
    monkeypatch.setenv("FTSD_VALIDATION", "../invalid-namespace\n")
    monkeypatch.setenv("FTSD_SESSION_DATE", "2000-01-03")
    return registry


@pytest.fixture
def settings():
    return watchdog.load_settings()


@pytest.fixture
def sandbox(tmp_path, monkeypatch, settings):
    monkeypatch.setattr(watchdog, "load_settings", lambda root: settings)
    return tmp_path


def identity(run="us_open", day=DAY, mode="dry"):
    return {"run": run, "session_date": day.isoformat(), "mode": mode}


def relative(run="us_open", day=DAY, mode="dry"):
    return Path(day.isoformat()) / run / mode


def record(root, document, run="us_open", day=DAY, mode="dry"):
    path = root / "state" / "run_records" / relative(run, day, mode) / "result.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def check(root, post, run="us_open", day=DAY, mode="dry"):
    return watchdog.check_result(run, day, mode, records_root=root / "state" / "run_records",
                                 log_root=root / "logs" / "watchdog", post=post)


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_done_needs_only_matching_identity_done_and_exact_integer_zero(tmp_path):
    record(tmp_path, {**identity(), "status": "done", "exit_code": 0, "error": SECRET})
    before = snapshot(tmp_path)
    post = Mock()
    assert check(tmp_path, post) == {**identity(), "status": "done", "posted": False}
    post.assert_not_called()
    assert snapshot(tmp_path) == before
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize("document", [
    None, [], "not an object", {},
    {**identity(), "status": "done"},
    *[{**identity(), "status": "done", "exit_code": code} for code in (False, True, 0.0, "0", None, 1, -1)],
    *[{**identity(), "status": status, "exit_code": 0} for status in (None, "dry_run", "failed", "closed")],
    *[{**identity(), key: value, "status": "done", "exit_code": 0} for key, value in (
        ("run", "us_mid"), ("mode", "live"), ("session_date", "2026-11-18"))],
])
def test_invalid_result_has_one_fixed_safe_message(tmp_path, document):
    record(tmp_path, document)
    post = Mock(return_value=True)
    outcome = check(tmp_path, post)
    assert outcome["status"] == "missing" and outcome["posted"] is True
    post.assert_called_once_with("US Trend Desk WATCHDOG run=us_open key=2026-11-19:us_open:dry "
                                 "missing: matching successful result.json")
    assert len(post.call_args.args[0].splitlines()) == 1
    assert check(tmp_path, post)["alert"] == "already_claimed"
    assert post.call_count == 1


@pytest.mark.parametrize("raw, error", [(None, "FileNotFoundError"), (b"{broken", "JSONDecodeError"),
                                         (b"\xff", "UnicodeDecodeError")])
def test_missing_and_unreadable_json(tmp_path, raw, error):
    if raw is not None:
        path = record(tmp_path, {})
        path.write_bytes(raw)
    post = Mock(return_value=True)
    outcome = check(tmp_path, post)
    assert outcome["record_error"] == error
    assert outcome["reason"] == watchdog.MISSING_REASON
    post.assert_called_once()


def test_result_text_is_never_reflected(tmp_path, capsys):
    record(tmp_path, {**identity(), "status": SECRET + "\n<!channel>", "exit_code": SECRET, "error": SECRET})
    post = Mock(side_effect=TimeoutError(SECRET + "\n@everyone"))
    outcome = check(tmp_path, post)
    emitted = json.dumps(outcome) + str(post.call_args) + str(snapshot(tmp_path / "logs"))
    assert SECRET not in emitted and "<!channel>" not in emitted and "@everyone" not in emitted
    assert outcome["error"] == "TimeoutError"
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("failure", [False, None, {"posted": True, "error": SECRET}, TimeoutError(SECRET)])
def test_check_result_does_not_retry_a_failed_delivery_by_itself(tmp_path, failure):
    # Retrying is the tick-level sweep's job; a repeated check stays a silent no-op.
    post = Mock(side_effect=failure) if isinstance(failure, Exception) else Mock(return_value=failure)
    assert check(tmp_path, post)["posted"] is False
    next_post = Mock(return_value=True)
    assert check(tmp_path, next_post)["alert"] == "already_claimed"
    next_post.assert_not_called()
    post.assert_called_once()
    assert SECRET not in str(snapshot(tmp_path))


def test_exclusive_flushed_fsynced_claim_precedes_post(tmp_path, monkeypatch):
    events = []
    real_open, real_fsync = Path.open, watchdog.os.fsync

    def opened(path, mode="r", *args, **kwargs):
        if path.name == "claim.json":
            events.append(("open", mode))
        return real_open(path, mode, *args, **kwargs)

    def synced(fd):
        real_fsync(fd)
        events.append(("fsync", fd))

    def post(text):
        assert events[0] == ("open", "x")
        assert any(event[0] == "fsync" for event in events)
        claim = tmp_path / "logs" / "watchdog" / relative() / "claim.json"
        assert json.loads(claim.read_text())["run"] == "us_open"
        events.append(("post", None))
        return True

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(watchdog.os, "fsync", synced)
    assert check(tmp_path, post)["posted"] is True
    assert any(event[0] == "post" for event in events)


@pytest.mark.parametrize("success", [True, False])
def test_concurrent_claim_is_at_most_once(tmp_path, success):
    barrier = Barrier(12)
    post = Mock(return_value=success)

    def worker(_):
        barrier.wait(timeout=10)
        return check(tmp_path, post)

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(worker, range(12)))
    post.assert_called_once()
    assert sum(row["alert"] == "attempted" for row in results) == 1
    assert sum(row["alert"] == "already_claimed" for row in results) == 11


def test_partial_claim_is_retained_and_blocks_delivery(tmp_path):
    claim = tmp_path / "logs" / "watchdog" / relative() / "claim.json"
    claim.parent.mkdir(parents=True)
    claim.write_bytes(b"")
    post = Mock()
    assert check(tmp_path, post)["alert"] == "already_claimed"
    assert claim.read_bytes() == b""
    post.assert_not_called()


def test_failed_fsync_never_posts_and_never_removes_claim(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog.os, "fsync", Mock(side_effect=OSError(SECRET)))
    post = Mock()
    assert check(tmp_path, post)["alert"] == "claim_failed"
    assert check(tmp_path, post)["alert"] == "already_claimed"
    post.assert_not_called()
    assert SECRET not in str(snapshot(tmp_path))


def test_delivery_log_failure_does_not_release_claim(tmp_path, monkeypatch):
    write = watchdog._write_json

    def fail_delivery(path, *args, **kwargs):
        if path.name == "delivery.json":
            raise PermissionError(SECRET)
        return write(path, *args, **kwargs)

    monkeypatch.setattr(watchdog, "_write_json", fail_delivery)
    post = Mock(return_value=True)
    assert check(tmp_path, post)["log_error"] == "PermissionError"
    assert check(tmp_path, post)["alert"] == "already_claimed"
    post.assert_called_once()


def test_no_writes_outside_watchdog_directory(tmp_path, monkeypatch):
    record(tmp_path, {**identity(), "status": "started"})
    before = snapshot(tmp_path)
    own = tmp_path / "logs" / "watchdog"
    real_open = Path.open

    def guarded(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in ("w", "a", "x", "+")):
            assert path.is_relative_to(own)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    check(tmp_path, Mock(return_value=True))
    after = snapshot(tmp_path)
    assert all(after[path] == content for path, content in before.items())
    assert all(path.is_relative_to(Path("logs/watchdog")) for path in after.keys() - before.keys())


@pytest.mark.parametrize("run, mode", [("../escape", "dry"), ("us_open\n", "dry"), ("us_open", "../../state")])
def test_unsafe_keys_are_rejected_without_writes(tmp_path, run, mode):
    post = Mock()
    with pytest.raises(ValueError):
        check(tmp_path, post, run=run, mode=mode)
    assert snapshot(tmp_path) == {}
    post.assert_not_called()


@pytest.mark.parametrize("run, actual, expected", [
    ("pre_market", "2026-11-19T21:55:00+08:00", "2026-11-19"),
    ("us_open", "2026-11-19T23:15:00+08:00", "2026-11-19"),
    ("us_mid", "2026-11-20T01:55:00+08:00", "2026-11-19"),
    ("us_close", "2026-11-20T04:55:00+08:00", "2026-11-19"),
    ("daily_review", "2026-11-20T09:25:00+08:00", "2026-11-19"),
    ("us_mid", "2026-11-19T17:55:00+00:00", "2026-11-19"),
    ("daily_review", "2026-11-20T01:25:00+00:00", "2026-11-19"),
    ("us_close", "2026-11-21T04:55:00+08:00", "2026-11-20"),
    ("pre_market", "2026-11-27T21:55:00+08:00", "2026-11-27"),
    ("us_mid", "2026-11-28T01:55:00+08:00", "2026-11-27"),
    ("us_close", "2026-11-28T04:55:00+08:00", "2026-11-27"),
    ("daily_review", "2026-11-28T09:25:00+08:00", None),
    ("pre_market", "2026-11-26T21:55:00+08:00", None),
    ("us_mid", "2026-11-27T01:55:00+08:00", None),
    ("pre_market", "2026-11-21T21:55:00+08:00", None),
    ("us_mid", "2026-11-23T01:55:00+08:00", None),
    ("pre_market", "2026-11-16T21:55:00+08:00", None),
    ("us_open", "2026-11-19T22:49:59+08:00", None),
    ("us_open", "2026-11-19T22:50:00+08:00", "2026-11-19"),
    ("us_mid", "2026-11-29T01:55:00+08:00", None),
    ("pre_market", "2026-11-30T21:55:00+08:00", None),
])
def test_scheduled_occurrence_offsets_calendar_and_expiry(settings, run, actual, expected):
    schedule, strategy = settings
    day = watchdog.scheduled_session(run, datetime.fromisoformat(actual), schedule, strategy,
                                      until=watchdog.LAST_SGT_DAY, primary_expires=EXPIRY)
    assert (day.isoformat() if day else None) == expected


def test_inclusive_occurrence_bound_and_exclusive_primary_bound(settings):
    schedule, strategy = settings
    assert watchdog.eligible_session("us_open", DAY, schedule, strategy, until=DAY)
    assert not watchdog.eligible_session("us_mid", DAY, schedule, strategy, until=DAY)
    assert watchdog.eligible_session("us_mid", DAY, schedule, strategy, until=DAY + timedelta(days=1))
    occurrence = watchdog.expected_occurrence("us_open", DAY, schedule)
    assert not watchdog.eligible_session("us_open", DAY, schedule, strategy, primary_expires=occurrence)
    assert watchdog.eligible_session("us_open", DAY, schedule, strategy,
                                      primary_expires=occurrence + timedelta(seconds=1))
    with pytest.raises(ValueError):
        watchdog.eligible_session("us_open", DAY, schedule, strategy, until=date(2026, 11, 30))


@pytest.mark.parametrize("now, expires", [(datetime(2026, 11, 19), EXPIRY),
                                          (EXPIRY, datetime(2026, 11, 28))])
def test_naive_clocks_are_refused(settings, now, expires):
    with pytest.raises(ValueError):
        watchdog.scheduled_session("us_open", now, *settings, until=watchdog.LAST_SGT_DAY,
                                    primary_expires=expires)


def test_modes_and_offsets_are_read_from_schedule(settings):
    schedule, strategy = copy.deepcopy(settings)
    schedule["runs"]["us_open"]["session_offset"] = 1
    schedule["runs"]["us_open"]["time"] = "01:00"
    assert watchdog.scheduled_session("us_open", datetime.fromisoformat("2026-11-20T01:55:00+08:00"),
                                      schedule, strategy, until=watchdog.LAST_SGT_DAY,
                                      primary_expires=EXPIRY) == DAY


@pytest.mark.parametrize("change", [
    {"mode": "../state"}, {"session_offset": True}, {"session_offset": 2}, {"time": "25:00"}, {"time": "21:30\n"},
])
def test_invalid_schedule_is_refused(monkeypatch, settings, change):
    schedule, _ = copy.deepcopy(settings)
    schedule["runs"]["us_open"].update(change)
    monkeypatch.setattr(watchdog.yaml, "safe_load", lambda _: schedule)
    with pytest.raises(ValueError):
        watchdog.load_settings()


def test_import_and_main_ignore_ftsd_environment(sandbox, monkeypatch, settings, capsys):
    imported = builtins.__import__

    def guarded(name, *args, **kwargs):
        assert name not in {"desk_common", "local_ops", "automation_run", "run_lifecycle"}
        return imported(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded)
    spec = importlib.util.spec_from_file_location("isolated_watchdog", watchdog.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "load_settings", lambda root: settings)
    mode = settings[0]["runs"]["us_mid"]["mode"]
    record(sandbox, {**identity("us_mid", mode=mode), "status": "done", "exit_code": 0},
           run="us_mid", mode=mode)
    post = Mock()
    assert module.main(["--run", "us_mid", "--primary-expires-sgt", EXPIRY.isoformat()], root=sandbox,
                       now=datetime.fromisoformat("2026-11-20T01:55:00+08:00"), post=post) == 0
    assert json.loads(capsys.readouterr().out)["session_date"] == DAY.isoformat()
    post.assert_not_called()
    assert not (sandbox / "data").exists()


def test_explicit_session_uses_configured_mode(sandbox, capsys):
    record(sandbox, {**identity("pre_market", mode="live"), "status": "done", "exit_code": 0},
           run="pre_market", mode="live")
    post = Mock()
    assert watchdog.main(["--run", "pre_market", "--session-date", DAY.isoformat()], root=sandbox,
                          now=datetime.fromisoformat("2026-12-01T00:00:00+00:00"), post=post) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "live"
    post.assert_not_called()


@pytest.mark.parametrize("arguments", [
    ["--run", "us_open"], ["--self-test", "--run", "us_open"], [],
])
def test_cli_requires_scheduled_expiry_and_separates_self_test(sandbox, arguments):
    with pytest.raises(SystemExit) as exc:
        watchdog.main(arguments, root=sandbox, post=Mock())
    assert exc.value.code == 2
    assert snapshot(sandbox) == {}


def test_expired_review_skips_without_io(sandbox, capsys):
    post = Mock()
    assert watchdog.main(["--run", "daily_review", "--primary-expires-sgt", EXPIRY.isoformat()],
                          root=sandbox, now=datetime.fromisoformat("2026-11-28T09:25:00+08:00"), post=post) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "skipped"
    assert snapshot(sandbox) == {}
    post.assert_not_called()


def test_configuration_error_prints_class_only(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(watchdog, "load_settings", Mock(side_effect=ValueError(SECRET)))
    assert watchdog.main(["--run", "us_open", "--session-date", DAY.isoformat()], root=sandbox) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "missing", "error": "ValueError"}
    assert snapshot(sandbox) == {}


def test_registry_only_and_missing_registry_never_falls_back(tmp_path, offline):
    assert check(tmp_path, REAL_POST)["error"] == "FileNotFoundError"
    offline.OpenKey.assert_called_once_with(offline.HKEY_CURRENT_USER, "Environment", 0, offline.KEY_READ)
    offline.QueryValueEx.assert_called_once_with(offline.OpenKey.return_value.__enter__.return_value,
                                                "SLACK_WEBHOOK_URL")
    assert "process-only" not in str(snapshot(tmp_path)) and SECRET not in str(snapshot(tmp_path))


def test_mocked_registry_post_does_not_use_proxy_or_redirect(monkeypatch, offline):
    offline.QueryValueEx.side_effect = None
    offline.QueryValueEx.return_value = (SECRET, offline.REG_SZ)
    opener = MagicMock()
    response = opener.open.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b"ok"
    build = Mock(return_value=opener)
    monkeypatch.setattr(watchdog.urllib.request, "build_opener", build)
    assert REAL_POST("labelled fixture") is True
    request = opener.open.call_args.args[0]
    assert request.full_url == SECRET
    assert json.loads(request.data) == {"text": "labelled fixture"}
    assert request.method == "POST"
    proxy, redirect = build.call_args.args
    assert proxy.proxies == {}
    assert redirect.redirect_request(None, None, 302, None, None, SECRET) is None


@pytest.mark.parametrize("value, kind", [
    ("", 1), (123, 1), (SECRET, 3), ("%SLACK_WEBHOOK_URL%", 2),
    ("http://hooks.slack.com/services/EXAMPLE", 1), ("https://example.invalid/services/TEST", 1),
    (SECRET + "\n", 1), (SECRET + "?secret=TEST", 1),
])
def test_registry_values_fail_closed(tmp_path, offline, value, kind):
    offline.QueryValueEx.side_effect = None
    offline.QueryValueEx.return_value = (value, kind)
    assert check(tmp_path, REAL_POST)["error"] == "ValueError"


def test_network_exception_and_response_are_not_logged(tmp_path, monkeypatch, offline):
    offline.QueryValueEx.side_effect = None
    offline.QueryValueEx.return_value = (SECRET, offline.REG_SZ)
    opener = MagicMock()
    opener.open.side_effect = OSError(SECRET)
    monkeypatch.setattr(watchdog.urllib.request, "build_opener", Mock(return_value=opener))
    assert check(tmp_path, REAL_POST)["error"] == "OSError"
    assert check(tmp_path, REAL_POST)["alert"] == "already_claimed"
    opener.open.assert_called_once()
    assert SECRET not in str(snapshot(tmp_path))


@pytest.mark.parametrize("status, body", [(500, SECRET.encode()), (200, SECRET.encode())])
def test_unacknowledged_http_response_is_not_retried_by_the_same_check(tmp_path, monkeypatch, offline, status, body):
    offline.QueryValueEx.side_effect = None
    offline.QueryValueEx.return_value = (SECRET, offline.REG_SZ)
    opener = MagicMock()
    response = opener.open.return_value.__enter__.return_value
    response.status, response.read.return_value = status, body
    monkeypatch.setattr(watchdog.urllib.request, "build_opener", Mock(return_value=opener))
    assert check(tmp_path, REAL_POST)["error"] == "DeliveryError"
    assert check(tmp_path, REAL_POST)["alert"] == "already_claimed"
    opener.open.assert_called_once()
    assert SECRET not in str(snapshot(tmp_path))


def test_self_test_missing_repeat_done_are_isolated_and_persistent(tmp_path):
    record(tmp_path, {"production": "must not change"})
    before = snapshot(tmp_path)
    post = Mock(return_value=True)
    first = watchdog.self_test(tmp_path, post=post)
    second = watchdog.self_test(tmp_path, post=post)
    post.assert_called_once()
    assert "WATCHDOG SELF-TEST run=us_open key=2000-01-03:us_open:dry missing:" in post.call_args.args[0]
    assert first["missing"]["posted"] is True
    assert first["repeat"]["alert"] == second["missing"]["alert"] == "already_claimed"
    assert first["done"]["status"] == second["done"]["status"] == "done"
    after = snapshot(tmp_path)
    assert all(after[path] == content for path, content in before.items())
    assert all(path.is_relative_to(Path("logs/watchdog/self-test")) for path in after.keys() - before.keys())
    assert not (tmp_path / "logs" / "watchdog" / "self-test" / "alerts" / "done").exists()


def test_self_test_failure_is_not_retried_within_the_self_test(tmp_path):
    post = Mock(side_effect=TimeoutError(SECRET))
    first = watchdog.self_test(tmp_path, post=post)
    claim = next((tmp_path / "logs" / "watchdog" / "self-test").rglob("claim.json"))
    before = claim.read_bytes()
    second = watchdog.self_test(tmp_path, post=post)
    assert first["missing"]["error"] == "TimeoutError"
    assert second["missing"]["alert"] == "already_claimed"
    assert claim.read_bytes() == before
    post.assert_called_once()
    assert SECRET not in str(snapshot(tmp_path))


def test_modified_self_test_fixture_is_not_repaired(tmp_path):
    post = Mock(return_value=True)
    watchdog.self_test(tmp_path, post=post)
    path = next((tmp_path / "logs" / "watchdog" / "self-test" / "fixtures").rglob("result.json"))
    path.write_text("{}")
    with pytest.raises(ValueError):
        watchdog.self_test(tmp_path, post=post)
    assert path.read_text() == "{}"
    post.assert_called_once()


@pytest.mark.parametrize("delivered", [True, False])
def test_self_test_cli_reports_delivery_evidence_not_just_claim(tmp_path, capsys, delivered):
    post = Mock(return_value=delivered)
    expected = 0 if delivered else 1
    assert watchdog.main(["--self-test"], root=tmp_path, post=post) == expected
    first = json.loads(capsys.readouterr().out)
    assert first["delivery_confirmed"] is delivered
    assert watchdog.main(["--self-test"], root=tmp_path, post=post) == expected
    second = json.loads(capsys.readouterr().out)
    assert second["delivery_confirmed"] is delivered
    post.assert_called_once()


def test_boolean_self_test_fixture_is_refused_without_extra_delivery(tmp_path):
    post = Mock(return_value=True)
    watchdog.self_test(tmp_path, post=post)
    fixture = next((tmp_path / "logs" / "watchdog" / "self-test" / "fixtures").rglob("result.json"))
    document = json.loads(fixture.read_text())
    document["exit_code"] = False
    fixture.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        watchdog.self_test(tmp_path, post=post)
    post.assert_called_once()


def test_completed_result_and_existing_claim_never_access_registry(tmp_path, offline):
    check(tmp_path, Mock(return_value=True))
    assert check(tmp_path, REAL_POST)["alert"] == "already_claimed"
    record(tmp_path, {**identity(), "status": "done", "exit_code": 0})
    before = snapshot(tmp_path)
    assert check(tmp_path, REAL_POST)["status"] == "done"
    assert snapshot(tmp_path) == before
    offline.OpenKey.assert_not_called()


def test_dedupe_keys_are_independent(tmp_path):
    post = Mock(return_value=True)
    for run, day, mode in (("us_open", DAY, "dry"), ("us_mid", DAY, "dry"),
                           ("us_open", DAY, "live"), ("us_open", DAY + timedelta(days=1), "dry")):
        assert check(tmp_path, post, run, day, mode)["posted"] is True
        assert check(tmp_path, post, run, day, mode)["alert"] == "already_claimed"
    assert post.call_count == 4


def queued_delivery(root, run="us_open", day=DAY, mode="live"):
    path = root / "logs" / "watchdog" / relative(run, day, mode) / "delivery.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_failed_delivery_is_retried_on_later_ticks_until_it_posts(sandbox, capsys):
    record(sandbox, {**identity(mode="live"), "status": "started"}, mode="live")
    arguments = ["--run", "us_open", "--session-date", DAY.isoformat()]
    failing = Mock(side_effect=TimeoutError("offline"))
    assert watchdog.main(arguments, root=sandbox, post=failing) == 1
    failing.assert_called_once()
    assert queued_delivery(sandbox)["posted"] is False
    assert queued_delivery(sandbox)["attempts"] == 1
    capsys.readouterr()

    posted = Mock(return_value=True)
    assert watchdog.main(arguments, root=sandbox, post=posted) == 1
    posted.assert_called_once_with("US Trend Desk WATCHDOG run=us_open key=2026-11-19:us_open:live "
                                   "missing: matching successful result.json")
    assert json.loads(capsys.readouterr().out)["retries"][0]["posted"] is True
    assert queued_delivery(sandbox)["posted"] is True
    assert queued_delivery(sandbox)["attempts"] == 2

    third = Mock(return_value=True)
    assert watchdog.main(arguments, root=sandbox, post=third) == 1
    third.assert_not_called()


def test_retry_skips_a_run_that_completed_after_the_failed_alert(sandbox):
    record(sandbox, {**identity(mode="live"), "status": "started"}, mode="live")
    arguments = ["--run", "us_open", "--session-date", DAY.isoformat()]
    assert watchdog.main(arguments, root=sandbox,
                         post=Mock(side_effect=TimeoutError("offline"))) == 1
    record(sandbox, {**identity(mode="live"), "status": "done", "exit_code": 0}, mode="live")
    posted = Mock(return_value=True)
    assert watchdog.main(arguments, root=sandbox, post=posted) == 0
    posted.assert_not_called()


def test_retry_skips_acknowledged_keys(sandbox):
    record(sandbox, {**identity(mode="live"), "status": "started"}, mode="live")
    arguments = ["--run", "us_open", "--session-date", DAY.isoformat()]
    assert watchdog.main(arguments, root=sandbox,
                         post=Mock(side_effect=TimeoutError("offline"))) == 1
    acknowledged = sandbox / "state" / "run_records" / "acknowledged.json"
    acknowledged.write_text(json.dumps({"entries": [identity(mode="live")]}), encoding="utf-8")
    posted = Mock(return_value=True)
    assert watchdog.main(arguments, root=sandbox, post=posted) == 1
    posted.assert_not_called()


def test_retry_ignores_unreadable_claims_and_self_test_claims(sandbox):
    empty = sandbox / "logs" / "watchdog" / relative() / "claim.json"
    empty.parent.mkdir(parents=True)
    empty.write_bytes(b"")
    synthetic = sandbox / "logs" / "watchdog" / "2000-01-03" / "us_open" / "dry" / "claim.json"
    synthetic.parent.mkdir(parents=True)
    synthetic.write_text(json.dumps({**identity(day=date(2000, 1, 3)), "reason": "x",
                                     "self_test": True}), encoding="utf-8")
    posted = Mock(return_value=True)
    assert watchdog.retry_pending(sandbox / "state" / "run_records", sandbox / "logs" / "watchdog",
                                  post=posted) == []
    posted.assert_not_called()
    assert empty.read_bytes() == b""
    assert json.loads(synthetic.read_text())["self_test"] is True


def test_unreadable_delivery_is_retried_and_replaced(sandbox):
    record(sandbox, {**identity(mode="live"), "status": "started"}, mode="live")
    arguments = ["--run", "us_open", "--session-date", DAY.isoformat()]
    assert watchdog.main(arguments, root=sandbox,
                         post=Mock(side_effect=TimeoutError("offline"))) == 1
    delivery = sandbox / "logs" / "watchdog" / relative(mode="live") / "delivery.json"
    delivery.write_text("{broken", encoding="utf-8")
    posted = Mock(return_value=True)
    assert watchdog.main(arguments, root=sandbox, post=posted) == 1
    posted.assert_called_once()
    assert queued_delivery(sandbox)["posted"] is True


def test_calendar_window_end_is_enforced(settings):
    schedule, strategy = copy.deepcopy(settings)
    strategy["calendar"]["window"]["end"] = DAY - timedelta(days=1)
    assert not watchdog.eligible_session("us_open", DAY, schedule, strategy)


def test_record_permission_error_is_safe(tmp_path, monkeypatch):
    real_read = Path.read_text

    def guarded(path, *args, **kwargs):
        if path.name == "result.json":
            raise PermissionError(SECRET)
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    outcome = check(tmp_path, Mock(return_value=True))
    assert outcome["record_error"] == "PermissionError"
    assert SECRET not in str(snapshot(tmp_path))


def test_claim_creation_failure_never_reads_registry(tmp_path, monkeypatch, offline):
    monkeypatch.setattr(watchdog, "_write_json", Mock(side_effect=PermissionError(SECRET)))
    outcome = check(tmp_path, REAL_POST)
    assert outcome["alert"] == "claim_failed" and outcome["error"] == "PermissionError"
    assert snapshot(tmp_path) == {}
    offline.OpenKey.assert_not_called()


def test_installer_contract_and_time_bounds(settings):
    script = (watchdog.ROOT / "scripts" / "register_watchdog.ps1").read_text(encoding="utf-8")
    jobs = dict(re.findall(r"Run = '([^']+)'; Time = '([^']+)'", script))
    assert jobs == {"pre_market": "21:55", "us_open": "23:15", "us_mid": "01:55",
                    "us_close": "04:55", "daily_review": "09:25"}
    for run, clock in jobs.items():
        expected = watchdog.expected_occurrence(run, DAY, settings[0])
        assert (expected + timedelta(minutes=25)).strftime("%H:%M") == clock
    assert "-LogonType Interactive -RunLevel Limited" in script
    assert "WindowsIdentity]::GetCurrent().User.Value" in script
    assert "(Get-TimeZone).Id -ne 'Singapore Standard Time'" in script
    assert "-StartWhenAvailable:$false -WakeToRun:$false" in script
    assert "-WorkingDirectory $Root" in script and "'.venv\\Scripts\\python.exe'" in script
    assert "'-B \"' + $Watchdog" in script and "--primary-expires-sgt" in script and "--until" in script
    assert "$PrimaryExpires = '2026-11-28T06:00:00+08:00'" in script
    assert "$Until = '2026-11-29'" in script
    end = datetime.fromisoformat(re.search(r"\$EndBoundary = '([^']+)'", script).group(1))
    assert end.date() == watchdog.LAST_SGT_DAY + timedelta(days=1)
    assert end.time().isoformat() == "00:00:00"
    assert script.index("task already exists") < script.index("    Register-ScheduledTask")
    active = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"-Force\b|-RunLevel Highest|Start-ScheduledTask|Set-TimeZone|RunAs", active, re.I)
    for value in ("NextRunTime", "UserId", "LogonType", "RunLevel", "Arguments", "WorkingDirectory"):
        assert value + " = " in script
