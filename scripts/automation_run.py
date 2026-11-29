from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path


ORDER_RUNS = ("us_open", "us_mid", "us_close")
RUNS = ("pre_market", *ORDER_RUNS, "daily_review", "test_fire")


def atomic_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".record-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(doc, stream, indent=2, default=str)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def seed_validation(root: Path, runtime: Path, day: date) -> None:
    for folder in ("state", "logs", "data", "dashboard"):
        (runtime / folder).mkdir(parents=True, exist_ok=True)
    for name in ("CONTROL.md", "ledger.json", "catalysts.json", "skeptic.json", "plan.json"):
        source = root / "state" / name
        target = runtime / "state" / name
        if source.exists() and not target.exists():
            shutil.copy2(source, target)
    for folder in (root / "data" / "raw", root / "state" / "market_data"):
        target = runtime / folder.relative_to(root)
        if folder.exists() and not target.exists():
            shutil.copytree(folder, target)
    (runtime / "data" / "raw" / day.isoformat()).mkdir(parents=True, exist_ok=True)


def validate_result(run: str, mode: str, day: date, stamp: str, result: dict, state: Path,
                    *, artifact: dict | None = None) -> dict:
    if result.get("session_date") != day.isoformat():
        raise ValueError("missing: result for this NY session")
    if run in ORDER_RUNS:
        expected = "dry_run" if mode == "dry" else "done"
        if (result.get("status") != expected or result.get("exit_code") != 0 or result.get("run") != run
                or result.get("dry_run") is not (mode == "dry")):
            raise ValueError("missing: completed order preview")
        if mode == "dry" and (result.get("cancels") or any(t.get("status") == "ready" for t in result.get("tickets", []))):
            raise ValueError("refused: executable actions in dry mode")
        if artifact is None:
            artifact = json.loads((state / "approved_orders.json").read_text(encoding="utf-8"))
        if any(artifact.get(k) != v for k, v in {"session_date": day.isoformat(), "run": run,
                                                "ts_sgt": stamp, "dry_run": mode == "dry"}.items()):
            raise ValueError("missing: fresh order artifact")
    else:
        name = {"pre_market": "plan.json", "daily_review": "advice.json", "test_fire": "test_fire_report.json"}[run]
        artifact = json.loads((state / name).read_text(encoding="utf-8"))
        allowed = ({"done"} if run == "test_fire" else {"dry_run", "closed"} if mode == "dry"
                   else {"planned", "no_candidates", "closed"} if run == "pre_market" else {"done", "closed"})
        if result.get("status") != artifact.get("status") or artifact.get("status") not in allowed or any(artifact.get(k) != v for k, v in {
                "run": run, "session_date": day.isoformat(), "generated_at_sgt": stamp,
                "dry_run": mode == "dry"}.items()):
            raise ValueError("missing: fresh successful research output")
    return artifact


def redact_secrets(text: str) -> str:
    for name in ("SLACK_WEBHOOK_URL", "QODER_PAT"):
        value = os.environ.get(name)
        if value:
            text = text.replace(value, "[redacted]")
    return text


def safe_error(text: str) -> str:
    text = re.sub(r"https?://\S+", "[redacted URL]", redact_secrets(text))
    text = re.sub(r"<(?:@|!)[^>]*>|@(here|channel|everyone)\b", "[mention removed]", text)
    return " ".join(text.split()).replace("<", "[").replace(">", "]")[:500]


def execution_error(stdout: str, exit_code: int) -> str:
    try:
        output = json.loads(stdout)
    except ValueError:
        output = None
    if isinstance(output, dict):
        error = output.get("error")
        if not isinstance(error, str) or not error.strip():
            alerts = output.get("alerts")
            error = alerts[-1] if isinstance(alerts, list) and alerts else None
        if isinstance(error, str) and error.strip():
            return safe_error(error)
    return f"worker exited with code {exit_code}; see execution.log"


