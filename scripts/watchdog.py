"""Independent result watchdog; only logs/watchdog is writable.

Scheduled checks require the original primary-task expiry, not just the watchdog
expiry. Explicit session checks are manual. A claimed alert that fails to post stays
queued and every later invocation retries it (any run's tick) until it posts or the
run completes. --self-test sends one labelled alert for a persistent, isolated fixture;
it never clears a delivery claim.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# Also protect direct invocations that omit the installer's -B flag.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

import yaml

from load_config import load_config

ROOT = Path(__file__).resolve().parents[1]
RUNS = ("pre_market", "us_open", "us_mid", "us_close", "daily_review")
SGT = ZoneInfo("Asia/Singapore")
LAST_SGT_DAY = date(2026, 11, 29)
MISSING_REASON = "missing: matching successful result.json"


class DeliveryError(RuntimeError):
    """Delivery failed or was not positively acknowledged; the claim stays queued."""


def exception_class(exc: Exception) -> str:
    name = type(exc).__name__
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name) else "Exception"


def load_settings(root: Path = ROOT) -> tuple[dict, dict]:
    # Do not import local_ops/desk_common: FTSD_VALIDATION and FTSD_SESSION_DATE
    # must neither redirect this watchdog nor cause import-time failures.
    schedule = yaml.safe_load((root / "config" / "schedule.yaml").read_text(encoding="utf-8"))
    if not isinstance(schedule, dict) or schedule.get("timezone") != "Asia/Singapore":
        raise ValueError("missing: Singapore schedule")
    for run in RUNS:
        spec = schedule.get("runs", {}).get(run)
        if (not isinstance(spec, dict) or spec.get("mode") not in ("dry", "live")
                or type(spec.get("session_offset")) is not int or spec["session_offset"] not in (0, 1)
                or not isinstance(spec.get("time"), str)
                or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", spec["time"])):
            raise ValueError("missing: valid run schedule")
    for day, runs in (schedule.get("date_overrides") or {}).items():
        date.fromisoformat(str(day))
        if not isinstance(runs, dict) or not runs:
            raise ValueError("missing: valid date override")
        for run, mode in runs.items():
            if run not in RUNS or mode not in ("dry", "live"):
                raise ValueError("missing: valid date override")
    strategy = load_config(root / "config" / "strategy.yaml", root / "config" / "risk.yaml").strategy
    return schedule, strategy


def expected_occurrence(run: str, day: date, schedule: dict) -> datetime:
    spec = schedule["runs"][run]
    occurrence_day = day + timedelta(days=spec["session_offset"])
    return datetime.combine(occurrence_day, time.fromisoformat(spec["time"]), SGT)


def eligible_session(run: str, day: date, schedule: dict, strategy: dict,
                     until: date = LAST_SGT_DAY, primary_expires: datetime | None = None) -> bool:
    if until > LAST_SGT_DAY:
        raise ValueError("refused: beyond approved watchdog expiry")
    occurrence = expected_occurrence(run, day, schedule)
    offset = schedule["runs"][run]["session_offset"]
    calendar = strategy["calendar"]
    # Primary cron conventions: M-F for offset 0, Tue-Sat for offset 1.
    if not offset <= occurrence.weekday() <= offset + 4:
        return False
    if (day.weekday() >= 5 or day in calendar["us_closed"]
            or not calendar["window"]["start"] <= day <= calendar["window"]["end"]
            or occurrence.date() > until):
        return False
    if primary_expires is not None:
        if primary_expires.utcoffset() is None:
            raise ValueError("missing: primary expiry timezone")
        if occurrence >= primary_expires:
            return False
    return True


def scheduled_session(run: str, now: datetime, schedule: dict, strategy: dict,
                      *, until: date, primary_expires: datetime) -> date | None:
    if now.utcoffset() is None or primary_expires.utcoffset() is None:
        raise ValueError("missing: occurrence timezone")
    actual = now.astimezone(SGT)
    day = actual.date() - timedelta(days=schedule["runs"][run]["session_offset"])
    if not eligible_session(run, day, schedule, strategy, until, primary_expires):
        return None
    if now < expected_occurrence(run, day, schedule):
        return None
    return day


def _webhook_url() -> str:
    import winreg

    # Query the current user's persistent value each time. No os.environ lookup,
    # ExpandEnvironmentStrings, or process-environment fallback is permitted.
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ) as key:
        url, kind = winreg.QueryValueEx(key, "SLACK_WEBHOOK_URL")
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(url, str):
        raise ValueError("missing: user webhook")
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or parts.netloc not in ("hooks.slack.com", "hooks.slack-gov.com")
            or not parts.path.startswith("/services/") or parts.query or parts.fragment
            or any(c.isspace() or ord(c) < 32 for c in url)):
        raise ValueError("missing: valid user webhook")
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post_slack(text: str) -> bool:
    url = _webhook_url()
    request = urllib.request.Request(url, data=json.dumps({"text": text}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    # Do not inherit proxy credentials or follow a redirect with the webhook payload.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=10) as response:
        if response.status != 200 or response.read(16).strip() != b"ok":
            raise DeliveryError()
    return True


def _write_json(path: Path, document: dict, *, exclusive: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x" if exclusive else "w", encoding="utf-8") as stream:
        json.dump(document, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    # POSIX needs a directory sync as well. Windows os.fsync commits the file;
    # directory fsync is not supported there. Never remove a partial claim.
    if os.name != "nt":
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _key(identity: dict) -> str:
    return f"{identity['session_date']}:{identity['run']}:{identity['mode']}"


def _message(identity: dict, self_test: bool = False) -> str:
    label = "US Trend Desk WATCHDOG SELF-TEST" if self_test else "US Trend Desk WATCHDOG"
    return f"{label} run={identity['run']} key={_key(identity)} {MISSING_REASON}"


def _read_result(records_root: Path, identity: dict) -> tuple[object, str | None]:
    path = records_root / identity["session_date"] / identity["run"] / identity["mode"] / "result.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, exception_class(exc)


def _is_done(result, identity: dict) -> bool:
    return (isinstance(result, dict) and all(result.get(k) == v for k, v in identity.items())
            and result.get("status") == "done" and type(result.get("exit_code")) is int
            and result["exit_code"] == 0)


def _acknowledged(records_root: Path) -> set[tuple[str, str, str]]:
    """Exact acknowledged keys only; an unreadable file acknowledges nothing."""
    try:
        doc = json.loads((records_root / "acknowledged.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    entries = doc.get("entries") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return set()
    return {(e["session_date"], e["run"], e["mode"]) for e in entries
            if isinstance(e, dict) and all(isinstance(e.get(f), str) and e[f]
                                           for f in ("session_date", "run", "mode"))}


def _pending_claims(log_root: Path, until: date) -> list[tuple[Path, dict]]:
    """Claimed, production-only keys inside the approved period; unreadable claims stay put."""
    pending = []
    for claim_path in sorted(log_root.glob("*/*/*/claim.json")):
        try:
            claim = json.loads(claim_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(claim, dict) or claim.get("self_test") is not False:
            continue
        identity = {k: claim.get(k) for k in ("run", "session_date", "mode")}
        if identity["run"] not in RUNS or identity["mode"] not in ("dry", "live"):
            continue
        try:
            day = date.fromisoformat(str(identity["session_date"]))
        except ValueError:
            continue
        if day <= until:
            pending.append((claim_path.parent, identity))
    return pending


def _attempts(delivery) -> int:
    value = delivery.get("attempts") if isinstance(delivery, dict) else None
    return value if type(value) is int and value >= 0 else (1 if delivery is not None else 0)


def retry_pending(records_root: Path = ROOT / "state" / "run_records",
                  log_root: Path = ROOT / "logs" / "watchdog", *, until: date = LAST_SGT_DAY,
                  post=None) -> list[dict]:
    """Retry queued alerts that never posted; skip acknowledged, completed or delivered keys.

    Unknown delivery state (missing or unreadable delivery.json) is retried: an alert may
    repeat, but a failure that already happened must not be lost with it.
    """
    acknowledged = _acknowledged(records_root)
    results = []
    for own, identity in _pending_claims(log_root, until):
        if (identity["session_date"], identity["run"], identity["mode"]) in acknowledged:
            continue
        if _is_done(_read_result(records_root, identity)[0], identity):
            continue
        delivery_path = own / "delivery.json"
        try:
            delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            delivery = None
        except (OSError, ValueError):
            delivery = None
        if isinstance(delivery, dict) and delivery.get("posted") is True and all(
                delivery.get(k) == v for k, v in identity.items()):
            continue
        outcome = {**identity, "status": "missing", "reason": MISSING_REASON,
                   "alert": "retried", "attempts": _attempts(delivery) + 1, "posted": False}
        try:
            if (post or post_slack)(_message(identity)) is not True:
                raise DeliveryError()
            outcome["posted"] = True
        except Exception as exc:
            outcome["error"] = exception_class(exc)
        try:
            _write_json(delivery_path, outcome, exclusive=False)
        except Exception as exc:
            outcome["log_error"] = exception_class(exc)
        results.append(outcome)
    return results


def check_result(run: str, day: date, mode: str, *, records_root: Path = ROOT / "state" / "run_records",
                 log_root: Path = ROOT / "logs" / "watchdog", post=None, self_test: bool = False) -> dict:
    if run not in RUNS or mode not in ("dry", "live") or type(day) is not date:
        raise ValueError("missing: valid result identity")
    identity = {"run": run, "session_date": day.isoformat(), "mode": mode}
    relative = Path(day.isoformat()) / run / mode
    result, record_error = _read_result(records_root, identity)
    if _is_done(result, identity):
        return {**identity, "status": "done", "posted": False}

    outcome = {**identity, "status": "missing", "reason": MISSING_REASON, "posted": False}
    if record_error:
        outcome["record_error"] = record_error
    own = log_root / relative
    try:
        _write_json(own / "claim.json", {**identity, "reason": MISSING_REASON, "self_test": self_test})
    except FileExistsError:
        return {**outcome, "alert": "already_claimed"}
    except Exception as exc:
        # A failed flush may have left a claim. Retain it and do NOT post.
        return {**outcome, "alert": "claim_failed", "error": exception_class(exc)}

    outcome["alert"] = "attempted"
    outcome["attempts"] = 1
    try:
        if (post or post_slack)(_message(identity, self_test)) is not True:
            raise DeliveryError()
        outcome["posted"] = True
    except Exception as exc:
        outcome["error"] = exception_class(exc)
    try:
        _write_json(own / "delivery.json", outcome)
    except Exception as exc:
        outcome["log_error"] = exception_class(exc)
    return outcome


def self_test(root: Path = ROOT, *, post=None) -> dict:
    """Persistent synthetic fixture: one missing alert, duplicate silent, done silent."""
    own = root / "logs" / "watchdog" / "self-test"
    run, day, mode = "us_open", date(2000, 1, 3), "dry"
    relative = Path(day.isoformat()) / run / mode / "result.json"
    missing_records = own / "fixtures" / "missing"
    done_records = own / "fixtures" / "done"
    done = {"run": run, "session_date": day.isoformat(), "mode": mode, "status": "done", "exit_code": 0}
    # Never delete or repair evidence to manufacture a passing test.
    if (missing_records / relative).exists():
        raise ValueError("refused: self-test missing fixture exists")
    try:
        _write_json(done_records / relative, done)
    except FileExistsError:
        existing = json.loads((done_records / relative).read_text(encoding="utf-8"))
        if existing != done or type(existing.get("exit_code")) is not int:
            raise ValueError("refused: changed self-test fixture") from None
    arguments = dict(records_root=missing_records, log_root=own / "alerts" / "missing",
                     post=post, self_test=True)
    missing = check_result(run, day, mode, **arguments)
    repeat = check_result(run, day, mode, **arguments)
    # The done fixture must never send Slack, even if changed during the check.
    complete = check_result(run, day, mode, records_root=done_records, log_root=own / "alerts" / "done",
                            post=lambda _: False, self_test=True)
    delivery_path = own / "alerts" / "missing" / relative.parent / "delivery.json"
    try:
        delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        delivery = None
    confirmed = (isinstance(delivery, dict) and delivery.get("posted") is True
                 and all(delivery.get(k) == done[k] for k in ("run", "session_date", "mode")))
    # A self-test is still a watchdog invocation: queued production alerts get their retry
    # here too. The self-test's own claim is excluded by _pending_claims.
    retries = retry_pending(root / "state" / "run_records", root / "logs" / "watchdog",
                            until=LAST_SGT_DAY, post=post)
    evidence = {"status": "self_test", "missing": missing, "repeat": repeat, "done": complete,
                "delivery_confirmed": confirmed, "retries": retries}
    _write_json(own / "evidence.json", evidence, exclusive=False)
    return evidence


def main(argv: list[str] | None = None, *, root: Path = ROOT, now: datetime | None = None, post=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", choices=RUNS)
    parser.add_argument("--session-date", type=date.fromisoformat)
    parser.add_argument("--until", type=date.fromisoformat, default=LAST_SGT_DAY,
                        help="inclusive SGT occurrence date; may not exceed 2026-11-29")
    parser.add_argument("--primary-expires-sgt", type=datetime.fromisoformat,
                        help="exclusive original Qoder expiry with timezone; required for scheduled checks")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test and (args.run or args.session_date or args.primary_expires_sgt):
        parser.error("--self-test cannot be combined with a run or session")
    if not args.self_test and not args.run:
        parser.error("--run is required")
    if not args.self_test and not args.session_date and not args.primary_expires_sgt:
        parser.error("scheduled checks require --primary-expires-sgt")
    try:
        if args.self_test:
            outcome = self_test(root, post=post)
            success = (outcome["delivery_confirmed"] and outcome["repeat"].get("alert") == "already_claimed"
                       and outcome["done"]["status"] == "done")
            code = 0 if success else 1
        else:
            schedule, strategy = load_settings(root)
            # Older ticks may hold alerts that failed to post; this tick retries them first so a
            # fresh failure is not retried in the same tick.
            retries = retry_pending(root / "state" / "run_records", root / "logs" / "watchdog",
                                    until=args.until, post=post)
            if args.session_date:
                day = args.session_date if eligible_session(args.run, args.session_date, schedule, strategy,
                                                            args.until, args.primary_expires_sgt) else None
            else:
                day = scheduled_session(args.run, now or datetime.now(timezone.utc), schedule, strategy,
                                        until=args.until, primary_expires=args.primary_expires_sgt)
            if day is None:
                outcome, code = {"run": args.run, "status": "skipped"}, 0
            else:
                outcome = check_result(args.run, day,
                                       (schedule.get("date_overrides") or {}).get(day.isoformat(), {})
                                       .get(args.run) or schedule["runs"][args.run]["mode"],
                                       records_root=root / "state" / "run_records",
                                       log_root=root / "logs" / "watchdog", post=post)
                code = 0 if outcome["status"] == "done" else 1
            outcome["retries"] = retries
    except Exception as exc:
        outcome, code = {"status": "missing", "error": exception_class(exc)}, 2
    print(json.dumps(outcome, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
