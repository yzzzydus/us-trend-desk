#!/usr/bin/env bash
# Install the frozen desk into /data/workspace/ftsd and link persistent dirs to the memory store.
# Usage: bash bootstrap.sh [--seed]
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESK="${FTSD_DESK:-/data/workspace/ftsd}"
MEM="${FTSD_MEMORY_ROOT:-/data/.qoder/awareness}"
PY="$(command -v python3)"
SEED=0
[ "${1:-}" = "--seed" ] && SEED=1

if [ ! -d "$MEM" ] || [ ! -w "$MEM" ]; then
  echo "missing: ftsd-state memory store ($MEM not mounted or not writable)"
  exit 2
fi

mkdir -p "$DESK/data"
for d in scripts config evals data/market_data; do
  if [ -e "$DESK/$d" ]; then
    chmod -R u+w "$DESK/$d"
    rm -rf "${DESK:?}/$d"
  fi
  cp -R "$SKILL_DIR/payload/$d" "$DESK/$d"
done
chmod -R a-w "$DESK/scripts" "$DESK/config" "$DESK/data/market_data"

mkdir -p "$DESK/.venv/Scripts"
ln -sfn "$PY" "$DESK/.venv/Scripts/python.exe"

# Record whether the moomoo CLI exists in this image; never fails the bootstrap.
set +e
"$PY" - "$DESK/data/capabilities.json" <<'PY'
import json, shutil, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

path = shutil.which("moomoo")
if not path:
    local = Path.home() / ".moomoo" / "bin" / "moomoo"
    path = str(local) if local.is_file() else None
version = None
if path:
    try:
        done = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=15)
        lines = (done.stdout or done.stderr).strip().splitlines()
        version = lines[0].strip() if lines else None
    except (OSError, subprocess.SubprocessError):
        version = None
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump({"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "moomoo_cli": path or "missing", "moomoo_version": version or "missing"}, f)
PY
set -e

if [ "$SEED" = 1 ] && [ -d "$SKILL_DIR/payload/seed" ]; then
  (cd "$SKILL_DIR/payload/seed" && find . -type f) | while read -r f; do
    if [ ! -e "$MEM/$f" ]; then
      mkdir -p "$(dirname "$MEM/$f")"
      cp "$SKILL_DIR/payload/seed/$f" "$MEM/$f"
      echo "seeded ${f#./}"
    fi
  done
fi

for d in state logs memory dashboard; do
  mkdir -p "$MEM/$d"
  rm -rf "${DESK:?}/$d"
  ln -sfn "$MEM/$d" "$DESK/$d"
done
mkdir -p "$DESK/docs"
ln -sfn "$MEM/docs/SPEC.md" "$DESK/docs/SPEC.md"

set +e
"$PY" "$DESK/scripts/integrity_check.py" verify --manifest "$SKILL_DIR/manifest.json" \
  --root "$DESK" --state-dir "$MEM/state"
code=$?
set -e
if [ "$code" = 0 ]; then
  set +e
  "$PY" "$DESK/scripts/persistence_audit.py" --root "$MEM" \
    --as-of "$(date +%F)" --through "$(date +%F)" --check --freeze-state "$MEM/state" \
    --out "$DESK/data/persistence-audit.json"
  code=$?
  set -e
fi
status=ready
[ "$code" = 0 ] || status="FROZEN (integrity exit $code)"
echo "ftsd-runtime $(cat "$SKILL_DIR/payload/VERSION" 2>/dev/null || echo missing) $status at $DESK (memory $MEM)"
exit $code
