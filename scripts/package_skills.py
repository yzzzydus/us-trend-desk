"""Build and validate one upload zip per Cloud Agents skill.

  python scripts/package_skills.py --moomoo-src .qoder/tmp/moomoo-agent-hub
  python scripts/package_skills.py --validate dist/skills/risk-guard.zip

Writes dist/skills/<name>.zip plus dist/skills/index.json (sha256, sizes, source commit).
Refuses to build when scripts/, config/, evals/, skills/ or cloud/ have uncommitted changes, or
when any config value present at the strategy-freeze-v1 tag differs from the working tree.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import integrity_check  # noqa: E402

FREEZE_TAG = "strategy-freeze-v1"
DESK_SKILLS = ("market-data", "signal-engine", "risk-guard", "order-executor", "trade-journal",
               "post-mortem", "dashboard-report", "robustness-lab")
MOOMOO_COMMIT = "ec092d2b4c21868ae285f65d9b30f7adb44f860e"
MOOMOO_SKILLS = {
    "moomoo-quote": "skills/quote-trade-skills/moomoo-quote",
    "moomoo-sim-trading": "skills/quote-trade-skills/moomoo-sim-trading",
    "moomoo-news-search": "skills/search-skills/moomoo-news-search",
    "moomoo-stock-digest": "skills/search-skills/moomoo-stock-digest",
    "moomoo-comment-sentiment": "skills/search-skills/moomoo-comment-sentiment",
}
SEED = ("state/CONTROL.md", "state/ledger.json", "state/runs.json", "state/plan.json",
        "memory/CHANGELOG.md", "memory/catalysts.md", "memory/lessons.md", "docs/SPEC.md")
CLEAN_PATHS = ("scripts", "config", "evals", "skills", "cloud", "data/market_data", *SEED)

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
MAX_NAME, MAX_DESC = 64, 5120
MAX_BYTES = 50 * 1024 * 1024
MAX_MEMORY = 100 * 1024
BANNED = re.compile(r"(^|/)(\.env(\..*)?|.*\.pem|.*\.key|.*credentials.*\.json|__pycache__|.*\.pyc|\.git)(/|$)")
SECRETS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b(ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)\b(api[_-]?key|secret|access[_-]?token|refresh[_-]?token|password|passwd)\b\s*[:=]\s*['\"]?"
               r"[A-Za-z0-9/+_\-]{20,}"),
]
FIXED_TIME = (2026, 11, 17, 0, 0, 0)


def git(*args: str, cwd: Path = ROOT) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


# --- guards ----------------------------------------------------------------------------------

def dirty_paths() -> list[str]:
    out = git("status", "--porcelain", "--", *CLEAN_PATHS)
    return [line[3:] for line in out.splitlines() if line.strip()]


def frozen_value_drift(tag_doc, now_doc, path="") -> list[str]:
    """Every key present at the tag must hold the same value now (new keys are allowed)."""
    if isinstance(tag_doc, dict):
        if not isinstance(now_doc, dict):
            return [path or "<root>"]
        out = []
        for k, v in tag_doc.items():
            sub = f"{path}.{k}" if path else str(k)
            out += [sub] if k not in now_doc else frozen_value_drift(v, now_doc[k], sub)
        return out
    return [] if tag_doc == now_doc else [path]


def config_drift() -> list[str]:
    drift = []
    for name in ("strategy.yaml", "risk.yaml"):
        tag = yaml.safe_load(git("show", f"{FREEZE_TAG}:config/{name}"))
        now = yaml.safe_load((ROOT / "config" / name).read_text(encoding="utf-8"))
        drift += [f"{name}:{p}" for p in frozen_value_drift(tag, now)]
    return drift


# --- validation -------------------------------------------------------------------------------

def frontmatter(text: str) -> dict:
    if not text.startswith("---"):
        raise ValueError("SKILL.md has no frontmatter")
    end = text.find("\n---", 3)
    if end < 0:
        raise ValueError("SKILL.md frontmatter is not closed")
    doc = yaml.safe_load(text[3:end])
    if not isinstance(doc, dict):
        raise ValueError("SKILL.md frontmatter is not a mapping")
    return doc


def validate(zip_path: Path) -> dict:
    """Return {name, description_len, files, zip_bytes, uncompressed_bytes}; raise ValueError on any problem."""
    problems = []
    size = zip_path.stat().st_size
    with zipfile.ZipFile(zip_path) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        tops = {i.filename.split("/", 1)[0] for i in z.infolist()}
        if len(tops) != 1:
            raise ValueError(f"{zip_path.name}: expected one top-level directory, found {sorted(tops)}")
        top = tops.pop()
        try:
            meta = frontmatter(z.read(f"{top}/SKILL.md").decode("utf-8"))
        except KeyError:
            raise ValueError(f"{zip_path.name}: {top}/SKILL.md missing") from None
        name, desc = meta.get("name"), meta.get("description")
        if name != top:
            problems.append(f"frontmatter name {name!r} != directory {top!r}")
        if not isinstance(name, str) or not NAME_RE.match(name) or len(name) > MAX_NAME:
            problems.append(f"invalid name {name!r}")
        if not isinstance(desc, str) or not desc.strip() or len(desc) > MAX_DESC:
            problems.append("description missing or longer than 5120 characters")
        raw = sum(i.file_size for i in infos)
        if size > MAX_BYTES or raw > MAX_BYTES:
            problems.append(f"size {size}/{raw} bytes exceeds 50 MB")
        for i in infos:
            if BANNED.search(i.filename):
                problems.append(f"banned file {i.filename}")
            if i.filename.endswith((".md", ".py", ".sh", ".yaml", ".yml", ".json", ".txt", ".csv")):
                text = z.read(i).decode("utf-8", errors="replace")
                for rx in SECRETS:
                    if rx.search(text):
                        problems.append(f"possible secret in {i.filename} ({rx.pattern[:30]})")
            if f"/payload/seed/" in i.filename and i.file_size > MAX_MEMORY:
                problems.append(f"seed file {i.filename} exceeds 100 KiB")
    if problems:
        raise ValueError(f"{zip_path.name}: " + "; ".join(problems))
    return {"name": name, "description_len": len(desc), "files": len(infos), "zip_bytes": size,
            "uncompressed_bytes": raw}


# --- building ---------------------------------------------------------------------------------

def write_zip(src: Path, name: str, out: Path) -> None:
    files = sorted(p for p in src.rglob("*") if p.is_file() and not BANNED.search(p.relative_to(src).as_posix()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            rel = p.relative_to(src).as_posix()
            info = zipfile.ZipInfo(f"{name}/{rel}", FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if rel.endswith(".sh") else 0o644) << 16
            data = p.read_bytes()
            # core.autocrlf can check shell scripts out with CRLF, which bash on Linux rejects
            z.writestr(info, data.replace(b"\r\n", b"\n") if rel.endswith(".sh") else data)
    out.write_bytes(buf.getvalue())


def stage_runtime(dst: Path, commit: str) -> None:
    shutil.copytree(ROOT / "cloud" / "ftsd-runtime", dst)
    payload = dst / "payload"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    (payload / "scripts").mkdir(parents=True)
    for p in sorted((ROOT / "scripts").glob("*.py")):
        shutil.copy2(p, payload / "scripts" / p.name)
    (payload / "config").mkdir()
    for p in sorted((ROOT / "config").glob("*.yaml")):
        shutil.copy2(p, payload / "config" / p.name)
    shutil.copytree(ROOT / "evals", payload / "evals", ignore=ignore)
    shutil.copytree(ROOT / "data" / "market_data", payload / "data" / "market_data", ignore=ignore)
    for rel in SEED:
        target = payload / "seed" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, target)
    for d in ("logs", "dashboard"):
        (payload / "seed" / d).mkdir(parents=True, exist_ok=True)
        (payload / "seed" / d / ".keep").write_text("", encoding="utf-8")
    (payload / "VERSION").write_text(f"{FREEZE_TAG} commit {commit}\n", encoding="utf-8")
    manifest = integrity_check.build(payload, f"ftsd-runtime@{commit}")
    (dst / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def build(out_dir: Path, moomoo_src: Path | None, force: bool = False) -> list[dict]:
    if not force:
        dirty = dirty_paths()
        if dirty:
            raise SystemExit("refusing to package uncommitted changes: " + ", ".join(dirty))
    drift = config_drift()
    if drift:
        raise SystemExit(f"config differs from {FREEZE_TAG}: " + ", ".join(drift))
    commit = git("rev-parse", "HEAD").strip()
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.zip"):
        old.unlink()
    index = []
    with tempfile.TemporaryDirectory() as tmp:
        sources: list[tuple[str, Path, str]] = [(n, ROOT / "skills" / n, f"desk@{commit}") for n in DESK_SKILLS]
        runtime = Path(tmp) / "ftsd-runtime"
        stage_runtime(runtime, commit)
        sources.append(("ftsd-runtime", runtime, f"desk@{commit}"))
        if moomoo_src is not None:
            got = git("rev-parse", "HEAD", cwd=moomoo_src).strip()
            if got != MOOMOO_COMMIT:
                raise SystemExit(f"moomoo-agent-hub is at {got}, expected {MOOMOO_COMMIT}")
            sources += [(n, moomoo_src / rel, f"MoomooOpen/moomoo-agent-hub@{got}") for n, rel in MOOMOO_SKILLS.items()]
        for name, src, origin in sources:
            zip_path = out_dir / f"{name}.zip"
            write_zip(src, name, zip_path)
            info = validate(zip_path)
            info.update(source=origin, sha256=hashlib.sha256(zip_path.read_bytes()).hexdigest(), zip=zip_path.name)
            index.append(info)
    (out_dir / "index.json").write_text(json.dumps(index, indent=1) + "\n", encoding="utf-8")
    return index


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", default=str(ROOT / "dist" / "skills"))
    p.add_argument("--moomoo-src", default=None, help="checkout of MoomooOpen/moomoo-agent-hub at the pinned commit")
    p.add_argument("--validate", nargs="*", default=None, help="only validate these zips")
    args = p.parse_args(argv)
    if args.validate is not None:
        bad = 0
        for z in args.validate:
            try:
                print(json.dumps(validate(Path(z))))
            except ValueError as exc:
                bad += 1
                print(f"INVALID {exc}")
        return 1 if bad else 0
    index = build(Path(args.out), Path(args.moomoo_src) if args.moomoo_src else None)
    for i in index:
        print(f"{i['zip']:<34} {i['zip_bytes']:>10} bytes  {i['files']:>4} files  {i['sha256'][:12]}  {i['source']}")
    print(f"{len(index)} skill zips valid in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
