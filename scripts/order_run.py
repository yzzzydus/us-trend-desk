"""us_open / us_mid / us_close: run the cycle, print exactly what the trader must submit.

  .venv/Scripts/python.exe scripts/order_run.py --run us_open            # live tickets
  .venv/Scripts/python.exe scripts/order_run.py --run us_open --dry-run  # preview only

This script never talks to the broker. The local runner submits every cancels[] ticket and
then every tickets[] with status ready exactly as printed, saves the order list output and
calls scripts/order_reports.py before the next run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

from desk_common import STATE_DIR, read_json, session_date, ts_sgt, utc_now
from load_config import load_config
import local_ops


def run_line(run: str, summary: dict, approach: dict, dry_run: bool) -> str:
    counts = summary.get("counts") or {}
    parts = [f"US Trend Desk {run} {summary.get('session_date')} — "
             f"{'DRY' if dry_run else summary.get('status')}"]
    if summary.get("control_state"):
        parts.append(f"control {summary['control_state']}")
    parts.append(f"candidates {counts.get('candidates')}, approved {counts.get('approved')}, "
                 f"tickets ready {counts.get('tickets_ready')}, cancels {len(approach.get('cancels') or [])}")
    for alert in (approach.get("start") or {}).get("alerts") or []:
        parts.append(f"WARN {alert}")
    return "\n".join(parts)


def run_record(key: str) -> dict | None:
    return next((r for r in read_json(STATE_DIR / "runs.json", default=[])
                 if r.get("key") == key), None)


def artifact_revision(name: str) -> tuple | None:
    try:
        stat = (STATE_DIR / name).stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def current_artifact(name: str, before: tuple | None, identity: dict) -> dict:
    """Unchanged or mismatched files are not results of this invocation."""
    if artifact_revision(name) == before:
        return {}
    doc = read_json(STATE_DIR / name, default={})
    if not isinstance(doc, dict) or any(doc.get(k) != v for k, v in identity.items()):
        return {}
    return doc


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run", required=True, choices=("us_open", "us_mid", "us_close"))
    p.add_argument("--now", default=None)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    now = datetime.fromisoformat(a.now) if a.now else utc_now()
    if now.tzinfo is None:
        p.error("--now needs a timezone offset")
    config = load_config()
    if not config.account_confirmed:
        print(json.dumps({"status": "refused", "why": "accounts.competition_account_id is unconfirmed"}))
        return 2
    # Match the cycle's exchange date; even dry duplicates must preserve pending live state.
    day = session_date(now, config.strategy).isoformat()
    key = f"{day}:{a.run}"
    identity = {"session_date": day, "run": a.run, "dry_run": a.dry_run, "ts_sgt": ts_sgt(now)}
    duplicate = run_record(key) is not None
    code, start, log_path = 0, None, None
    summary, approach, cands = {}, {}, {}
    complete = False
    if not duplicate:
        before = {name: artifact_revision(name) for name in
                  ("run_summary.json", "approved_orders.json", "candidates.json")}
        start = local_ops.start_report(a.run, now, config)
        code, log, log_path = local_ops.run_cycle(a.run, dry_run=a.dry_run, now=now, session_day=day)
        record = run_record(key)
        # A child skip vetoes fresh-looking artifacts committed concurrently after our precheck.
        duplicate = (not a.dry_run and record is not None and
                     f"duplicate: {key} already ran; doing nothing" in log.splitlines())
        if not duplicate:
            if not a.dry_run:
                summary = current_artifact("run_summary.json", before["run_summary.json"], identity)
            if code == 0:
                approach = current_artifact("approved_orders.json", before["approved_orders.json"], identity)
                if a.dry_run:
                    cands = current_artifact("candidates.json", before["candidates.json"], identity)
                    complete = bool(cands)
                else:
                    complete = (summary.get("status") == "done" and summary.get("exit_code") == 0
                                and record is not None and all(record.get(k) == identity[k]
                                    for k in ("run", "session_date", "ts_sgt")))
                complete = complete and approach.get("orders_allowed") is True
    if not complete:
        approach, cands = {}, {}
    if a.dry_run:
        rows = cands.get("rows") or []
        counts = {"candidates": sum(1 for r in rows if r.get("action") == "CANDIDATE"),
                  "skips": sum(1 for r in rows if r.get("action") == "SKIP"),
                  "exits": len(cands.get("exits") or [])} if cands else None
    else:
        counts = summary.get("counts")
    tickets = [t for t in approach.get("tickets", [])
               if t.get("status") in (("dry_run", "refused") if a.dry_run else ("ready",))]
    cancels = [] if a.dry_run else approach.get("cancels") or []
    status = ("duplicate" if duplicate else "failed" if code != 0 else
              ("dry_run" if a.dry_run else "done") if complete else "missing")
    out = {
        "run": a.run, "session_date": day, "dry_run": a.dry_run,
        "exit_code": code, "start": start,
        "status": status,
        "control_state": summary.get("control_state"),
        "counts": counts,
        "equity": summary.get("equity"),
        "warnings": summary.get("warnings") or [],
        "cancels": cancels,
        "tickets": tickets,
        "log": str(log_path) if log_path is not None else None,
        "next": ("nothing: dry run" if a.dry_run else
                 "relayed by the scheduled runner" if os.environ.get("FTSD_RELAY_ORDERS") else
                 "submit cancels then ready tickets exactly as printed; save the order list and run "
                 "scripts/order_reports.py" if (tickets or cancels) else
                 "nothing to submit"),
    }
    if not a.dry_run and not duplicate:
        out["slack"] = local_ops.slack(run_line(a.run, out, {"cancels": cancels, "start": start}, False))
    print(json.dumps(out, indent=2, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
