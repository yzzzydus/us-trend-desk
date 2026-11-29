"""Prove FTSD_VALIDATION keeps the scheduled runner and its lifecycle children out of real state."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def fingerprint(folder: Path) -> dict[str, tuple[int, int]]:
    if not folder.exists():
        return {}
    return {p.relative_to(folder).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in folder.rglob("*") if p.is_file()}


def test_scheduled_run_state_follows_the_validation_namespace():
    namespace = "pytest-isolation-module"
    code = ("import scheduled_run, desk_common;"
            "print(scheduled_run.STATE_DIR.resolve());"
            "print(desk_common.STATE_DIR.resolve())")
    env = {**os.environ, "FTSD_VALIDATION": namespace}
    env.pop("FTSD_SESSION_DATE", None)
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "scripts", env=env,
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    runner_state, runtime_state = out.stdout.strip().splitlines()
    expected = (ROOT / "data" / "validation" / namespace / "state").resolve()
    assert Path(runner_state) == expected
    assert Path(runtime_state) == expected
    assert Path(runner_state) != (ROOT / "state").resolve()


def test_admitted_run_writes_only_inside_the_namespace():
    namespace = "pytest-isolation-write"
    runtime = ROOT / "data" / "validation" / namespace
    shutil.rmtree(runtime, ignore_errors=True)
    before = {f"state/{name}": stamp for name, stamp in fingerprint(ROOT / "state").items()}
    before.update({f"logs/{name}": stamp for name, stamp in fingerprint(ROOT / "logs").items()})
    env = {**os.environ, "FTSD_VALIDATION": namespace}
    env.pop("FTSD_SESSION_DATE", None)
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "automation_run.py"), "begin",
                           "--run", "pre_market", "--session-date", "2026-11-23"],
                          cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    try:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        doc = json.loads(proc.stdout)
        assert doc["status"] == "admitted"
        assert Path(doc["state_dir"]).resolve() == (runtime / "state").resolve()
        assert Path(doc["raw_dir"]).resolve() == (runtime / "data" / "raw" / "2026-11-23").resolve()
        record = runtime / "state" / "run_records" / "2026-11-23" / "pre_market" / "live"
        assert (record / "started.json").is_file()
        after = {f"state/{name}": stamp for name, stamp in fingerprint(ROOT / "state").items()}
        after.update({f"logs/{name}": stamp for name, stamp in fingerprint(ROOT / "logs").items()})
        assert after == before
    finally:
        shutil.rmtree(runtime, ignore_errors=True)
