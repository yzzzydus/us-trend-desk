"""market-data skill: ingest raw Moomoo MCP JSON into a clean cache and flag stale quotes.

The Moomoo MCP is agent-only, so the agent saves raw tool output under
data/raw/<NY session date>/ (snapshot_<UTC>.json plus klines/<TICKER>.json) and this
script turns it into data/cache/quotes.json and data/cache/bars/<TICKER>.json.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from check_universe import norm_name
from desk_common import (
    DATA_DIR, STATE_DIR, MissingData, parse_now, read_json, session_date, tickers_arg, utc_now, write_json,
)
from load_config import RISK_PATH, STRATEGY_PATH, load_config

CACHE_DIR = DATA_DIR / "cache"
BARS_CACHE_DIR = STATE_DIR / "market_data"
QUOTE_FIELDS = ("last_price", "open_price", "prev_close_price", "total_market_val", "volume", "sec_status")
# Moomoo quote_cur_kline rows use *_price names; the canonical bar uses the short name.
BAR_KEYS = {"open": ("open_price", "open"), "high": ("high_price", "high"),
            "low": ("low_price", "low"), "close": ("close_price", "close"), "volume": ("volume",)}
RAW_BAR_FIELDS = ("open_price", "high_price", "low_price", "close_price", "volume")
RATE_LIMIT_CODES = {-11}
RATE_LIMIT_PATTERNS = ("too many requests", "rate limit", "rate_limit", "ratelimit", "throttl",
                       "retry after", "http 429", "429")


def latest_snapshot(raw_dir: Path) -> Path:
    snaps = sorted(Path(raw_dir).glob("snapshot_*.json"))
    if not snaps:
        raise MissingData(f"no snapshot_*.json in {raw_dir}")
    return snaps[-1]


def parse_snapshot(doc: dict, tickers: list[str]) -> dict[str, dict]:
    if doc.get("ret_code") != 0:
        raise MissingData(f"snapshot ret_code {doc.get('ret_code')}: {doc.get('ret_msg')}")
    by_code = {item["code"]: item for item in doc["data"]["snapshot_list"]}
    quotes = {}
    for ticker in tickers:
        item = by_code.get(f"US.{ticker}")
        if item is None:
            continue
        quote = {k: item.get(k) for k in QUOTE_FIELDS}
        quote["name"] = item.get("name")
        quote["update_time_ms"] = item.get("update_time")
        quotes[ticker] = quote
    return quotes


def bar_values(raw: dict) -> dict:
    """Map one Moomoo kline row to the canonical OHLCV fields; a missing price is MissingData."""
    values = {}
    for target, keys in BAR_KEYS.items():
        key = next((k for k in keys if k in raw), None)
        if key is None:
            raise MissingData(f"kline {raw.get('date')} has no {target}")
        value = raw[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise MissingData(f"kline {raw.get('date')} has a non-numeric {key}")
        values[target] = float(value)
    return values


def assert_raw_kline_reply(doc: dict) -> None:
    """Reject a saved bar reply that was rewritten instead of stored exactly as the tool returned it.

    A verbatim Moomoo row carries *_price fields; normalised aliases (open/high/low/close)
    only appear when something edited the payload before saving.
    """
    if not isinstance(doc, dict) or doc.get("ret_code") != 0:
        raise MissingData("missing: successful raw kline reply")
    rows = (doc.get("data") or {}).get("kline_list")
    if not isinstance(rows, list) or not rows:
        raise MissingData("missing: raw kline rows")
    for row in rows:
        if not isinstance(row, dict):
            raise MissingData("refused: saved raw kline reply has a non-object row")
        aliases = [k for k in ("open", "high", "low", "close") if k in row]
        if aliases:
            raise MissingData("refused: saved raw kline reply was modified (alias keys "
                              f"{', '.join(aliases)}); save the tool reply unchanged")
        missing = [k for k in RAW_BAR_FIELDS
                   if not isinstance(row.get(k), (int, float)) or isinstance(row.get(k), bool)]
        if missing:
            raise MissingData(f"refused: saved raw kline reply lacks {', '.join(missing)}")


def parse_klines(doc: dict, expected_name: str | None) -> list[dict]:
    if doc.get("ret_code") != 0:
        raise MissingData(f"kline ret_code {doc.get('ret_code')}: {doc.get('ret_msg')}")
    raw = doc["data"]["kline_list"]
    if not raw:
        raise MissingData("empty kline_list")
    if expected_name is not None and norm_name(raw[0]["name"]) != norm_name(expected_name):
        raise MissingData(f"kline name {raw[0]['name']!r} does not match {expected_name!r}")
    bars = []
    for bar in raw:
        d = str(bar["date"])
        bars.append({"date": f"{d[:4]}-{d[4:6]}-{d[6:]}", **bar_values(bar)})
    dates = [b["date"] for b in bars]
    if dates != sorted(set(dates)):
        raise MissingData("bar dates not strictly increasing")
    return bars


def completed_bars(bars: list[dict], today: date) -> list[dict]:
    """Drop the bar for the current (unfinished) session and anything after it."""
    cutoff = today.isoformat()
    return [b for b in bars if b["date"] < cutoff]


def settled_bars(bars: list[dict], today: date) -> list[dict]:
    """Refuse to store a series with a forming bar: unique, strictly increasing and before `today`."""
    if not isinstance(bars, list) or not bars:
        raise MissingData("refused: no settled bars to store")
    dates = []
    for bar in bars:
        if not isinstance(bar, dict) or not isinstance(bar.get("date"), str):
            raise MissingData("refused: malformed bar row")
        for key in ("open", "high", "low", "close", "volume"):
            value = bar.get(key)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise MissingData(f"refused: bar {bar['date']} has no numeric {key}")
        dates.append(bar["date"])
    if dates != sorted(set(dates)):
        raise MissingData("refused: bar dates not strictly increasing")
    if dates[-1] >= today.isoformat():
        raise MissingData(f"refused: bar {dates[-1]} is not settled (session {today.isoformat()})")
    return bars


def quote_ages(quotes: dict[str, dict], tickers: list[str], now: datetime, max_age_min: float) -> dict[str, dict]:
    out = {}
    for ticker in tickers:
        stamp = (quotes.get(ticker) or {}).get("update_time_ms")
        if not isinstance(stamp, (int, float)):
            out[ticker] = {"age_min": None, "stale": True}
            continue
        quoted = datetime.fromtimestamp(stamp / 1000, timezone.utc)
        age = (now - quoted).total_seconds() / 60
        out[ticker] = {"age_min": round(age, 3), "stale": age > max_age_min}
    return out


def _error_text(doc: dict) -> str:
    error = doc.get("error")
    if isinstance(error, dict):
        error = " ".join(str(error.get(k) or "") for k in ("code", "message", "type"))
    parts = [doc.get("ret_msg"), doc.get("message"), error]
    return " ".join(str(p) for p in parts if p).lower()


def classify_mcp_error(doc: dict) -> str:
    """Return ok, rate_limited or error for one saved Moomoo MCP response."""
    if not isinstance(doc, dict):
        return "error"
    if doc.get("ret_code") == 0 and not doc.get("error"):
        return "ok"
    if doc.get("ret_code") in RATE_LIMIT_CODES:
        return "rate_limited"
    text = _error_text(doc)
    return "rate_limited" if any(p in text for p in RATE_LIMIT_PATTERNS) else "error"


def retry_after_seconds(doc: dict) -> float | None:
    """The server's Retry-After hint, when present. The configured backoff stays authoritative."""
    for key in ("retry_after", "retry_after_seconds"):
        value = doc.get(key)
        if isinstance(value, (int, float)) and value >= 0:
            return float(value)
    match = re.search(r"retry after\s+(\d+(?:\.\d+)?)\s*s", _error_text(doc))
    return float(match.group(1)) if match else None


