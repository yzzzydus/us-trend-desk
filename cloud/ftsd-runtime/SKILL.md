---
name: ftsd-runtime
description: Use first in every US Trend Desk session, before any other desk skill. Runs bootstrap.sh, which installs the frozen read-only scripts/ and config/ into /data/workspace/ftsd, links state/, logs/, memory/, dashboard/ and docs/SPEC.md to the ftsd-state memory store, checks the code against its sha256 manifest and sets CONTROL.md to FROZEN on any mismatch. Also carries the evals (scripts/run_evals.py).
---

# ftsd-runtime

Run once at the start of the session, then work from the desk root:

```bash
bash "<this skill's directory>/bootstrap.sh"
cd /data/workspace/ftsd
```

The environment's startup script normally runs it already; running it again is safe.
Every other desk skill calls `.venv/Scripts/python.exe scripts/...` from `/data/workspace/ftsd`;
the bootstrap points that path at the environment's `python3`.

## What it guarantees

- `scripts/` and `config/` are this skill's frozen copy (strategy-freeze-v1), read-only. Never edit,
  chmod or replace them. A change to the desk ships only as a new skill version that passed
  `scripts/run_evals.py`.
- `state/`, `logs/`, `memory/`, `dashboard/` and `docs/SPEC.md` are links into the mounted
  ftsd-state memory store (default `/data/.qoder/awareness`, override with `FTSD_MEMORY_ROOT`).
  Anything written there persists after the session ends; everything else is wiped.
- The integrity check compares every `scripts/*.py` and `config/*.yaml` with `manifest.json`.
  On a mismatch, a missing or extra file, or an unreadable manifest, it writes `FROZEN` to
  `state/CONTROL.md` and `state/integrity.json`, prints `FROZEN integrity...` and exits 3.
  Report that line in the run summary. Only a human clears FROZEN.
- `--seed` (first run only) copies the starting state into the memory store, never overwriting
  a file that already exists.
- After a successful hash check, startup audits every mounted persistent file. A file above
  the 96 KiB writer cap sets FROZEN and exits 3. Python journal writers rotate by NY date and
  bytes; other text/JSON uses desk_common capped I/O and hash-verified UTF-8 chunks. Never
  write persistent files directly. Agent-authored notes use persistence_audit.py --append-text
  or --write-text with --input pointing to a scratch UTF-8 file; --read-text reconstructs them.
  Keep exactly one shared read_write store; overlapping stores can shadow paths.

## Exit codes

0 ready; 2 the memory store is not mounted or not writable (report `missing: ftsd-state memory store`
and stop); 3 integrity FROZEN (no orders of any kind; continue only to report).

## Evals

`python3 scripts/run_evals.py --prepare CASE --work /tmp/eval/CASE`, then `--execute` and `--digest`
with the same arguments. Eval runs use frozen fixtures, place no orders and never touch the memory store.
