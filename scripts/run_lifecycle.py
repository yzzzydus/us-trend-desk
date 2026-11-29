"""Persistent admission and completion records for caller-validated run keys.

The caller supplies an isolated root (normally STATE_DIR / 'run_records'), an
explicit NY session date, a dry/live mode and timezone-aware actual timestamps.
Only begin's 'admitted' result permits work; 'started' is alert-only, even when
its marker is unreadable. Retry is recorded, never permission to take over.
The admitted caller alone completes its run. There are no locks or takeovers,
and no marker is ever deleted. Validation/test runs must use a separate root.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path


_ORDER_RUNS = frozenset({"us_open", "us_mid", "us_close"})


def _key(run: str, session_day: date, mode: str) -> dict:
    return {"run": run, "session_date": session_day.isoformat(), "mode": mode}


def _directory(root: Path, run: str, session_day: date, mode: str) -> Path:
    return root / session_day.isoformat() / run / mode


def _timestamp(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def _read_record(path: Path, key: dict, status: str) -> dict | None:
    """Absent is None; unreadable, corrupt or mismatched records fail closed."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"missing: readable {status} record at {path}") from exc
    valid = (
        isinstance(record, dict)
        and all(record.get(field) == value for field, value in key.items())
        and record.get("status") == status
        and _timestamp(record.get("started_at"))
        and isinstance(record.get("retry"), bool)
    )
    if valid and status == "completed":
        valid = _timestamp(record.get("completed_at")) and isinstance(record.get("evidence"), dict)
    if not valid:
        raise ValueError(f"missing: valid matching {status} record at {path}")
    return record


def begin(root: Path, run: str, session_day: date, mode: str, now: datetime,
          retry: bool = False) -> dict:
    """Atomically admit an absent key; return existing completion or blocked start.

    Existing valid records retain their original retry flag and timestamps.
    An unreadable start still blocks and reports started_at='missing', with
    the current request's retry flag. No records are repaired or overwritten.
    """
    key = _key(run, session_day, mode)
    directory = _directory(root, run, session_day, mode)
    completed = _read_record(directory / "completed.json", key, "completed")
    if completed is not None:
        return completed

    record = {**key, "status": "started", "started_at": now.isoformat(), "retry": retry}
    directory.mkdir(parents=True, exist_ok=True)
    try:
        # The exclusive open itself is the test-and-set, never an exists check.
        handle = (directory / "started.json").open("x", encoding="utf-8")
    except FileExistsError:
        completed = _read_record(directory / "completed.json", key, "completed")
        if completed is not None:
            return completed
        try:
            started = _read_record(directory / "started.json", key, "started")
        except ValueError:
            started = None
        return started if started is not None else {**record, "started_at": "missing"}

    # A failed write deliberately leaves the exclusive marker blocking retries.
    with handle:
        json.dump(record, handle, indent=2, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    return {**record, "status": "admitted"}


def complete(root: Path, run: str, session_day: date, mode: str, now: datetime,
             evidence: dict) -> dict:
    """Complete a readable matching start; repeated completion is a true no-op."""
    key = _key(run, session_day, mode)
    directory = _directory(root, run, session_day, mode)
    started = _read_record(directory / "started.json", key, "started")
    if started is None:
        raise ValueError(f"missing: started record at {directory / 'started.json'}")
    destination = directory / "completed.json"
    completed = _read_record(destination, key, "completed")
    if completed is not None:
        return completed
    if not isinstance(evidence, dict):
        raise ValueError("missing: completion evidence dict")
    record = {**started, "status": "completed", "completed_at": now.isoformat(),
              "evidence": evidence}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                         prefix=".completed-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(record, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return record


def _acknowledged(root: Path) -> set[tuple]:
    """Exact (session_date, run, mode) keys listed in root/acknowledged.json.

    A missing, unreadable or malformed file acknowledges nothing: every miss
    still alerts. Only exact matches are skipped, so a later miss for another
    mode or session is never silenced by an old acknowledgement.
    """
    try:
        doc = json.loads((root / "acknowledged.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return set()
    entries = doc.get("entries") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return set()
    keys = set()
    for entry in entries:
        if isinstance(entry, dict) and all(isinstance(entry.get(f), str) and entry[f]
                                           for f in ("session_date", "run", "mode")):
            keys.add((entry["session_date"], entry["run"], entry["mode"]))
    return keys


def missed(root: Path, now: datetime, config, schedule: dict) -> list[dict]:
    """List due in-window trading sessions lacking a valid mode-specific completion.

    Starts (including partial writes) do not count as completion. Corrupt
    completions are reported as missing, not suppressed. Keys acknowledged in
    root/acknowledged.json are skipped. This helper only reads; the caller owns
    alerting. Equality with the scheduled time counts as due.
    """
    from desk_common import is_trading_day
    from local_ops import expected_time, mode_for

    window = config.strategy["calendar"]["window"]
    acknowledged = _acknowledged(root)
    day = window["start"]
    missing = []
    while day <= window["end"]:
        if is_trading_day(day, config.strategy):
            for run, spec in schedule["runs"].items():
                if run == "test_fire":
                    continue
                expected = expected_time(run, day, schedule)
                if expected > now:
                    continue
                mode = mode_for(run, day, schedule)
                key = _key(run, day, mode)
                if (key["session_date"], run, mode) in acknowledged:
                    continue
                path = _directory(root, run, day, mode) / "completed.json"
                try:
                    completed = _read_record(path, key, "completed")
                except ValueError:
                    completed = None
                if completed is None:
                    missing.append({**key, "expected_sgt": expected.isoformat(timespec="seconds")})
        day += timedelta(days=1)
    return sorted(missing, key=lambda row: row["expected_sgt"])
