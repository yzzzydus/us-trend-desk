"""Shared helpers: paths, clocks, sessions, JSON I/O, config lookups."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
VALIDATION = os.environ.get("FTSD_VALIDATION", "")
if VALIDATION and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", VALIDATION):
    raise ValueError("invalid validation namespace")
RUNTIME_ROOT = ROOT / "data" / "validation" / VALIDATION if VALIDATION else ROOT
STATE_DIR = RUNTIME_ROOT / "state"
LOGS_DIR = RUNTIME_ROOT / "logs"
DATA_DIR = RUNTIME_ROOT / "data"
DASHBOARD_DIR = RUNTIME_ROOT / "dashboard"

SGT = ZoneInfo("Asia/Singapore")


class MissingData(RuntimeError):
    """A required quote, bar, fill or figure is unavailable: report `missing` and stop."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_now(text: str | None) -> datetime:
    if not text:
        return utc_now()
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("--now needs a timezone offset")
    return dt.astimezone(timezone.utc)


def market_tz(strategy: dict) -> ZoneInfo:
    return ZoneInfo(strategy["instruments"]["session_hours"]["tz"])


def session_date(now: datetime, strategy: dict) -> date:
    """The exchange-local date. us_mid and us_close fire after midnight in Singapore but
    still fall on the previous evening's New York date."""
    occurrence = os.environ.get("FTSD_SESSION_DATE")
    return date.fromisoformat(occurrence) if occurrence else now.astimezone(market_tz(strategy)).date()


def ts_sgt(now: datetime) -> str:
    return now.astimezone(SGT).isoformat(timespec="seconds")


def is_trading_day(day: date, strategy: dict) -> bool:
    return day.weekday() < 5 and day not in set(strategy["calendar"]["us_closed"])


def sessions_between(start: date, end: date, strategy: dict) -> int:
    """Trading sessions after `start` up to and including `end`."""
    if end <= start:
        return 0
    count = 0
    day = start + timedelta(days=1)
    while day <= end:
        if is_trading_day(day, strategy):
            count += 1
        day += timedelta(days=1)
    return count


def _hhmm(text: str) -> time:
    hours, minutes = text.split(":")
    return time(int(hours), int(minutes))


def session_bounds(day: date, strategy: dict) -> tuple[datetime, datetime]:
    hours = strategy["instruments"]["session_hours"]
    tz = market_tz(strategy)
    close_key = "half_day_close" if day in set(strategy["calendar"]["us_half_day"]) else "close"
    return (
        datetime.combine(day, _hhmm(hours["open"]), tz),
        datetime.combine(day, _hhmm(hours[close_key]), tz),
    )


def session_close(day: date, strategy: dict) -> datetime:
    """Scheduled close for one NY session, half-day aware."""
    return session_bounds(day, strategy)[1]


def in_regular_session(now: datetime, strategy: dict) -> bool:
    day = session_date(now, strategy)
    if not is_trading_day(day, strategy):
        return False
    start, end = session_bounds(day, strategy)
    return start <= now.astimezone(market_tz(strategy)) < end


def ticker_group(ticker: str, groups: dict[str, list[str]]) -> str | None:
    for name, members in groups.items():
        if ticker in members:
            return name
    return None


def parse_pct(text: str) -> float:
    match = re.fullmatch(r"\s*(-?[0-9.]+)\s*%\s*", text)
    if not match:
        raise ValueError(f"cannot parse percentage from {text!r}")
    return float(match.group(1))


MEMORY_FILE_BYTES = 96 * 1024
MEMORY_HARD_BYTES = 100 * 1024
CHUNK_KEY = "__ftsd_text_chunks_v1__"


def utf8_chunks(text: str, limit: int = MEMORY_FILE_BYTES) -> list[bytes]:
    raw = text.encode("utf-8")
    chunks, start = [], 0
    while start < len(raw):
        end = min(start + limit, len(raw))
        while end < len(raw) and raw[end] & 0xC0 == 0x80:
            end -= 1
        if end == start:
            raise MissingData("UTF-8 character exceeds file capacity")
        chunks.append(raw[start:end])
        start = end
    return chunks


def read_text(path: Path) -> str:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    if not text.startswith('{"' + CHUNK_KEY + '":'):
        return text
    try:
        pointer = json.loads(text)[CHUNK_KEY]
        digest, count = pointer["sha256"], pointer["count"]
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or type(count) is not int or count <= 0:
            raise ValueError("invalid chunk manifest")
        directory = path.parent / (path.name + ".parts") / digest
        raw = b"".join((directory / f"{i:06d}.txt").read_bytes() for i in range(count))
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("chunk hash mismatch")
        return raw.decode("utf-8")
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise MissingData(f"persistent chunks missing or corrupt: {path}") from exc


def write_text(path: Path, text: str) -> None:
    path = Path(path)
    if any(ord(c) < 32 and c not in "\n\r\t" or ord(c) == 127 for c in text):
        raise MissingData(f"non-text Memory Store content: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    if len(raw) > MEMORY_FILE_BYTES:
        digest = hashlib.sha256(raw).hexdigest()
        directory = path.parent / (path.name + ".parts") / digest
        directory.mkdir(parents=True, exist_ok=True)
        chunks = utf8_chunks(text)
        for i, chunk in enumerate(chunks):
            part = directory / f"{i:06d}.txt"
            if part.exists():
                if part.read_bytes() != chunk:
                    raise MissingData(f"persistent chunk hash collision or corruption: {part}")
            else:
                with part.open("xb") as f:
                    f.write(chunk)
        raw = (json.dumps({CHUNK_KEY: {"sha256": digest, "count": len(chunks)}}) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, path)


def append_text(path: Path, text: str) -> None:
    path = Path(path)
    prior = read_text(path) if path.exists() else ""
    write_text(path, prior + text)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(read_text(path))
    except FileNotFoundError:
        if default is None:
            raise
        return default


def write_json(path: Path, doc: Any) -> None:
    write_text(path, json.dumps(doc, indent=2, sort_keys=False, default=str) + "\n")


def tickers_arg(text: str | None, strategy: dict) -> list[str]:
    if not text:
        return list(strategy["universe"])
    tickers = [t.strip().upper() for t in text.split(",") if t.strip()]
    unknown = [t for t in tickers if t not in strategy["universe"]]
    if unknown:
        raise ValueError(f"tickers outside the universe: {unknown}")
    return tickers