def retry_plan(doc: dict, config, attempt: int) -> dict:
    """One retry decision. Only a rate-limited call is retried; other errors are final at once."""
    retry = config.strategy["data"]["retry"]
    classification = classify_mcp_error(doc)
    delay = None
    if classification == "rate_limited" and attempt < retry["max_attempts"]:
        delays = retry["backoff_seconds"]
        delay = delays[min(attempt - 1, len(delays) - 1)]
    return {"classification": classification, "attempt": attempt, "max_attempts": retry["max_attempts"],
            "retry": delay is not None, "delay_seconds": delay,
            "server_hint_seconds": retry_after_seconds(doc)}


def read_error_log(path: Path) -> list[dict]:
    records = []
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        raise MissingData(f"error log missing: {path}") from None
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise MissingData(f"error log line {number} is not JSON: {exc}") from None
        if not isinstance(record, dict) or not record.get("key"):
            raise MissingData(f"error log line {number} has no key")
        records.append(record)
    return records


def final_failures(records: list[dict]) -> int:
    """Count keys whose last recorded attempt failed. Retried-then-successful calls do not count."""
    last: dict[str, bool] = {}
    for record in records:
        last[str(record["key"])] = bool(record.get("ok"))
    return sum(1 for ok in last.values() if not ok)


