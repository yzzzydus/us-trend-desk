"""Local Route B helpers: schedule checks, run-start logs, Slack and state/log commits.

Run times live in config/schedule.yaml; the competition calendar stays in config/strategy.yaml.
This module never places orders and never prints or stores secrets: Slack is posted to the URL
read from SLACK_WEBHOOK_URL at call time only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from desk_common import LOGS_DIR, ROOT, STATE_DIR, is_trading_day, session_date, utc_now
from load_config import load_config

SCHEDULE_PATH = ROOT / "config" / "schedule.yaml"
STARTS_DIR = LOGS_DIR / "run_starts"
RUNS_DIR = LOGS_DIR / "runs"
RUN_ORDER = ("pre_market", "us_open", "us_mid", "us_close", "daily_review")
ORDER_RUNS = ("us_open", "us_mid", "us_close")
SGT = ZoneInfo("Asia/Singapore")


def load_schedule() -> dict:
    doc = yaml.safe_load(SCHEDULE_PATH.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("runs"), dict):
        raise ValueError("config/schedule.yaml: missing runs")
    for run in RUN_ORDER:
        spec = doc["runs"].get(run)
        if not isinstance(spec, dict) or "time" not in spec:
            raise ValueError(f"config/schedule.yaml: missing runs.{run}.time")
        hh, mm = str(spec["time"]).split(":")
        int(hh), int(mm)
        int(spec.get("session_offset", 0))
    overrides = doc.get("date_overrides") or {}
    if not isinstance(overrides, dict):
        raise ValueError("config/schedule.yaml: date_overrides must be a map")
    for day, runs in overrides.items():
        date.fromisoformat(str(day))
        if not isinstance(runs, dict) or not runs:
            raise ValueError(f"config/schedule.yaml: date_overrides.{day} must name runs")
        for run, mode in runs.items():
            if run not in doc["runs"]:
                raise ValueError(f"config/schedule.yaml: date_overrides.{day}.{run} is not a run")
            if mode not in ("dry", "live"):
                raise ValueError(f"config/schedule.yaml: date_overrides.{day}.{run} must be dry or live")
    flat = (doc.get("retries") or {}).get("flatten")
    if not isinstance(flat, dict):
        raise ValueError("config/schedule.yaml: missing retries.flatten")
    if flat.get("run") not in ORDER_RUNS:
        raise ValueError("config/schedule.yaml: retries.flatten.run must be an order run")
    for key in ("check_after_seconds", "max_attempts"):
        if type(flat.get(key)) is not int or flat[key] <= 0:
            raise ValueError(f"config/schedule.yaml: retries.flatten.{key} must be a positive integer")
    if type(flat.get("market_minutes_before_close")) is not int or flat["market_minutes_before_close"] < 0:
        raise ValueError("config/schedule.yaml: retries.flatten.market_minutes_before_close must be "
                         "a non-negative integer")
    if not isinstance(flat.get("aggress_step_pct"), (int, float)) or flat["aggress_step_pct"] <= 0:
        raise ValueError("config/schedule.yaml: retries.flatten.aggress_step_pct must be positive")
    return doc


def flatten_settings(schedule: dict | None = None) -> dict:
    """The final-flatten retry ladder for the configured run."""
    sched = schedule or load_schedule()
    return dict(sched["retries"]["flatten"])


def mode_for(run: str, session_day, schedule: dict | None = None) -> str:
    """Configured mode for one session date; a date override wins over the run's default."""
    sched = schedule or load_schedule()
    override = (sched.get("date_overrides") or {}).get(session_day.isoformat()) or {}
    if run in override:
        return override[run]
    return sched["runs"][run].get("mode", "dry" if run in ORDER_RUNS else "live")


