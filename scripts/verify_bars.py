"""verify-bars skill: re-request saved daily bars through the Moomoo MCP and compare.

The agent performs one read-only call per ticker and saves each reply verbatim; this script
plans those requests and compares the saved bars against the replies. Only tickers whose
saved data differs are rebuilt from the covered dates, then the session cache is refreshed.

  python scripts/verify_bars.py plan --date 2026-11-20 --start 2026-11-10 --replies <dir>
  python scripts/verify_bars.py check --date 2026-11-20 --replies <dir> [--rebuild] [--full]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date as Date
from pathlib import Path

import market_data
from desk_common import DATA_DIR, STATE_DIR, MissingData, read_json, tickers_arg, write_json
from load_config import RISK_PATH, STRATEGY_PATH, load_config

TOOL = "mcp__moomoo__quote_history_kline"
FIELDS = ("open", "high", "low", "close", "volume")
NUM_BARS = 30


def plan_requests(universe: list[str], date: str, start: str, replies_dir: Path,
                  num: int = NUM_BARS) -> dict:
    return {"date": date, "start": start, "tool": TOOL,
            "requests": [{"ticker": ticker, "tool": TOOL,
                          "arguments": {"symbol": f"US.{ticker}", "start": start, "end": date,
                                        "ktype": 2, "autype": 1, "num": num},
                          "save_to": str(Path(replies_dir) / f"{ticker}.json")}
                         for ticker in universe]}


def _bars(doc: dict) -> dict[str, dict]:
    return {bar["date"]: bar for bar in market_data.parse_klines(doc, None)}


def compare_ticker(ticker: str, saved_doc: dict, reply_doc: dict,
                   *, start: str | None = None) -> tuple[list[dict], list[str]]:
    """Per-date field differences plus saved dates the reply does not cover.

    Replies do not always echo a per-row symbol; only rows that carry one are checked.
    `start` bounds the reply window: saved history before it was never requested, so it is
    not reported as uncovered.
    """
    saved, reply = _bars(saved_doc), _bars(reply_doc)
    problems = []
    codes = {str(row["code"]) for row in reply_doc["data"]["kline_list"]
             if isinstance(row, dict) and row.get("code") is not None}
    if codes and codes != {f"US.{ticker}"}:
        problems.append({"date": None, "field": "symbol", "saved": f"US.{ticker}",
                         "reply": sorted(codes)})
    for day in sorted(saved):
        got = reply.get(day)
        if got is None:
            continue
        for field in FIELDS:
            if float(got[field]) != float(saved[day][field]):
                problems.append({"date": day, "field": field,
                                 "saved": saved[day][field], "reply": got[field]})
    gap = [day for day in sorted(saved) if (start is None or day >= start) and day not in reply]
    return problems, gap


def check(date: str, universe: list[str], raw_dir: Path, replies_dir: Path, *,
          full: bool = False, start: str | None = None) -> dict:
    matched, mismatched, missing_saved, missing_reply, uncovered = [], [], [], [], {}
    for ticker in universe:
        saved_path = Path(raw_dir) / "klines" / f"{ticker}.json"
        reply_path = Path(replies_dir) / f"{ticker}.json"
        if not saved_path.is_file():
            missing_saved.append(ticker)
            continue
        if not reply_path.is_file():
            missing_reply.append(ticker)
            continue
        saved_doc, reply_doc = read_json(saved_path), read_json(reply_path)
        problems, gap = compare_ticker(ticker, saved_doc, reply_doc, start=start)
        if full and gap:
            problems.extend({"date": day, "field": "uncovered"} for day in gap)
        elif gap:
            uncovered[ticker] = {"count": len(gap), "earliest": gap[0], "latest": gap[-1]}
        if problems:
            mismatched.append({"ticker": ticker, "problems": problems})
        else:
            matched.append(ticker)
    return {"date": date, "universe": len(universe),
            "matched": matched, "mismatched": mismatched, "missing_saved": missing_saved,
            "missing_reply": missing_reply, "uncovered": uncovered}


def rebuild(raw_dir: Path, tickers: list[str], replies_dir: Path) -> tuple[list[str], list[str]]:
    """Patch the mismatched dates into the saved series; older rows are kept untouched."""
    rebuilt, refused = [], []
    for ticker in tickers:
        saved_path = Path(raw_dir) / "klines" / f"{ticker}.json"
        reply_path = Path(replies_dir) / f"{ticker}.json"
        saved_doc, reply_doc = read_json(saved_path), read_json(reply_path)
        reply_by_date = {int(row["date"]): row for row in reply_doc["data"]["kline_list"]
                         if isinstance(row, dict) and "date" in row}
        rows = saved_doc["data"]["kline_list"]
        if not any(int(row["date"]) in reply_by_date for row in rows):
            refused.append(ticker)
            continue
        merged = [reply_by_date.get(int(row["date"]), row) for row in rows]
        write_json(saved_path, {**saved_doc, "data": {**saved_doc["data"], "kline_list": merged}})
        rebuilt.append(ticker)
    return rebuilt, refused


def refresh_cache(date: str, universe: list[str], raw_dir: Path) -> dict:
    day = Date.fromisoformat(date)
    market = market_data.ingest(Path(raw_dir), universe, day, None)
    if market["missing"]:
        raise MissingData(f"cache not refreshed: {', '.join(market['missing'])}")
    market_data.write_cache(market, today=day)
    market_data.write_bars_cache(STATE_DIR / "market_data", market, day)
    return {"bars": len(market["bars"]), "cache": str(STATE_DIR / "market_data")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "check"))
    parser.add_argument("--date", required=True, help="NY session date, e.g. 2026-11-20")
    parser.add_argument("--start", default=None, help="first bar date for plan; with check, the reply window")
    parser.add_argument("--replies", required=True, help="directory of verbatim per-ticker replies")
    parser.add_argument("--requests", default=None, help="with plan: write the request list here")
    parser.add_argument("--num", type=int, default=NUM_BARS, help="with plan: bars requested per ticker")
    parser.add_argument("--tickers", default=None, help="restrict comparisons; default = full universe")
    parser.add_argument("--raw-dir", default=None, help="default data/raw/<date>")
    parser.add_argument("--rebuild", action="store_true", help="with check: rebuild mismatched tickers")
    parser.add_argument("--full", action="store_true", help="with check: uncovered dates count as mismatches")
    parser.add_argument("--json", default=None, help="with check: write the summary here")
    parser.add_argument("--strategy", default=str(STRATEGY_PATH))
    parser.add_argument("--risk", default=str(RISK_PATH))
    args = parser.parse_args(argv)

    config = load_config(args.strategy, args.risk)
    full_universe = list(config.strategy["universe"])
    universe = tickers_arg(args.tickers, config.strategy)
    replies = Path(args.replies)
    raw_dir = Path(args.raw_dir) if args.raw_dir else DATA_DIR / "raw" / args.date

    if args.command == "plan":
        if not args.start:
            print("missing: --start is required with plan")
            return 1
        replies.mkdir(parents=True, exist_ok=True)
        plan = plan_requests(universe, args.date, args.start, replies, args.num)
        if args.requests:
            write_json(Path(args.requests), plan)
        print(json.dumps({"requests": len(plan["requests"]), "replies": str(replies),
                          "requests_file": args.requests}))
        return 0

    try:
        summary = check(args.date, universe, raw_dir, replies, full=args.full, start=args.start)
        rebuilt, refused = ([], [])
        if args.rebuild and summary["mismatched"]:
            rebuilt, refused = rebuild(raw_dir, [m["ticker"] for m in summary["mismatched"]], replies)
            summary["rebuilt"], summary["rebuild_refused"] = rebuilt, refused
            if rebuilt:
                try:
                    summary["cache"] = refresh_cache(args.date, full_universe, raw_dir)
                except MissingData as exc:
                    summary["cache_error"] = str(exc)
    except MissingData as exc:
        print(f"missing: {exc}")
        return 1
    if args.json:
        write_json(Path(args.json), summary)
    print(json.dumps(summary, indent=2))
    clean = not (summary["mismatched"] or summary["missing_saved"] or summary["missing_reply"])
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
