"""Append-only daily decision, fill and equity journals with byte-limited segments."""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from desk_common import LOGS_DIR, MEMORY_FILE_BYTES, MissingData, read_json, write_json

DECISION_FIELDS = (
    "ts_sgt", "run", "ticker", "action", "technical_score", "components", "catalyst_score",
    "catalyst_reason", "catalyst_label", "catalyst_as_of", "sources", "regime", "shares", "price",
    "stop", "risk_usd", "fees_usd", "rule_fired", "skeptic_vote", "skeptic_reason", "approval_id",
    "order_id", "fill_price", "filled_qty", "trade_id", "config_version",
)
ACTIONS = {"ENTER", "EXIT", "SKIP", "REJECT", "RESIZE"}
FILL_FIELDS = ("ts_sgt", "session_date", "approval_id", "order_id", "trade_id", "ticker", "side",
               "ordered_qty", "filled_qty", "fill_price", "fee_usd", "pnl_usd", "stop", "exit_type", "test_fire")
EQUITY_FIELDS = ("ts_sgt", "session_date", "run", "equity", "cash", "source", "peak_equity", "dd_pct",
                 "risk_multiplier", "control_state")
KINDS = {"decisions": "jsonl", "fills": "csv", "equity": "csv"}
SEGMENT_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})(?:-(\d{6}))?\.(jsonl|csv)")


def decision_record(**values) -> dict:
    unknown = set(values) - set(DECISION_FIELDS)
    if unknown:
        raise ValueError(f"unknown decision fields: {sorted(unknown)}")
    if values.get("action") not in ACTIONS:
        raise ValueError(f"action must be one of {sorted(ACTIONS)}")
    return {k: values.get(k) for k in DECISION_FIELDS}


def _segment_key(path: Path) -> tuple[str, int]:
    match = SEGMENT_NAME.fullmatch(path.name)
    if not match:
        raise MissingData(f"invalid journal segment: {path}")
    try:
        day = date.fromisoformat(match[1]).isoformat()
    except ValueError as exc:
        raise MissingData(f"invalid journal date: {path}") from exc
    return day, int(match[2] or 0)


def journal_paths(logs_dir: Path, kind: str) -> list[Path]:
    return sorted((Path(logs_dir) / kind).glob(f"*.{KINDS[kind]}"), key=_segment_key)


def _day(row: dict, session: date | None = None) -> str:
    try:
        if session is not None:
            return date.fromisoformat(session.isoformat()).isoformat()
        if row.get("session_date"):
            return date.fromisoformat(str(row["session_date"])).isoformat()
        stamp = datetime.fromisoformat(str(row["ts_sgt"]))
        if stamp.tzinfo is None:
            raise ValueError("timestamp needs timezone")
        return stamp.date().isoformat()
    except (KeyError, TypeError, ValueError) as exc:
        raise MissingData("journal session date or timestamp") from exc


def _csv_bytes(fields: tuple[str, ...], row: dict | None = None) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="raise")
    if row is None:
        writer.writeheader()
    else:
        writer.writerow({k: row.get(k) for k in fields})
    return stream.getvalue().encode("utf-8")


def _check_header(path: Path, fields: tuple[str, ...]) -> None:
    if path.exists() and path.stat().st_size:
        with path.open(encoding="utf-8", newline="") as f:
            if next(csv.reader(f), None) != list(fields):
                raise MissingData(f"CSV header mismatch: {path}")


@contextmanager
def journal_lock(logs_dir: Path):
    logs_dir = Path(logs_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)
    with (logs_dir / ".journal.lock").open("a+b") as handle:
        if handle.seek(0, 2) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            lock = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            unlock = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            lock = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        try:
            lock()
        except OSError as exc:
            raise MissingData("journal writer already active") from exc
        try:
            yield
        finally:
            unlock()


def _append(logs_dir: Path, kind: str, prepared: list[tuple[str, bytes]],
            fields: tuple[str, ...] | None = None) -> None:
    if not prepared:
        return
    with journal_lock(logs_dir):
        _append_locked(logs_dir, kind, prepared, fields)


def _append_locked(logs_dir: Path, kind: str, prepared: list[tuple[str, bytes]],
                   fields: tuple[str, ...] | None) -> None:
    header = _csv_bytes(fields) if fields else b""
    if any(any(byte < 32 and byte not in (9, 10, 13) or byte == 127 for byte in payload)
           for _, payload in prepared):
        raise MissingData(f"non-text journal content: {kind}")
    if any(len(payload) + len(header) > MEMORY_FILE_BYTES for _, payload in prepared):
        raise MissingData(f"journal record exceeds segment capacity: {kind}")
    paths = journal_paths(logs_dir, kind)
    if fields:
        for path in paths:
            _check_header(path, fields)
    if not prepared:
        return
    logs_dir = Path(logs_dir)
    directory = logs_dir / kind
    directory.mkdir(parents=True, exist_ok=True)
    index_path = logs_dir / "index.json"
    index = read_json(index_path, default={"version": 1, "current": {}})
    for day, payload in prepared:
        existing = [path for path in paths if _segment_key(path)[0] == day]
        path = existing[-1] if existing else directory / f"{day}.{KINDS[kind]}"
        size = path.stat().st_size if path.exists() else 0
        if size + len(payload) + (len(header) if size == 0 else 0) > MEMORY_FILE_BYTES:
            sequence = _segment_key(path)[1] + 1
            if sequence > 999999:
                raise MissingData("journal segment sequence exhausted")
            path = directory / f"{day}-{sequence:06d}.{KINDS[kind]}"
            size = 0
        with path.open("ab") as f:
            if size == 0:
                f.write(header)
            f.write(payload)
        if path not in paths:
            paths.append(path)
            paths.sort(key=_segment_key)
        index["current"][kind] = {"path": path.relative_to(logs_dir).as_posix(),
                                   "bytes": path.stat().st_size}
    write_json(index_path, index)