def bars_cache_file(cache_dir: Path, ticker: str) -> Path:
    return Path(cache_dir) / "bars" / f"{ticker}.json"


def load_cached_bars(cache_dir: Path, ticker: str, today: date, expected_name: str | None) -> list[dict] | None:
    """Return bars cached for this NY session date, or None when absent/stale. Corrupt is MissingData."""
    path = bars_cache_file(cache_dir, ticker)
    try:
        doc = read_json(path)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        raise MissingData(f"bars cache unreadable: {exc}") from None
    try:
        if doc.get("session_date") != today.isoformat():
            return None
        bars = doc["bars"]
        if not isinstance(bars, list) or not bars:
            raise ValueError("empty bars")
        cached_name = doc.get("name")
        if expected_name is not None and (cached_name is None or norm_name(cached_name) != norm_name(expected_name)):
            raise ValueError(f"name {cached_name!r} does not match {expected_name!r}")
        dates = [b["date"] for b in bars]
        if dates != sorted(set(dates)) or any(d >= today.isoformat() for d in dates):
            raise ValueError("bar dates not strictly increasing before the session date")
        for bar in bars:
            for key in ("open", "high", "low", "close", "volume"):
                if not isinstance(bar[key], (int, float)) or isinstance(bar[key], bool):
                    raise ValueError(f"bar {bar['date']} has no numeric {key}")
        return bars
    except (KeyError, TypeError, ValueError) as exc:
        raise MissingData(f"bars cache corrupt: {exc}") from None


def write_bars_cache(cache_dir: Path, market: dict, today: date) -> None:
    """Persist completed daily bars for reuse by later runs on the same NY session date."""
    names = market.get("names") or {t: (q or {}).get("name") for t, q in market["quotes"].items()}
    checked = {ticker: settled_bars(bars, today) for ticker, bars in market["bars"].items()}
    written = []
    for ticker, bars in checked.items():
        write_json(bars_cache_file(cache_dir, ticker),
                   {"session_date": today.isoformat(), "name": names.get(ticker), "bars": bars})
        written.append(ticker)
    write_json(Path(cache_dir) / "bars_meta.json",
               {"session_date": today.isoformat(), "snapshot": market["snapshot"],
                "created_at": utc_now().isoformat(timespec="seconds"), "tickers": sorted(written)})


def cache_status(cache_dir: Path, tickers: list[str], today: date) -> dict:
    try:
        meta = read_json(Path(cache_dir) / "bars_meta.json", default={})
    except (json.JSONDecodeError, ValueError, OSError, MissingData):
        meta = {}
    cached, missing = [], []
    for ticker in tickers:
        try:
            bars = load_cached_bars(cache_dir, ticker, today, None)
        except MissingData:
            bars = None
        (cached if bars else missing).append(ticker)
    return {"session_date": today.isoformat(), "cache_session_date": meta.get("session_date"),
            "cache_valid_for_session": meta.get("session_date") == today.isoformat(),
            "cached": cached, "missing": missing}


