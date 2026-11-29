"""Report the current TEST_FIRE path; never authorize a quantity or submit an order.

Uses the ordinary us_open dry-run pipeline, not a supervised minimum-size drill.
Runtime paths and session binding come exclusively from desk_common's environment.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
import sys

import desk_common as dc
import market_data
import run_cycle
import signal_engine
from load_config import ConfigError, load_config

ARTIFACTS = ("candidates.json", "approved_orders.json")
DATA_ERRORS = (dc.MissingData, OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError)


def _version(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino, stat.st_size
    except FileNotFoundError:
        return None


def _artifact(path, before, binding, report):
    try:
        version = _version(path)
        if version is None:
            raise dc.MissingData("file absent")
        doc = dc.read_json(path)
        if (version == before or not isinstance(doc, dict)
                or any(doc.get(k) != v for k, v in binding.items())
                or doc.get("dry_run") is not True):
            report["stale"].append(path.name)
            raise dc.MissingData("not freshly generated for this us_open dry run")
        return doc
    except DATA_ERRORS as exc:
        report["missing"].append(f"{path.name}: {exc}")
        return None


def _check(report, config, now):
    strategy = config.strategy
    today = dc.session_date(now, strategy)
    paths = run_cycle.Paths(
        state=dc.STATE_DIR, logs=dc.LOGS_DIR,
        raw=dc.DATA_DIR / "raw" / today.isoformat(), dashboard=dc.DASHBOARD_DIR,
        cache=dc.DATA_DIR / "cache", bars_cache=dc.STATE_DIR / "market_data",
        memory_root=None, sync=False,
    )
    report.update(session_date=today.isoformat(), generated_at_sgt=dc.ts_sgt(now))
    blockers = report["blockers"]
    if not dc.in_regular_session(now, strategy):
        blockers.append("instruments.session: outside the regular session")
    calendar = run_cycle.calendar_today(strategy, today)
    if not calendar["in_window"]:
        blockers.append("calendar.window")
    if not calendar["trading_day"]:
        blockers.append("calendar.us_closed")
    if calendar["flatten"]:
        blockers.append("calendar.flatten_all")
    control = run_cycle.read_control(paths.state / "CONTROL.md")
    if control != "RUN":
        blockers.append(f"control_state: {control}")
    if not config.account_confirmed:
        blockers.append("accounts.competition_account_id: unconfirmed")

    before = {name: _version(paths.state / name) for name in ARTIFACTS}
    lines = []
    try:
        # No wrapper, cloud seat, broker call, memory sync or live-mode switch.
        with redirect_stdout(io.StringIO()):
            code = run_cycle.cycle("us_open", dry_run=True, config=config, now=now,
                                   tickers=dc.tickers_arg(None, strategy), paths=paths, log=lines.append)
        if code != 0:
            report["missing"].append(f"us_open pipeline: exit {code}")
            report["missing"].extend(line for line in lines if line.startswith("missing:"))
    except DATA_ERRORS as exc:
        report["missing"].append(f"us_open pipeline: {exc}")
    binding = {"session_date": today.isoformat(), "run": "us_open",
               "dry_run": True, "ts_sgt": dc.ts_sgt(now)}
    candidates, approved = [_artifact(paths.state / name, before[name], binding, report)
                            for name in ARTIFACTS]

    # Check source timestamps even when a freeze prevented artifact generation.
    market = market_data.ingest(paths.raw, list(strategy["universe"]), today,
                                bars_cache_dir=paths.bars_cache)
    report["missing"].extend(market["missing"])
    ages = market_data.quote_ages(market["quotes"], list(strategy["universe"]), now,
                                  strategy["data"]["max_quote_age_min"])
    report["stale"].extend(t for t, age in ages.items() if age["stale"])
    params = signal_engine.parse_params(strategy, config.risk)
    reg = signal_engine.regime(market["bars"].get(strategy["gauge"], []), strategy, params)
    report["regime"] = reg
    path = signal_engine.below_both_rule(strategy)[0] if reg["state"] == "below_both" else strategy["gauge"]
    report["candidate_path"] = path
    relevant = strategy["clusters"][path] if reg["state"] == "below_both" else [path]
    signals = signal_engine.score_all(market["bars"], list(dict.fromkeys([strategy["gauge"], *relevant])), params)
    report["missing"].extend(f"{ticker}: {signal['missing']}" for ticker, signal in signals.items()
                             if signal.get("missing"))
    if candidates is None or approved is None:
        return
    if candidates["regime"] != reg:
        report["missing"].append("candidates.json: regime differs from current bars")
    report["missing"].extend(candidates["missing"])
    report["stale"].extend(candidates["stale"])
    assessment = candidates["assessment"]
    report["evidence"] = {
        "ordinary_strategy_candidates": [run_cycle.summary_row(row) for row in candidates["rows"]],
        "guard_rules": assessment["rules_fired"],
        "ordinary_strategy_verdicts": approved["verdicts"],
        "quantity_note": "Ordinary strategy quantities are evidence only, not reviewed minimum TEST_FIRE quantities.",
    }
    blockers.extend(assessment["rules_fired"])
    report["missing"].extend(rule for rule in assessment["rules_fired"] if rule.startswith("missing:"))
    if assessment["control_state"] != "RUN":
        blockers.append(f"control_state: {assessment['control_state']}")
    if not assessment["entries_allowed"]:
        blockers.append(assessment["entry_block_rule"] or "risk_guard.entries_allowed")
    for flag in ("flatten_all", "cancel_entries", "escalate"):
        if assessment[flag]:
            blockers.append(f"risk_guard.{flag}")
    report["missing"].extend(f"{ticker}: candidate evidence missing" for ticker in relevant
                             if ticker not in {row["ticker"] for row in candidates["rows"]})
    for row in candidates["rows"]:
        if row["ticker"] in relevant and row.get("rule_fired"):
            reason = f"{row['ticker']}: {row['rule_fired']}"
            blockers.append(reason)
            if row["rule_fired"].startswith("missing:"):
                report["missing"].append(reason)
    for verdict in approved["verdicts"]:
        if verdict["ticker"] in relevant and verdict["decision"] == "REJECT":
            blockers.append(f"{verdict['ticker']}: {verdict['rule']}")
    for ticket in approved["tickets"]:
        if ticket["ticker"] in relevant and ticket["status"] == "refused":
            blockers.append(f"{ticket['ticker']}: {ticket['reason']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--now", help="ISO time with timezone offset; default = real UTC now")
    args = parser.parse_args(argv)
    report = {
        "run": "test_fire", "session_date": "missing", "generated_at_sgt": "missing",
        "dry_run": True, "status": "missing", "eligibility": "blocked",
        "regime": "missing", "candidate_path": "missing", "stale": [], "missing": [],
        "blockers": [], "tickets": [], "cancels": [], "evidence": {},
        "test_fire_quantity_authorized": False,
        "authorization": "No eligible TEST_FIRE quantity is authorized by this check.",
    }
    try:
        now = dc.parse_now(args.now)
        report["generated_at_sgt"] = dc.ts_sgt(now)
        _check(report, load_config(), now)
    except (ConfigError, *DATA_ERRORS) as exc:
        report["missing"].append(f"missing: {exc}")
    for key in ("stale", "missing", "blockers"):
        report[key] = list(dict.fromkeys(report[key]))
    if not report["missing"] and not report["stale"]:
        report["status"] = "done"
        report["eligibility"] = "blocked" if report["blockers"] else "requires_supervised_guard_review"
    try:
        dc.write_json(dc.STATE_DIR / "test_fire_report.json", report)
    except DATA_ERRORS as exc:
        report.update(status="missing", eligibility="blocked")
        report["missing"].append(f"test_fire_report.json: {exc}")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
