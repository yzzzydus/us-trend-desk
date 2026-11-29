"""Push the desk's persistent files to the Forward Memory Store.

  python scripts/sync_memory.py [--push|--check] [--root DIR] [--store memstore_...]

Every file under state/, logs/, memory/, dashboard/ and docs/ is compared by SHA-256 with
the store and created or updated only when it differs. Chunked files (name.parts/<sha>/NNN.txt
plus the small manifest) are ordinary files here, so they are mirrored the same way. Nothing
is ever deleted from the store.

The token comes from the environment only (FTSD_MEMORY_TOKEN, else QODER_PAT); it is never
printed, logged or written. The last result is recorded in state/sync_status.json so the next
run can rebuild the ledger when a push failed.

Exit: 0 all files match or were pushed; 3 at least one push failed; 4 no token.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from desk_common import ROOT, MissingData, read_json, write_json

API = "https://api.qoder.com/api/v1/forward/memory_stores"
DEFAULT_STORE = "memstore_PLACEHOLDER_STATE"
PARTS = ("state", "logs", "memory", "dashboard", "docs")
MAX_BYTES = 100 * 1024
RETRY_SLEEPS = (1, 3, 7)
STATUS_NAME = "sync_status.json"


def token_from_env() -> str | None:
    return os.environ.get("FTSD_MEMORY_TOKEN") or os.environ.get("QODER_PAT") or None


def store_from_env() -> str:
    return os.environ.get("FTSD_MEMORY_STORE") or DEFAULT_STORE


def root_from_env() -> Path:
    return Path(os.environ.get("FTSD_MEMORY_ROOT") or ROOT)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def local_files(root: Path) -> dict[str, bytes]:
    files = {}
    for part in PARTS:
        base = Path(root) / part
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.name.endswith(".tmp"):
                continue
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def _call(method: str, url: str, token: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw) if raw else {}


def remote_index(store: str, token: str) -> dict[str, dict]:
    """path -> {id, sha}, active entries only."""
    found, after = {}, None
    while True:
        url = f"{API}/{store}/memories?limit=100" + (f"&after_id={after}" if after else "")
        page = _call("GET", url, token)
        for item in page.get("data") or []:
            if item.get("status") == "archived":
                continue
            found[item["path"]] = {"id": item["id"], "sha": item.get("content_sha256")}
        if not page.get("has_more"):
            return found
        after = page.get("last_id")


def push_one(store: str, token: str, path: str, content: bytes, remote: dict | None) -> str:
    text = content.decode("utf-8")
    if len(content) > MAX_BYTES:
        raise MissingData(f"{path} exceeds the 100 KiB memory cap")
    body = {"path": path, "content": text}
    url = f"{API}/{store}/memories"
    if remote is not None:
        url = f"{API}/{store}/memories/{remote['id']}"
        body = {"content": text, "content_sha256": remote["sha"]}
    _call("POST", url, token, body)
    return "updated" if remote is not None else "created"


def push(root: Path, store: str, token: str, log=print) -> dict:
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        files = local_files(Path(root))
        remote = remote_index(store, token)
    except (OSError, MissingData, ValueError) as exc:
        return {"ok": False, "checked_at": checked_at, "store": store, "error": str(exc), "failed": []}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "checked_at": checked_at, "store": store,
                "error": f"HTTP {exc.code} listing {store}", "failed": []}
    except urllib.error.URLError as exc:
        return {"ok": False, "checked_at": checked_at, "store": store, "error": f"network: {exc.reason}",
                "failed": []}

    pushed, skipped, failed = [], 0, []
    for path, content in sorted(files.items()):
        want, have = digest(content), (remote.get(path) or {}).get("sha")
        if want == have:
            skipped += 1
            continue
        last_error = None
        for attempt in range(len(RETRY_SLEEPS) + 1):
            try:
                action = push_one(store, token, path, content, remote.get(path))
                pushed.append(f"{path} ({action})")
                last_error = None
                break
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code == 409 and path in remote:
                    try:
                        current = _call("GET", f"{API}/{store}/memories/{remote[path]['id']}", token)
                        remote[path]["sha"] = current.get("content_sha256")
                    except (urllib.error.URLError, ValueError):
                        pass
            except (urllib.error.URLError, OSError, MissingData, ValueError) as exc:
                last_error = str(exc)
            if attempt < len(RETRY_SLEEPS):
                time.sleep(RETRY_SLEEPS[attempt])
        if last_error is not None:
            failed.append(f"{path}: {last_error}")
    report = {"ok": not failed, "checked_at": checked_at, "store": store, "pushed": pushed,
              "skipped": skipped, "failed": failed}
    if failed:
        report["error"] = f"{len(failed)} file(s) not pushed"
    return report


def write_status(state_dir: Path, report: dict) -> None:
    try:
        write_json(Path(state_dir) / STATUS_NAME, report)
    except (OSError, MissingData, ValueError):
        pass


def last_failed(state_dir: Path) -> bool:
    try:
        status = read_json(Path(state_dir) / STATUS_NAME, default={})
    except (OSError, ValueError):
        return False
    return isinstance(status, dict) and status.get("ok") is False


def sync_from_env(state_dir: Path, log=print) -> dict:
    token = token_from_env()
    store = store_from_env()
    if not token:
        report = {"ok": False, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "store": store, "error": "no memory token in the environment", "failed": []}
    else:
        report = push(root_from_env(), store, token, log=log)
    write_status(state_dir, report)
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--push", action="store_true", help="push differences (default)")
    p.add_argument("--check", action="store_true", help="compare only, write nothing")
    p.add_argument("--root", default=None, help="memory root holding state/ logs/ memory/ dashboard/ docs/")
    p.add_argument("--store", default=None, help="memory store id (default from env or the desk store)")
    p.add_argument("--state-dir", default=None, help="where to record sync_status.json")
    args = p.parse_args(argv)
    token = token_from_env()
    if not token:
        print("missing: memory token (set FTSD_MEMORY_TOKEN or QODER_PAT)")
        return 4
    store = args.store or store_from_env()
    root = Path(args.root) if args.root else root_from_env()
    state_dir = Path(args.state_dir) if args.state_dir else root / "state"
    if args.check:
        try:
            files = local_files(root)
            remote = remote_index(store, token)
        except (OSError, ValueError) as exc:
            print(f"missing: {exc}")
            return 3
        except urllib.error.HTTPError as exc:
            print(f"missing: HTTP {exc.code} listing {store}")
            return 3
        pending = [path for path, data in files.items() if digest(data) != (remote.get(path) or {}).get("sha")]
        print(json.dumps({"store": store, "local": len(files), "remote": len(remote),
                          "pending": sorted(pending)}, indent=2))
        return 0
    if args.state_dir:
        report = push(root, store, token)
        write_status(state_dir, report)
    else:
        report = sync_from_env(state_dir)
    print(json.dumps({k: v for k, v in report.items() if k != "pushed"} |
                     {"pushed_count": len(report.get("pushed") or [])}, indent=2))
    return 0 if report["ok"] else 3


if __name__ == "__main__":
    sys.exit(main())