def ingest(raw_dir: Path, tickers: list[str], today: date, bars_cache_dir: Path | None = None) -> dict:
    """Load the latest snapshot and per-ticker klines. Missing items are listed, not invented.

    Completed daily bars are reused from bars_cache_dir when it holds this NY session date;
    otherwise the raw kline file is required.
    """
    raw_dir = Path(raw_dir)
    snap_path = latest_snapshot(raw_dir)
    quotes = parse_snapshot(read_json(snap_path), tickers)
    names = {t: (quotes.get(t) or {}).get("name") for t in tickers}
    bars, missing, from_cache = {}, [], []
    for ticker in tickers:
        path = raw_dir / "klines" / f"{ticker}.json"
        if ticker not in quotes:
            missing.append(f"{ticker}: quote missing")
        cache_error = None
        if bars_cache_dir is not None:
            try:
                cached = load_cached_bars(bars_cache_dir, ticker, today, names[ticker])
            except MissingData as exc:
                cached, cache_error = None, exc
            if cached is not None:
                bars[ticker] = cached
                from_cache.append(ticker)
                continue
        if not path.exists():
            missing.append(f"{ticker}: klines missing" + (f" ({cache_error})" if cache_error else ""))
            continue
        try:
            series = parse_klines(read_json(path), names[ticker])
        except MissingData as exc:
            missing.append(f"{ticker}: {exc}")
            continue
        bars[ticker] = completed_bars(series, today)
    return {"snapshot": snap_path.name, "quotes": quotes, "bars": bars, "names": names,
            "cached": from_cache, "missing": missing}


def write_cache(market: dict, cache_dir: Path = CACHE_DIR, *, today: date) -> None:
    checked = {ticker: settled_bars(bars, today) for ticker, bars in market["bars"].items()}
    write_json(cache_dir / "quotes.json", {"snapshot": market["snapshot"], "quotes": market["quotes"]})
    for ticker, series in checked.items():
        write_json(cache_dir / "bars" / f"{ticker}.json", series)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--tickers", default=None, help="comma list; default = universe")
    p.add_argument("--raw-dir", default=None, help="default data/raw/<NY session date>")
    p.add_argument("--cache-dir", default=str(CACHE_DIR))
    p.add_argument("--bars-cache-dir", default=str(BARS_CACHE_DIR), help="store-backed daily bars")
    p.add_argument("--now", default=None)
    p.add_argument("--no-write", action="store_true")
    p.add_argument("--cache-status", action="store_true", help="show store-bar coverage for the session")
    p.add_argument("--retry-plan", action="store_true", help="classify one saved MCP error")
    p.add_argument("--error-json", default=None, help="with --retry-plan: saved MCP error response")
    p.add_argument("--attempt", type=int, default=1, help="with --retry-plan: 1-based attempt number")
    p.add_argument("--final-errors", action="store_true", help="count final MCP failures from a JSONL log")
    p.add_argument("--error-log", default=None, help="with --final-errors: JSONL log path")
    args = p.parse_args(argv)

    config = load_config(args.strategy, args.risk)
    now = parse_now(args.now)
    today = session_date(now, config.strategy)
    tickers = tickers_arg(args.tickers, config.strategy)
    bars_cache_dir = Path(args.bars_cache_dir)

    if args.cache_status:
        print(json.dumps(cache_status(bars_cache_dir, tickers, today), indent=2))
        return 0
    if args.final_errors:
        if not args.error_log:
            print("missing: --error-log is required with --final-errors")
            return 1
        try:
            records = read_error_log(Path(args.error_log))
        except MissingData as exc:
            print(f"missing: {exc}")
            return 1
        print(json.dumps({"final_failures": final_failures(records)}, indent=2))
        return 0
    if args.retry_plan:
        if not args.error_json:
            print("missing: --error-json is required with --retry-plan")
            return 1
        try:
            doc = read_json(Path(args.error_json))
        except (FileNotFoundError, ValueError) as exc:
            print(f"missing: cannot read {args.error_json}: {exc}")
            return 1
        print(json.dumps(retry_plan(doc, config, args.attempt), indent=2))
        return 0

    raw_dir = Path(args.raw_dir) if args.raw_dir else DATA_DIR / "raw" / today.isoformat()
    try:
        market = ingest(raw_dir, tickers, today, bars_cache_dir=bars_cache_dir)
    except MissingData as exc:
        print(f"missing: {exc}")
        return 1
    ages = quote_ages(market["quotes"], tickers, now, config.strategy["data"]["max_quote_age_min"])
    if not args.no_write:
        write_cache(market, Path(args.cache_dir), today=today)
        write_bars_cache(bars_cache_dir, market, today)
    stale = [t for t, a in ages.items() if a["stale"]]
    print(json.dumps({"snapshot": market["snapshot"], "tickers": len(tickers), "bars": len(market["bars"]),
                      "bars_cached": len(market["cached"]), "missing": market["missing"], "stale": stale},
                     indent=2))
    return 1 if market["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
