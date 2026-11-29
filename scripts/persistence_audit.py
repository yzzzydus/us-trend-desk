"""Measure persistent files and provide capped text I/O for agent-authored memories."""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

from desk_common import (MEMORY_FILE_BYTES, MEMORY_HARD_BYTES, ROOT, append_text, read_text,
                         write_json, write_text)

DIRECTORIES = ("memory", "state", "logs", "dashboard")
SEED_FILES = {"memory/CHANGELOG.md", "memory/catalysts.md", "memory/lessons.md", "docs/SPEC.md",
              "state/CONTROL.md", "state/ledger.json", "state/runs.json", "state/plan.json"}


def growth_model(relative: str) -> dict:
    if relative in ("memory/CHANGELOG.md", "memory/lessons.md", "memory/catalysts.md"):
        return {"mode": "cumulative text", "driver": "dated coach/scout/advisor entries; length varies",
                "per_run_growth_bytes": "missing", "protection": "lossless text chunks"}
    if relative.startswith("memory/cases/"):
        return {"mode": "case snapshot", "driver": "case text; no current Python case writer",
                "per_run_growth_bytes": "missing", "protection": "capped agent text I/O"}
    if relative in ("state/ledger.json", "state/runs.json"):
        return {"mode": "cumulative JSON snapshot", "driver": "closed trades or completed run records",
                "per_run_growth_bytes": "missing", "protection": "lossless JSON text chunks"}
    if relative.startswith("state/") and relative.endswith(".json"):
        return {"mode": "overwrite snapshot", "driver": "current rows, tickets, broker results or evidence",
                "per_run_growth_bytes": "missing", "protection": "lossless JSON text chunks"}
    if any(relative.startswith(f"logs/{kind}/") for kind in ("decisions", "fills", "equity")):
        return {"mode": "append-only daily segments", "driver": "serialized decision/fill/equity records",
                "per_run_growth_bytes": "missing", "protection": "pre-append byte check and same-day rollover"}
    if relative == "logs/index.json":
        return {"mode": "bounded overwrite", "driver": "one current-segment entry per journal kind",
                "per_run_growth_bytes": 0, "protection": "fixed-cardinality index"}
    if relative.startswith("dashboard/"):
        return {"mode": "overwrite report", "driver": "equity sessions and current/recent display rows",
                "per_run_growth_bytes": "missing", "protection": "JSON chunks; paginated capped HTML"}
    if relative.startswith("logs/"):
        return {"mode": "dated report overwrite", "driver": "trade-id evidence and analysis output",
                "per_run_growth_bytes": "missing", "protection": "lossless text/JSON chunks"}
    return {"mode": "fixed or manually authored", "driver": "no scheduled append writer",
            "per_run_growth_bytes": 0, "protection": "capped text I/O and startup size audit"}


def audit(root: Path, as_of: date, through: date) -> dict:
    if through < as_of:
        raise ValueError("through date precedes audit date")
    root = Path(root)
    files = []
    for directory in DIRECTORIES:
        files.extend(path for path in (root / directory).rglob("*") if path.is_file())
    spec = root / "docs" / "SPEC.md"
    if spec.is_file():
        files.append(spec)
    rows = []
    for path in sorted(files):
        relative = path.relative_to(root).as_posix()
        size = path.stat().st_size
        rows.append({"path": relative, "bytes": size, "kib": size / 1024,
                     "seeded": relative in SEED_FILES, "over_writer_cap": size > MEMORY_FILE_BYTES,
                     "at_hard_cap": size >= MEMORY_HARD_BYTES, **growth_model(relative)})
    changelog = next((row for row in rows if row["path"] == "memory/CHANGELOG.md"), None)
    return {"as_of": as_of.isoformat(), "through": through.isoformat(),
            "calendar_days_inclusive": (through - as_of).days + 1,
            "writer_cap_bytes": MEMORY_FILE_BYTES, "hard_cap_bytes": MEMORY_HARD_BYTES,
            "changelog_bytes": changelog["bytes"] if changelog else "missing",
            "files": rows, "total_current_bytes": sum(row["bytes"] for row in rows),
            "missing_paths": [relative for relative in (*DIRECTORIES, "memory/cases", "docs/SPEC.md")
                              if not (root / relative).exists()],
            "growth_note": "No per-run size observations exist; variable rates are missing, not forecasts. "
                           "Byte checks and lossless shards do not depend on a forecast or end date."}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--through", type=date.fromisoformat)
    parser.add_argument("--out", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--read-text", type=Path)
    mode.add_argument("--write-text", type=Path)
    mode.add_argument("--append-text", type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--freeze-state", type=Path)
    args = parser.parse_args(argv)
    if args.read_text:
        print(read_text(args.read_text), end="")
        return 0
    if args.write_text or args.append_text:
        if args.input is None:
            parser.error("--input is required for text writes")
        text = args.input.read_text(encoding="utf-8")
        if args.write_text:
            write_text(args.write_text, text)
        else:
            append_text(args.append_text, text)
        return 0
    if args.as_of is None or args.through is None:
        parser.error("--as-of and --through are required for an audit")
    report = audit(args.root, args.as_of, args.through)
    if args.out:
        write_json(args.out, report)
        print(json.dumps({"changelog_bytes": report["changelog_bytes"], "files": len(report["files"]),
                          "missing_paths": report["missing_paths"], "report": str(args.out)}))
    else:
        print(json.dumps(report, indent=2))
    oversized = [row["path"] for row in report["files"] if row["over_writer_cap"]]
    if args.check and oversized and args.freeze_state:
        from integrity_check import freeze
        freeze(args.freeze_state, {"ok": False, "error": "memory.file_capacity", "oversized": oversized})
        print("FROZEN memory.file_capacity: " + ", ".join(oversized))
        return 3
    return int(args.check and bool(oversized))


if __name__ == "__main__":
    raise SystemExit(main())