def append_decisions(records: list[dict], logs_dir: Path = LOGS_DIR, *, session: date | None = None) -> None:
    prepared = [(_day(row, session), (json.dumps(decision_record(**row), default=str,
                                               ensure_ascii=False) + "\n").encode("utf-8")) for row in records]
    _append(logs_dir, "decisions", prepared)


def append_fills(rows: list[dict], logs_dir: Path = LOGS_DIR) -> None:
    prepared = [(_day(row), _csv_bytes(FILL_FIELDS, {"test_fire": False, **row})) for row in rows]
    _append(logs_dir, "fills", prepared, FILL_FIELDS)


def append_equity(row: dict, logs_dir: Path = LOGS_DIR) -> None:
    _append(logs_dir, "equity", [(_day(row), _csv_bytes(EQUITY_FIELDS, row))], EQUITY_FIELDS)


def read_decisions(logs_dir: Path = LOGS_DIR) -> list[dict]:
    records = []
    for path in journal_paths(logs_dir, "decisions"):
        with path.open(encoding="utf-8") as f:
            records.extend(json.loads(line) for line in f if line.strip())
    return records


def read_csv(path: Path) -> list[dict]:
    if not Path(path).exists():
        return []
    with Path(path).open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def read_fills(logs_dir: Path = LOGS_DIR) -> list[dict]:
    rows = []
    for path in journal_paths(logs_dir, "fills"):
        _check_header(path, FILL_FIELDS)
        rows.extend(read_csv(path))
    return rows


def read_equity(logs_dir: Path = LOGS_DIR) -> list[dict]:
    rows = []
    for path in journal_paths(logs_dir, "equity"):
        _check_header(path, EQUITY_FIELDS)
        rows.extend(read_csv(path))
    return rows


def journal_inventory(logs_dir: Path = LOGS_DIR) -> dict:
    paths = [path for kind in KINDS for path in journal_paths(logs_dir, kind)]
    return {"files": [{"path": path.relative_to(logs_dir).as_posix(), "bytes": path.stat().st_size}
                      for path in paths], "decisions": len(read_decisions(logs_dir)),
            "fills": len(read_fills(logs_dir)), "equity": len(read_equity(logs_dir))}


def competition_fills(strategy: dict, logs_dir: Path, today: date,
                      extra_fills: list[dict] | None = None) -> list[dict]:
    window = strategy["calendar"]["window"]
    rows = read_fills(logs_dir) + (extra_fills or [])
    result = []
    for row in rows:
        try:
            session = date.fromisoformat(row["session_date"])
            quantity = float(row["filled_qty"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MissingData("participation fill date or quantity") from exc
        if not math.isfinite(quantity):
            raise MissingData("participation fill quantity")
        if not window["start"] <= session <= min(today, window["end"]) or quantity <= 0:
            continue
        if row.get("test_fire") not in (True, False, "True", "False") or not row.get("ticker"):
            raise MissingData("participation fill ticker or test_fire classification")
        result.append({**row, "test_fire": row["test_fire"] in (True, "True")})
    return result


def distinct_tickers_traded(strategy: dict, logs_dir: Path, today: date,
                            extra_fills: list[dict] | None = None) -> list[str]:
    return sorted({row["ticker"] for row in competition_fills(strategy, logs_dir, today, extra_fills)
                   if not row["test_fire"]})


def participation_status(strategy: dict, logs_dir: Path, today: date, run: str,
                         extra_fills: list[dict] | None = None) -> dict:
    try:
        fills = competition_fills(strategy, logs_dir, today, extra_fills)
        tickers = distinct_tickers_traded(strategy, logs_dir, today, extra_fills)
        tests = [row for row in fills if row["test_fire"]]
        if any(not row.get("trade_id") for row in tests):
            raise MissingData("test-fire trade id")
        target = strategy["participation"]["min_distinct_tickers"]
        flag = (run == strategy["participation"]["check_run"]
                and today >= strategy["participation"]["check_date"] and len(tickers) < target)
        return {"session_date": today.isoformat(), "distinct_tickers": tickers, "count": len(tickers),
                "target": target, "warning": flag, "test_trade_count": len({r["trade_id"] for r in tests}),
                "test_trades": tests, "informational_only": True}
    except MissingData as exc:
        return {"session_date": today.isoformat(), "count": "missing", "reason": str(exc),
                "target": strategy["participation"]["min_distinct_tickers"], "warning": False,
                "test_trade_count": "missing", "test_trades": [], "informational_only": True}


def daily_closes(logs_dir: Path = LOGS_DIR) -> list[tuple[str, float]]:
    last: dict[str, float] = {}
    for row in read_equity(logs_dir):
        last[row["session_date"]] = float(row["equity"])
    return sorted(last.items())


def daily_returns_pct(closes: list[tuple[str, float]]) -> list[float]:
    vals = [v for _, v in closes]
    return [(b / a - 1) * 100 for a, b in zip(vals, vals[1:]) if a]