def check_result(record_dir: Path, identity: dict, label: str, error: str = "") -> dict:
    import local_ops
    import run_lifecycle

    reason = ""
    try:
        result = json.loads((record_dir / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        reason = "missing: readable result.json"
    else:
        if not isinstance(result, dict) or any(result.get(k) != v for k, v in identity.items()):
            reason = "missing: matching result.json"
        elif (result.get("status") != "done" or type(result.get("exit_code")) is not int
              or result["exit_code"] != 0):
            detail = result.get("error")
            reason = detail if isinstance(detail, str) and detail.strip() else (
                f"result status={result.get('status', 'missing')} exit_code={result.get('exit_code', 'missing')}")
        elif not isinstance(result.get("output"), dict) or not run_lifecycle._timestamp(result.get("executed_at")):
            reason = "missing: valid successful result evidence"
        else:
            try:
                completed = run_lifecycle._read_record(record_dir / "completed.json", identity, "completed")
            except ValueError:
                completed = None
            if completed is None:
                reason = "missing: valid completion record; see finalize.log"
            elif any(k not in completed["evidence"] or completed["evidence"][k] != v for k, v in result.items()):
                reason = "missing: completion matching result.json"
            elif identity["run"] in ORDER_RUNS and identity["mode"] == "live":
                from order_completion import confirmed_completion
                if not confirmed_completion(record_dir):
                    reason = "UNRESOLVED: missing verified broker completion"
    if not reason:
        return {**identity, "status": "succeeded", "slack": None}
    reason = safe_error(f"{error}; {reason}" if error else reason)
    out = {**identity, "status": "failed", "error": reason}
    record_dir.mkdir(parents=True, exist_ok=True)
    try:
        handle = (record_dir / "failure_alert_started.json").open("x", encoding="utf-8")
    except FileExistsError:
        return {**out, "alert": "already_attempted", "slack": None}
    # Claim before posting: an interrupted or uncertain delivery must not be replayed.
    with handle:
        json.dump(out, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    key = f"{identity['session_date']}:{identity['run']}:{identity['mode']}"
    try:
        posted = local_ops.slack(f"{label} FAILURE run={identity['run']} key={key} error={reason}")
    except Exception as exc:
        posted = {"posted": False, "error": type(exc).__name__}
    out["slack"] = posted
    atomic_json(record_dir / "failure_alert.json", out)
    return out


def publish_artifacts(day: date, run: str) -> None:
    """Build site/snapshot.json and the shadow-indicator log. Never raises and never
    changes a run's exit code: publishing is a separate automation."""
    try:
        import desk_common
        import shadow_indicators
        import tracking_snapshot
        paths = desk_common
        tracking_snapshot.build_and_write(paths.RUNTIME_ROOT / "site", paths.STATE_DIR,
                                          paths.LOGS_DIR, paths.DATA_DIR)
        shadow_indicators.write_report(paths.STATE_DIR, day.isoformat(),
                                       out_dir=paths.LOGS_DIR / "shadow_indicators")
    except Exception as exc:  # noqa: BLE001 - a tracking failure must never fail a run
        try:
            from desk_common import LOGS_DIR, append_text, ts_sgt, utc_now
            append_text(LOGS_DIR / "publish" / "build.log",
                        f"{ts_sgt(utc_now())} FAILED {run} {day.isoformat()}: {safe_error(str(exc))}\n")
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("context", "begin", "execute", "finish", "alarm", "check-result"))
    parser.add_argument("--run", required=True, choices=RUNS)
    parser.add_argument("--mode", choices=("dry", "live"))
    parser.add_argument("--session-date", type=date.fromisoformat)
    parser.add_argument("--validation")
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--error", default="", help="non-secret failed capture or finalization step")
    args = parser.parse_args(argv)
    if args.action == "check-result" and args.session_date is None:
        parser.error("check-result requires --session-date from the admitted run")
    if args.validation:
        os.environ["FTSD_VALIDATION"] = args.validation
    if args.session_date:
        os.environ["FTSD_SESSION_DATE"] = args.session_date.isoformat()

    from desk_common import ROOT, RUNTIME_ROOT, STATE_DIR, DATA_DIR, VALIDATION, session_date, utc_now, ts_sgt
    from load_config import load_config
    import local_ops
    import run_lifecycle

    config = load_config()
    schedule = local_ops.load_schedule()
    now = utc_now()
    schedule_run = "us_open" if args.run == "test_fire" else args.run
    day = args.session_date or (local_ops.session_day_for(schedule_run, now, schedule) if args.run == "daily_review"
                                else session_date(now, config.strategy))
    os.environ["FTSD_SESSION_DATE"] = day.isoformat()
    mode = args.mode or local_ops.mode_for(schedule_run, day, schedule)
    if args.run == "test_fire":
        mode = "dry"
    if args.run in ORDER_RUNS and mode != local_ops.mode_for(args.run, day, schedule):
        raise ValueError("refused: order mode does not match configured automation mode")
    if args.run == "test_fire" and mode != "dry":
        raise ValueError("refused: TEST_FIRE automation is report-only")
    label = f"US Trend Desk [validation:{VALIDATION}]" if VALIDATION else "US Trend Desk"
    records = STATE_DIR / "run_records"
    record_dir = records / day.isoformat() / args.run / mode
    identity = {"run": args.run, "session_date": day.isoformat(), "mode": mode}
    context = {**identity, "namespace": VALIDATION or "production", "actual_sgt": ts_sgt(now),
               "state_dir": str(STATE_DIR), "raw_dir": str(DATA_DIR / "raw" / day.isoformat()),
               "records_dir": str(record_dir), "trading_day": local_ops.is_trading_day(day, config.strategy)}
    if args.action == "context":
        print(json.dumps(context, indent=2))
        return 0
    if args.action == "check-result":
        result = check_result(record_dir, identity, label, args.error)
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "succeeded" else 1
    if args.action == "alarm":
        missing = run_lifecycle.missed(records, now, config, schedule)
        result = local_ops.slack(f"{label}: missing completions\n" + "\n".join(
            f"{r['session_date']} {r['run']} ({r['mode']})" for r in missing)) if missing else None
        print(json.dumps({"missing_completions": missing, "slack": result}, indent=2))
        return 0
    if args.run in ORDER_RUNS and mode == "live" and (record_dir / "completed.json").exists():
        from order_completion import confirmed_completion
        if not confirmed_completion(record_dir):
            print(json.dumps({**identity, "status": "UNRESOLVED", "reason": "invalid broker completion record",
                              "tickets": [], "cancels": []}))
            return 1
    if args.action == "begin":
        decision = run_lifecycle.begin(records, args.run, day, mode, now, retry=args.retry)
        out = {**context, **decision}
        if decision["status"] == "started":
            out["slack"] = local_ops.slack(
                f"{label}: {args.run} {day} ({mode}) started without completion; "
                "no retry; inspect the original run")
        elif decision["status"] == "admitted":
            if VALIDATION:
                seed_validation(ROOT, RUNTIME_ROOT, day)
            if args.retry:
                out["slack"] = local_ops.slack("RETRY: primary run failed to start")
        print(json.dumps(out, indent=2, default=str))
        return 0 if decision["status"] in ("admitted", "completed") else 1

    started = json.loads((record_dir / "started.json").read_text(encoding="utf-8"))
    if any(started.get(k) != v for k, v in identity.items()):
        raise ValueError("missing: matching started record")
    if (record_dir / "completed.json").exists():
        run_lifecycle.begin(records, args.run, day, mode, now)
        print(json.dumps({**identity, "status": "completed", "tickets": [], "cancels": []}))
        return 0
    result_path = record_dir / "result.json"
    if args.action == "execute":
        try:
            with (record_dir / "work_started.json").open("x", encoding="utf-8") as stream:
                json.dump({**identity, "actual_sgt": ts_sgt(now)}, stream)
        except FileExistsError:
            raise ValueError("refused: work was already attempted; inspect original result") from None
        script = ("order_run.py" if args.run in ORDER_RUNS else
                  {"pre_market": "premarket.py", "daily_review": "daily_review.py", "test_fire": "test_fire_check.py"}[args.run])
        command = [sys.executable, str(ROOT / "scripts" / script), "--now", now.isoformat()]
        if args.run in ORDER_RUNS:
            command += ["--run", args.run]
        if mode == "dry" and args.run != "test_fire":
            command.append("--dry-run")
        try:
            process = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
            (record_dir / "execution.log").write_text(redact_secrets(process.stdout + process.stderr), encoding="utf-8")
            publish_artifacts(day, args.run)
            if process.returncode != 0:
                failure = {**identity, "status": "failed", "exit_code": process.returncode,
                           "error": execution_error(process.stdout, process.returncode)}
                atomic_json(result_path, failure)
                print(json.dumps({**failure, "log": str(record_dir / "execution.log")}))
                return process.returncode
            result = json.loads(process.stdout)
            if not isinstance(result, dict):
                raise ValueError("missing: worker JSON object")
            artifact = validate_result(args.run, mode, day, ts_sgt(now), result, STATE_DIR)
            evidence = {**identity, "status": "done", "exit_code": 0, "output": result,
                        "artifact_status": artifact.get("status"), "executed_at": ts_sgt(now),
                        "finished_at": ts_sgt(utc_now())}
            if args.run in ORDER_RUNS and mode == "live":
                from order_completion import ledger_digest
                evidence.update(order_artifact=artifact, ledger_sha256=ledger_digest(STATE_DIR))
            atomic_json(result_path, evidence)
        except (OSError, ValueError) as exc:
            atomic_json(result_path, {**identity, "status": "failed", "exit_code": 1,
                                      "error": safe_error(str(exc))})
            raise
        print(json.dumps(evidence, indent=2))
        return 0

    live_order = args.run in ORDER_RUNS and mode == "live"
    if live_order:
        import order_completion
        from desk_common import LOGS_DIR
        reconciliation = order_completion.complete(record_dir, STATE_DIR, LOGS_DIR, identity, config, now)
        if reconciliation["status"] != "reconciled":
            print(json.dumps(reconciliation, indent=2))
            return 1
    evidence = json.loads(result_path.read_text(encoding="utf-8"))
    if (any(evidence.get(k) != v for k, v in identity.items()) or evidence.get("status") != "done"
            or evidence.get("exit_code") != 0 or not isinstance(evidence.get("output"), dict)
            or not evidence.get("executed_at")):
        raise ValueError("missing: successful result; completion not recorded")
    if live_order:
        evidence["reconciliation"] = reconciliation
    else:
        validate_result(args.run, mode, day, evidence["executed_at"], evidence["output"], STATE_DIR)
    try:
        if not VALIDATION and args.run != "test_fire":
            command = [sys.executable, str(ROOT / "scripts" / "finalize_run.py"), "--run", args.run]
            process = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
            (record_dir / "finalize.log").write_text(process.stdout + process.stderr, encoding="utf-8")
            if process.returncode != 0:
                if live_order:
                    print(json.dumps(order_completion.unresolved(record_dir, STATE_DIR, identity,
                                                                 "finalization failed; no replay")))
                else:
                    print(json.dumps({**identity, "status": "finalize_failed", "log": str(record_dir / "finalize.log")}))
                return process.returncode
        completed = run_lifecycle.complete(records, args.run, day, mode, utc_now(), evidence)
        publish_artifacts(day, args.run)
    except (OSError, ValueError) as exc:
        if live_order:
            print(json.dumps(order_completion.unresolved(record_dir, STATE_DIR, identity, str(exc))))
            return 1
        raise
    missing = run_lifecycle.missed(records, utc_now(), config, schedule)
    alarm = local_ops.slack(f"{label}: missing completions\n" + "\n".join(
        f"{r['session_date']} {r['run']} ({r['mode']})" for r in missing)) if missing else None
    notification = {"missing_completions": missing, "slack": alarm}
    atomic_json(record_dir / "notifications.json", notification)
    print(json.dumps({**identity, "status": "completed", "record": str(record_dir / "completed.json"),
                      "completed_at": completed.get("completed_at"), **notification}, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "missing", "error": safe_error(str(exc))}))
        sys.exit(1)