def session_day_for(run: str, now: datetime, schedule: dict | None = None):
    """The NY session date a run belongs to, based on its SGT clock time."""
    occurrence = os.environ.get("FTSD_SESSION_DATE")
    if occurrence:
        return date.fromisoformat(occurrence)
    sched = schedule or load_schedule()
    offset = int(sched["runs"][run].get("session_offset", 0))
    return now.astimezone(SGT).date() - timedelta(days=offset)


def expected_time(run: str, session_day, schedule: dict | None = None) -> datetime:
    sched = schedule or load_schedule()
    spec = sched["runs"][run]
    offset = int(spec.get("session_offset", 0))
    hh, mm = (int(x) for x in str(spec["time"]).split(":"))
    day = session_day + timedelta(days=offset)
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=SGT)


def retry_schedule(run: str, schedule: dict | None = None) -> dict:
    sched = schedule or load_schedule()
    if not sched["runs"][run].get("retry"):
        raise ValueError(f"no retry configured for {run}")
    at = expected_time(run, date(2000, 1, 3), sched) + timedelta(minutes=sched["retry_delay_min"])
    first = at.isoweekday()
    return {"kind": "cron", "expression": f"{at.minute} {at.hour} * * {first}-{first + 4}",
            "timeZone": sched["timezone"]}


def check_start(run: str, now: datetime | None = None, config=None, schedule: dict | None = None) -> dict:
    """Actual start time vs the scheduled one, plus the trading-day flag. Never raises on lateness."""
    config = config or load_config()
    sched = schedule or load_schedule()
    now = now or utc_now()
    day = session_day_for(run, now, sched)
    expected = expected_time(run, day, sched)
    late_min = round((now - expected).total_seconds() / 60.0, 1)
    grace = float(sched.get("late_grace_min", 15))
    return {
        "run": run,
        "session_date": day.isoformat(),
        "trading_day": is_trading_day(day, config.strategy),
        "expected_sgt": expected.isoformat(timespec="seconds"),
        "actual_sgt": now.astimezone(SGT).isoformat(timespec="seconds"),
        "late_min": late_min,
        "late": late_min > grace,
        "early": late_min < -grace,
        "timezone": sched.get("timezone", "Asia/Singapore"),
    }


def read_starts(since=None) -> list[dict]:
    rows = []
    if not STARTS_DIR.exists():
        return rows
    for path in sorted(STARTS_DIR.glob("*.jsonl")):
        if since is not None and path.stem < since.isoformat():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def record_start(check: dict) -> dict:
    STARTS_DIR.mkdir(parents=True, exist_ok=True)
    path = STARTS_DIR / f"{check['session_date']}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({k: check[k] for k in ("run", "session_date", "expected_sgt", "actual_sgt",
                                                   "late_min", "late", "early", "trading_day")}) + "\n")
    return check


def missing_runs(now: datetime | None = None, config=None, schedule: dict | None = None,
                 lookback_sessions: int | None = None) -> list[dict]:
    from run_lifecycle import missed

    config = config or load_config()
    now = now or utc_now()
    rows = missed(STATE_DIR / "run_records", now, config, schedule or load_schedule())
    if lookback_sessions is not None:
        since = session_date(now, config.strategy) - timedelta(days=lookback_sessions)
        rows = [row for row in rows if date.fromisoformat(row["session_date"]) >= since]
    return rows


def slack(text: str, timeout: float = 10.0) -> dict:
    """Post to the incoming webhook; the URL is read from the environment and never echoed.

    FTSD_SLACK_PREFIX, when set, labels every line (rehearsal runs use "[REHEARSAL] ").
    """
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        return {"posted": False, "error": "missing: SLACK_WEBHOOK_URL"}
    prefix = os.environ.get("FTSD_SLACK_PREFIX", "")
    body = f"{prefix}{text}" if prefix else text
    req = urllib.request.Request(url, data=json.dumps({"text": body}).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"posted": resp.status == 200, "error": None if resp.status == 200 else f"HTTP {resp.status}"}
    except Exception as exc:  # noqa: BLE001 - never include the URL in the report
        return {"posted": False, "error": type(exc).__name__}


