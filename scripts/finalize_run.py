"""Close a run: verify the account and commit state/ and logs/ only.

  .venv/Scripts/python.exe scripts/finalize_run.py --run us_open

The commit includes state/ and logs/ and nothing else. It is skipped (not forced) when a
broker snapshot is missing or names another account; the reasons are printed instead.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from desk_common import STATE_DIR, read_json, utc_now
from load_config import load_config
import local_ops


def preflight(run: str, state_dir: Path, config) -> dict:
    problems = []
    if not config.account_confirmed:
        problems.append("accounts.competition_account_id is unconfirmed")
    expected = config.account_id
    for name in ("broker_cash.json", "broker_positions.json"):
        doc = read_json(state_dir / name, default={}) or {}
        acc = doc.get("acc_id")
        if not acc:
            problems.append(f"missing: {name}")
        elif acc != expected:
            problems.append(f"{name} names account {acc}, not {expected}")
        if acc == expected and not doc.get("fetched_at"):
            problems.append(f"missing: fetched_at in {name}")
    control = (state_dir / "CONTROL.md")
    if control.exists():
        word = control.read_text(encoding="utf-8").strip().upper()
        if word not in ("RUN", "HALT", "FROZEN"):
            problems.append(f"CONTROL.md says {word!r}")
        elif word == "FROZEN":
            problems.append("CONTROL.md is FROZEN: commit the state, do not trade")
    return {"ok": not problems, "problems": problems, "account": expected if config.account_confirmed else None}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run", required=True, choices=local_ops.RUN_ORDER)
    p.add_argument("--note", default="")
    p.add_argument("--now", default=None)
    a = p.parse_args(argv)
    now = datetime.fromisoformat(a.now) if a.now else utc_now()
    if now.tzinfo is None:
        p.error("--now needs a timezone offset")
    config = load_config()
    check = preflight(a.run, STATE_DIR, config)
    day = local_ops.session_day_for(a.run, now)
    message = f"{a.run} {day.isoformat()}: state and logs"
    if a.note:
        message += f" ({a.note})"
    result = local_ops.commit(message)
    print(json.dumps({"run": a.run, "session_date": day.isoformat(), "preflight": check,
                      "commit": result}, indent=2))
    if not check["ok"]:
        return 1
    return 0 if result.get("committed") or result.get("reason") == "nothing to commit" else 1


if __name__ == "__main__":
    sys.exit(main())
