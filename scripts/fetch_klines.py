"""Fetch daily K-lines through the moomoo CLI into the raw shape the MCP tools produce.

  python scripts/fetch_klines.py --raw-dir data/raw/<NY date> [--tickers NVDA,SPY] [--now ISO]

Writes data/raw/<NY date>/klines/<TICKER>.json so scripts/market_data.py ingests CLI bars
exactly like MCP bars, keeping the payloads out of the model context. The snapshot must
already be saved: ticker names come from it, and the name check stays intact.

Exit 0 every requested ticker was written; 3 the CLI is absent or a call failed (the agent
falls back to the Moomoo MCP for this run). CLI failures are not MCP errors; nothing here
feeds the integrity count.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from desk_common import DATA_DIR, MissingData, parse_now, read_json, session_date, tickers_arg, write_json
from load_config import RISK_PATH, STRATEGY_PATH, load_config
from market_data import latest_snapshot, parse_snapshot

CAPABILITIES = DATA_DIR / "capabilities.json"
NUM_BARS = 160
TIMEOUT = 30
PRICE_KEYS = {"open": ("open_price", "open"), "high": ("high_price", "high"),
              "low": ("low_price", "low"), "close": ("close_price", "close"), "volume": ("volume",)}


def capabilities(path: Path = CAPABILITIES) -> dict:
    try:
        doc = read_json(path)
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def cli_path(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    recorded = capabilities().get("moomoo_cli")
    if isinstance(recorded, str) and recorded != "missing" and Path(recorded).is_file():
        return recorded
    return shutil.which("moomoo")


def rows_of(doc) -> list[dict]:
    if isinstance(doc, list):
        return doc
    if isinstance(doc, dict) and doc.get("ret_code") not in (None, 0):
        raise MissingData(f"CLI ret_code {doc.get('ret_code')}: {doc.get('ret_msg')}")
    candidates = [doc] if isinstance(doc, dict) else []
    if isinstance(doc, dict) and isinstance(doc.get("data"), dict):
        candidates.append(doc["data"])
    for node in candidates:
        for key in ("kline_list", "items"):
            rows = node.get(key)
            if isinstance(rows, list):
                return rows
    raise MissingData("CLI kline JSON has no kline_list")


def _bar_date(value, tz: ZoneInfo) -> str:
    if isinstance(value, str):
        try:
            if len(value) == 8 and value.isdigit():
                return f"{value[:4]}-{value[4:6]}-{value[6:]}"
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (stamp.astimezone(tz) if stamp.tzinfo else stamp).date().isoformat()
        except ValueError as exc:
            raise MissingData(f"unreadable kline time {value!r}") from exc
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value >= 1e12:
            return datetime.fromtimestamp(value / 1000, tz).date().isoformat()
        if 1e7 <= value < 1e8:
            text = str(int(value))
            return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    raise MissingData(f"unreadable kline time {value!r}")


def normalise(rows: list[dict], name: str, tz: ZoneInfo) -> list[dict]:
    if not rows:
        raise MissingData("empty kline_list")
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise MissingData("kline row is not an object")
        stamp = row.get("time_key", row.get("time", row.get("date")))
        bar = {"name": name, "date": int(_bar_date(stamp, tz).replace("-", ""))}
        for target, keys in PRICE_KEYS.items():
            value = next((row[k] for k in keys if k in row), None)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise MissingData(f"kline {_bar_date(stamp, tz)} has no numeric {target}")
            bar[target] = float(value)
        out.append(bar)
    dates = [bar["date"] for bar in out]
    if dates != sorted(set(dates)):
        raise MissingData("bar dates not sorted")
    return out


def fetch_one(cli: str, ticker: str, name: str, tz: ZoneInfo, num: int = NUM_BARS) -> list[dict]:
    cmd = [cli, "history-kline", f"US.{ticker}", "--num", str(num), "--ktype", "2",
           "--autype", "1", "--format", "json"]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MissingData(f"CLI call failed: {exc}") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().replace("\n", " ")[:200]
        raise MissingData(f"CLI exit {done.returncode}: {detail}")
    try:
        doc = json.loads(done.stdout)
    except json.JSONDecodeError as exc:
        raise MissingData(f"CLI output is not JSON: {exc}") from exc
    return normalise(rows_of(doc), name, tz)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--tickers", default=None, help="comma list; default = universe")
    p.add_argument("--raw-dir", default=None, help="default data/raw/<NY session date>")
    p.add_argument("--now", default=None)
    p.add_argument("--cli", default=None, help="override the recorded moomoo path")
    p.add_argument("--num", type=int, default=NUM_BARS)
    args = p.parse_args(argv)

    config = load_config(args.strategy, args.risk)
    today = session_date(parse_now(args.now), config.strategy)
    tickers = tickers_arg(args.tickers, config.strategy)
    raw_dir = Path(args.raw_dir) if args.raw_dir else DATA_DIR / "raw" / today.isoformat()
    tz = ZoneInfo(config.strategy["instruments"]["session_hours"]["tz"])

    cli = cli_path(args.cli)
    if not cli:
        print("missing: moomoo CLI (use the Moomoo MCP tools instead)")
        return 3
    try:
        snap = latest_snapshot(raw_dir)
        names = {t: (q or {}).get("name") for t, q in parse_snapshot(read_json(snap), tickers).items()}
    except (MissingData, KeyError, TypeError) as exc:
        print(f"missing: snapshot required before CLI klines ({exc})")
        return 3

    written, failed = [], []
    for ticker in tickers:
        name = names.get(ticker)
        if not name:
            failed.append(f"{ticker}: no snapshot name")
            continue
        try:
            bars = fetch_one(cli, ticker, name, tz, args.num)
        except MissingData as exc:
            failed.append(f"{ticker}: {exc}")
            continue
        write_json(raw_dir / "klines" / f"{ticker}.json",
                   {"ret_code": 0, "data": {"kline_list": bars}})
        written.append(ticker)

    print(json.dumps({"session_date": today.isoformat(), "written": written, "failed": failed,
                      "bars": args.num, "source": "moomoo CLI"}, indent=2))
    return 3 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
