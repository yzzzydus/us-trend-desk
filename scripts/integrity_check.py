"""Hash check for the desk code and config served to cloud sessions.

  build:  python scripts/integrity_check.py build --root . --source <git commit> --out manifest.json
  verify: python scripts/integrity_check.py verify --manifest manifest.json --root DIR --state-dir DIR/state

verify exit codes: 0 every covered file matches; 3 a file changed, is missing, was added, or the
manifest is unreadable. On 3 it writes FROZEN to state/CONTROL.md and the details to
state/integrity.json. Only a human clears FROZEN.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from desk_common import write_json, write_text

COVERED = ("scripts/*.py", "config/*.yaml")


def file_hashes(root: Path) -> dict[str, str]:
    out = {}
    for pattern in COVERED:
        for p in sorted(root.glob(pattern)):
            if p.is_file():
                out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def build(root: Path, source: str) -> dict:
    return {"source": source, "covered": list(COVERED), "files": file_hashes(root)}


def compare(manifest: dict, root: Path) -> dict[str, list[str]]:
    want, have = manifest["files"], file_hashes(root)
    return {
        "changed": sorted(k for k in want if k in have and have[k] != want[k]),
        "missing": sorted(k for k in want if k not in have),
        "extra": sorted(k for k in have if k not in want),
    }


def freeze(state_dir: Path, report: dict) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    write_text(state_dir / "CONTROL.md", "FROZEN\n")
    write_json(state_dir / "integrity.json", report)


def verify(manifest_path: Path, root: Path, state_dir: Path, log=print) -> int:
    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        diff = compare(manifest, root)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        report = {"ok": False, "checked_at": checked_at, "error": f"manifest unreadable: {exc}"}
        freeze(state_dir, report)
        log(f"FROZEN integrity.manifest: {report['error']}")
        return 3
    if any(diff.values()):
        report = {"ok": False, "checked_at": checked_at, "source": manifest.get("source"), **diff}
        freeze(state_dir, report)
        log("FROZEN integrity.hash_mismatch: "
            + "; ".join(f"{k} {', '.join(v)}" for k, v in diff.items() if v))
        return 3
    log(f"integrity ok: {len(manifest['files'])} files match {manifest.get('source')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--root", default=".")
    b.add_argument("--source", required=True)
    b.add_argument("--out", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--manifest", required=True)
    v.add_argument("--root", required=True)
    v.add_argument("--state-dir", required=True)
    args = p.parse_args(argv)
    if args.cmd == "build":
        Path(args.out).write_text(json.dumps(build(Path(args.root), args.source), indent=2), encoding="utf-8")
        return 0
    return verify(Path(args.manifest), Path(args.root), Path(args.state_dir))


if __name__ == "__main__":
    sys.exit(main())
