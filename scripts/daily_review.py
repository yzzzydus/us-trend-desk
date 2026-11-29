"""daily_review: local review run, one stateless cloud coach call, advice saved locally.

  powershell -NoProfile -Command "$env:QODER_PAT=[Environment]::GetEnvironmentVariable('QODER_PAT','User'); .venv\\Scripts\\python.exe scripts\\daily_review.py"

The coach is advisory only: its one proposed parameter change is validated against
risk.yaml coach_fence.editable and the schema bounds, recorded, and never applied.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "scripts", ROOT / "cloud" / "route_b"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from desk_common import LOGS_DIR, STATE_DIR, read_json, ts_sgt, utc_now  # noqa: E402
from load_config import RISK_SCHEMA, STRATEGY_SCHEMA, load_config  # noqa: E402
import local_ops  # noqa: E402
import seat_call  # noqa: E402

BOUNDS = {
    "entry.min_technical_score": STRATEGY_SCHEMA["required"]["entry"]["required"]["min_technical_score"],
    "exit.stop_atr_multiple": STRATEGY_SCHEMA["required"]["exit"]["required"]["stop_atr_multiple"],
    "per_trade.risk_pct": RISK_SCHEMA["required"]["per_trade"]["required"]["risk_pct"],
}
COACH_MIN_NEW_TRADES = 5


def coach_progress(ledger: dict, prior_advice: dict | None) -> dict:
    """Closed non-test_fire trades since the last coach run, keyed by the advice.json marker."""
    marker = (prior_advice or {}).get("coach_marker") or {}
    seen = set(marker.get("trade_ids") or [])
    closed = [t for t in ledger.get("closed_trades") or []
              if t.get("exit_date") and not t.get("test_fire") and t.get("trade_id")]
    new = [t for t in closed if t.get("trade_id") not in seen]
    return {"due": len(new) >= COACH_MIN_NEW_TRADES, "new_trades": len(new),
            "closed_total": len(closed),
            "trade_ids": sorted(str(t.get("trade_id")) for t in closed)}


def check_proposal(prop, config) -> dict:
    """Advisory check only; nothing here writes config."""
    if prop in (None, {}, []):
        return {"status": "none"}
    if not isinstance(prop, dict):
        return {"status": "rejected", "why": "proposal is not an object"}
    field, after = prop.get("field"), prop.get("after")
    if field not in config.risk["coach_fence"]["editable"] or field not in BOUNDS:
        return {"status": "rejected", "why": f"{field!r} is outside coach_fence.editable"}
    spec = BOUNDS[field]
    if not isinstance(after, (int, float)) or isinstance(after, bool):
        return {"status": "rejected", "why": "after is not a number"}
    if spec["type"] == "int" and after != int(after):
        return {"status": "rejected", "why": "after is not an integer"}
    if not spec["min"] <= after <= spec["max"]:
        return {"status": "rejected", "why": f"after {after} outside {spec['min']}..{spec['max']}"}
    evidence = prop.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        return {"status": "rejected", "why": "no trade-id evidence"}
    return {"status": "advisory", "field": field, "after": after, "evidence": [str(e) for e in evidence][:10],
            "why": str(prop.get("why") or "")[:300], "expected": str(prop.get("expected") or "")[:300]}


def close_out_trades(ledger: dict) -> list[dict]:
    rows = [t for t in ledger.get("closed_trades", []) if t.get("exit_date")]
    rows.sort(key=lambda t: str(t.get("exit_date")))
    return [{"trade_id": t.get("trade_id"), "ticker": t.get("ticker"), "exit_date": t.get("exit_date"),
             "exit_type": t.get("exit_type"), "pnl_net": t.get("pnl_net"), "r_multiple": t.get("r_multiple")}
            for t in rows[-5:]]


def coach_prompt(today: str, summary: dict, trades: list[dict], now_sgt: str) -> str:
    payload = {k: summary.get(k) for k in ("headline", "status", "control_state", "equity", "counts",
                                          "warnings", "assessment", "post_mortem", "participation")}
    return "\n".join([
        f"You are Coach. The New York session {today} has just closed; the desk clock is {now_sgt}.",
        "You are advisory. You cannot change limits, the drawdown ladder, kill switches or invalidation "
        "rules, and nothing you write is applied automatically. Do not read files or run commands.",
        "Here is the desk run summary JSON:",
        json.dumps(payload, default=str)[:4000],
        "Closed trades seen so far (last 5; empty means none yet):",
        json.dumps(trades, default=str),
        "Reply with JSON only:",
        '{"market_summary": "two sentences", "discipline_notes": ["..."], '
        '"lesson": "one sentence or empty", "config_proposal": null}',
        "A config_proposal is allowed only on a sample of at least the invalidation trade count, only "
        "for entry.min_technical_score (3..5), exit.stop_atr_multiple (1.5..3.0) or "
        "per_trade.risk_pct (0.25..0.75), and must look like "
        '{"field": "entry.min_technical_score", "after": 4, "evidence": ["trade ids"], "why": "...", '
        '"expected": "..."}. Otherwise use null.',
    ])


def advice_markdown(today: str, advice: dict, check: dict) -> str:
    lines = [f"# Daily review {today}", "", str(advice.get("market_summary") or "").strip(), ""]
    notes = advice.get("discipline_notes") or []
    if notes:
        lines += ["## Discipline"] + [f"- {n}" for n in notes] + [""]
    if advice.get("lesson"):
        lines += ["## Lesson", str(advice["lesson"]).strip(), ""]
    lines += [f"## Proposal: {check.get('status')}"]
    if check.get("status") == "advisory":
        lines.append(f"{check['field']} -> {check['after']} (evidence {', '.join(check['evidence'])})")
    elif check.get("why"):
        lines.append(check["why"])
    return "\n".join(lines) + "\n"


def run(now: datetime, dry_run: bool) -> int:
    config = load_config()
    start = local_ops.start_report("daily_review", now, config)
    today = start["session_date"]
    out = {"schema": 1, "run": "daily_review", "session_date": today, "dry_run": dry_run,
           "generated_at_sgt": now.astimezone(local_ops.SGT).isoformat(timespec="seconds"),
           "status": "running", "start": start, "cloud": {}, "alerts": list(start["alerts"]),
           "advice": None, "proposal": None, "slack": None}

    def save(status: str, code: int) -> int:
        out["status"] = status
        local_ops.write_json_safe(STATE_DIR / "advice.json", out)
        if not dry_run:
            cloud = out.get("cloud") or {}
            cloud_text = "skipped" if cloud.get("skipped") else f"{cloud.get('credits')} cr"
            text = (f"US Trend Desk daily_review {today} — {status}\n"
                    f"Equity {((out.get('advice') or {}).get('equity')) or 'missing'}; "
                    f"proposal {(out.get('proposal') or {}).get('status')}; "
                    f"cloud {cloud_text}")
            for alert in out["alerts"]:
                text += f"\nWARN {alert}"
            out["slack"] = local_ops.slack(text)
            local_ops.write_json_safe(STATE_DIR / "advice.json", out)
        print(json.dumps({k: out[k] for k in ("status", "session_date", "cloud", "proposal",
                                              "alerts", "slack")}, indent=2))
        return code

    if not start["trading_day"]:
        out["alerts"].append("US market closed; no review")
        return save("closed", 0)
    code, _, _ = local_ops.run_cycle("daily_review", dry_run=dry_run, now=now, session_day=today)
    if code != 0:
        out["alerts"].append(f"review cycle failed (exit {code}); see logs/runs")
        return save("missing", 1)
    if dry_run:
        return save("dry_run", 0)
    summary = read_json(STATE_DIR / "run_summary.json", default={}) or {}
    if (summary.get("session_date") != today or summary.get("run") != "daily_review"
            or summary.get("status") != "done" or summary.get("exit_code") != 0
            or summary.get("ts_sgt") != ts_sgt(now)):
        out["alerts"].append("missing: successful run_summary.json for this session and timestamp")
        return save("missing", 1)
    ledger = read_json(STATE_DIR / "ledger.json", default={}) or {}
    trades = close_out_trades(ledger)
    prior = read_json(STATE_DIR / "advice.json", default={}) or {}
    progress = coach_progress(ledger, prior)
    out["coach"] = {"due": progress["due"], "new_trades": progress["new_trades"],
                    "closed_total": progress["closed_total"], "min_new_trades": COACH_MIN_NEW_TRADES}
    out["coach_marker"] = prior.get("coach_marker") or {"trade_ids": [], "run_at": None}
    if not progress["due"]:
        out["cloud"] = {"skipped": True, "credits": None}
        return save("done", 0)
    now_sgt = now.astimezone(local_ops.SGT).isoformat(timespec="seconds")
    try:
        coach = seat_call.run_seat("coach", coach_prompt(today, summary, trades, now_sgt),
                                   title=f"daily_review coach {today}",
                                   out_path=STATE_DIR / "cloud" / "coach.json")
        out["cloud"] = {k: coach.get(k) for k in ("session_id", "credits", "status", "alert")}
        advice = seat_call.parse_json_reply(coach["text"])
    except (seat_call.SeatError, ValueError) as exc:
        out["alerts"].append(f"coach: {exc}")
        return save("missing", 1)
    if coach.get("alert"):
        out["alerts"].append("cloud: coach reply above the per-call credit threshold")
    out["advice"] = {
        "market_summary": str(advice.get("market_summary") or "")[:1000],
        "discipline_notes": [str(n)[:300] for n in advice.get("discipline_notes") or []][:8],
        "lesson": str(advice.get("lesson") or "")[:500],
        "equity": (summary.get("equity") or {}).get("equity"),
        "trades": len(trades),
    }
    out["proposal"] = check_proposal(advice.get("config_proposal"), config)
    out["coach_marker"] = {"trade_ids": progress["trade_ids"], "run_at": now_sgt}
    path = LOGS_DIR / "reviews" / f"{today}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(advice_markdown(today, out["advice"], out["proposal"]), encoding="utf-8")
    return save("done", 0)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--now", default=None)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    now = datetime.fromisoformat(a.now) if a.now else utc_now()
    if now.tzinfo is None:
        p.error("--now needs a timezone offset")
    return run(now, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