def run_cycle(run: str, *, dry_run: bool, now: datetime | None = None,
              session_day: str | None = None) -> tuple[int, str, Path]:
    """Run scripts/run_cycle.py as a child process and keep its output in logs/runs/."""
    cmd = [sys.executable, str(ROOT / "scripts" / "run_cycle.py"), "--run", run]
    if dry_run:
        cmd.append("--dry-run")
    if now is not None:
        cmd += ["--now", now.isoformat()]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    text = (proc.stdout or "") + (proc.stderr or "")
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{session_day or 'today'}-{run}{'-dry' if dry_run else ''}.log"
    path = RUNS_DIR / name
    path.write_text(text, encoding="utf-8")
    return proc.returncode, text, path


def _bad_paths(paths: list[str]) -> list[str]:
    return [p for p in paths if not (p.startswith("state/") or p.startswith("logs/"))]


def commit(message: str) -> dict:
    """Stage and commit state/ and logs/ only; refuse if anything else is staged."""
    staged = subprocess.run(["git", "add", "--", "state", "logs"], cwd=ROOT, capture_output=True, text=True)
    if staged.returncode != 0:
        return {"committed": False, "error": staged.stderr.strip()[:300]}
    names = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=ROOT,
                           capture_output=True, text=True, check=False).stdout.split()
    bad = _bad_paths(names)
    if bad:
        return {"committed": False, "error": "refused: staged paths outside state/ and logs/", "paths": bad}
    if not names:
        return {"committed": False, "reason": "nothing to commit"}
    done = subprocess.run(["git", "commit", "-m", message], cwd=ROOT, capture_output=True, text=True)
    if done.returncode != 0:
        return {"committed": False, "error": (done.stderr or done.stdout).strip()[:300]}
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                         capture_output=True, text=True).stdout.strip()
    return {"committed": True, "sha": sha, "files": len(names)}


def start_report(run: str, now: datetime | None = None, config=None) -> dict:
    """check + record + missing, one dict the run scripts embed in their summaries."""
    config = config or load_config()
    check = record_start(check_start(run, now, config))
    check["missing_runs"] = [row for row in missing_runs(now, config)
                             if (row["run"], row["session_date"]) != (run, check["session_date"])]
    alerts = []
    if check["late"]:
        alerts.append(f"late start: {check['run']} began {check['late_min']:g} min after "
                      f"{check['expected_sgt']}")
    if check["missing_runs"]:
        alerts.append("missing runs: " + ", ".join(f"{m['run']} {m['session_date']}" for m in check["missing_runs"]))
    check["alerts"] = alerts
    if check["trading_day"]:
        write_json_safe(STATE_DIR / "last_start.json", check)
    return check


def write_json_safe(path: Path, doc) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, default=str) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start", help="check and record a run start")
    s.add_argument("--run", required=True, choices=RUN_ORDER)
    s.add_argument("--now", default=None)
    m = sub.add_parser("missing", help="list scheduled runs that never started")
    m.add_argument("--now", default=None)
    c = sub.add_parser("commit", help="commit state/ and logs/ only")
    c.add_argument("--message", required=True)
    k = sub.add_parser("slack", help="post a short message through SLACK_WEBHOOK_URL")
    k.add_argument("--text", required=True)
    a = p.parse_args(argv)
    now = datetime.fromisoformat(a.now) if getattr(a, "now", None) else None
    if now is not None and now.tzinfo is None:
        p.error("--now needs a timezone offset")
    if a.cmd == "start":
        print(json.dumps(start_report(a.run, now), indent=2))
        return 0
    if a.cmd == "missing":
        print(json.dumps(missing_runs(now), indent=2))
        return 0
    if a.cmd == "commit":
        print(json.dumps(commit(a.message), indent=2))
        return 0
    if a.cmd == "slack":
        print(json.dumps(slack(a.text), indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
