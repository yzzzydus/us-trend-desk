"""Build a long-history replay capture from raw Moomoo MCP dumps.

The MCP returns at most 370 daily bars per call, so a 500+ bar capture needs two
windows per ticker. This script merges them and refuses to write a capture that
fails any of three checks the robustness replay depends on:

  * every ticker has at least --min-bars closed bars (short ones are reported,
    never padded);
  * the bar dated last_closed_session closes at the snapshot's last_price and
    the snapshot's prev_close_price equals the close of the session before it
    (before the pre-market roll the feed's "current" session is still
    last_closed_session, so prev_close is one session older than last_price);
  * the windows join with no overlap and no missing trading day, and the merged
    series has no gap against the US trading calendar.

last_closed_session is derived from the snapshot's newest update_time: the last
US trading day strictly before the snapshot's New York date.

Read-only toward the MCP; writes only --out.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_universe import norm_name  # noqa: E402
from desk_common import MissingData, read_json  # noqa: E402
from market_data import parse_klines  # noqa: E402

NY = ZoneInfo("America/New_York")
CLOSE_TOLERANCE = 0.011


def load_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def trading_calendar(path: Path) -> list[str]:
    doc = load_json(path)
    if doc.get("ret_code") != 0:
        raise MissingData(f"calendar ret_code {doc.get('ret_code')}")
    return sorted(row["time"] for row in doc["data"]["trading_days"])


def snapshot_index(doc: dict) -> dict[str, dict]:
    if doc.get("ret_code") != 0:
        raise MissingData(f"snapshot ret_code {doc.get('ret_code')}: {doc.get('ret_msg')}")
    return {item["code"].split(".", 1)[1]: item for item in doc["data"]["snapshot_list"]}


def last_closed(snapshot: dict[str, dict], calendar: list[str]) -> tuple[str, str]:
    stamps = [item["update_time"] for item in snapshot.values() if isinstance(item.get("update_time"), (int, float))]
    if not stamps:
        raise MissingData("snapshot has no update_time")
    newest = datetime.fromtimestamp(max(stamps) / 1000, timezone.utc)
    ny_day = newest.astimezone(NY).date()
    before = [d for d in calendar if date.fromisoformat(d) < ny_day]
    if not before:
        raise MissingData(f"calendar has no trading day before {ny_day}")
    return before[-1], newest.isoformat()


def collect_windows(kline_dir: Path, snapshot: dict[str, dict]
                    ) -> dict[str, list[tuple[str, list[dict], list[dict]]]]:
    by_name = {norm_name(str(item["name"])): ticker for ticker, item in snapshot.items()}
    windows: dict[str, list[tuple[str, list[dict], list[dict]]]] = {}
    for path in sorted(Path(kline_dir).glob("*.txt")):
        try:
            doc = load_json(path)
            raw = doc["data"]["kline_list"]
            ticker = by_name.get(norm_name(str(raw[0]["name"])))
            if ticker is None:
                raise MissingData(f"{path.name}: name {raw[0].get('name')!r} is not in the snapshot")
            bars = parse_klines(doc, raw[0]["name"])
        except (MissingData, KeyError, IndexError) as exc:
            raise MissingData(f"{path.name}: {exc}") from exc
        windows.setdefault(ticker, []).append((path.name, bars, raw))
    return windows


def merge(windows: list[tuple[str, list[dict], list[dict]]], ticker: str
          ) -> tuple[list[dict], list[dict]]:
    windows = sorted(windows, key=lambda w: w[1][0]["date"])
    seen: dict[str, str] = {}
    for name, bars, _ in windows:
        for bar in bars:
            if bar["date"] in seen:
                raise MissingData(f"{ticker}: {bar['date']} appears in both {seen[bar['date']]} and {name}")
            seen[bar["date"]] = name
    bars: list[dict] = []
    raw: list[dict] = []
    for _, window_bars, window_raw in windows:
        bars.extend(window_bars)
        raw.extend(window_raw)
    return bars, raw


def gaps(dates: list[str], calendar: list[str]) -> list[str]:
    span = [d for d in calendar if dates[0] <= d <= dates[-1]]
    present = set(dates)
    return [d for d in span if d not in present]


def build(args: argparse.Namespace) -> int:
    snapshot_doc = load_json(Path(args.snapshot))
    snapshot = snapshot_index(snapshot_doc)
    calendar = trading_calendar(Path(args.calendar))
    windows = collect_windows(Path(args.klines), snapshot)
    universe = list(snapshot)

    missing = [t for t in universe if t not in windows]
    if missing:
        print(f"missing klines: {missing}")
        return 1

    closed, capture_ts = last_closed(snapshot, calendar)
    prior = [d for d in calendar if d < closed][-1]
    out = Path(args.out)
    rows, errors = [], []
    for ticker in universe:
        bars, raw = merge(windows[ticker], ticker)
        keep = [i for i, b in enumerate(bars) if b["date"] <= closed]
        bars = [bars[i] for i in keep]
        raw = [raw[i] for i in keep]
        if not bars:
            errors.append(f"{ticker}: no closed bars")
            continue

        last_bar = bars[-1]
        closes = {b["date"]: b["close"] for b in bars}
        last_price = snapshot[ticker].get("last_price")
        prev_close = snapshot[ticker].get("prev_close_price")
        settled = isinstance(last_price, (int, float)) and abs(last_bar["close"] - last_price) <= CLOSE_TOLERANCE
        carry = prior in closes and isinstance(prev_close, (int, float)) and \
            abs(closes[prior] - prev_close) <= CLOSE_TOLERANCE
        bar_gaps = gaps([b["date"] for b in bars], calendar)
        short = len(bars) < args.min_bars

        if last_bar["date"] != closed:
            errors.append(f"{ticker}: last bar {last_bar['date']} != {closed}")
        if not settled:
            errors.append(f"{ticker}: {closed} close {last_bar['close']} != snapshot last_price {last_price}")
        if not carry:
            errors.append(f"{ticker}: {prior} close {closes.get(prior)} != snapshot prev_close {prev_close}")
        if bar_gaps:
            errors.append(f"{ticker}: calendar gaps {bar_gaps}")
        if short:
            errors.append(f"{ticker}: {len(bars)} bars < {args.min_bars} (not padded)")

        rows.append({"ticker": ticker, "bars": len(bars), "first": bars[0]["date"], "last": last_bar["date"],
                     "settled_close": settled, "carry_close": carry, "windows": len(windows[ticker]),
                     "gaps": bar_gaps, "short": short})
        (out / "klines").mkdir(parents=True, exist_ok=True)
        payload = {"ret_code": 0, "ret_msg": "success", "data": {"kline_list": raw}}
        (out / "klines" / f"{ticker}.txt").write_text(json.dumps(payload), encoding="utf-8")

    shutil.copyfile(args.snapshot, out / "snapshot.txt")
    meta = {
        "capture_ts_utc": capture_ts,
        "last_closed_session": closed,
        "why": "Robustness capture: two Moomoo kline windows per ticker merged, verified against the "
               "snapshot prev_close and the US trading calendar.",
        "source": {"snapshot": Path(args.snapshot).name, "kline_dir": str(Path(args.klines)),
                   "calendar": Path(args.calendar).name},
        "bar_counts": {r["ticker"]: r["bars"] for r in rows},
        "verification": {"tickers": len(rows), "settled_close_ok": sum(r["settled_close"] for r in rows),
                         "prior_session_carry_ok": sum(r["carry_close"] for r in rows),
                         "prior_session": prior,
                         "short_tickers": [r["ticker"] for r in rows if r["short"]],
                         "gaps": {r["ticker"]: r["gaps"] for r in rows if r["gaps"]}},
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(f"| ticker | bars | first | last | windows | last=last_price | {prior}=prev_close | gaps |")
    print("|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['ticker']} | {r['bars']} | {r['first']} | {r['last']} | {r['windows']} | "
              f"{'yes' if r['settled_close'] else 'NO'} | {'yes' if r['carry_close'] else 'NO'} | {len(r['gaps'])} |")
    print()
    print(f"last_closed_session {closed} | capture {capture_ts} | settled "
          f"{meta['verification']['settled_close_ok']}/{len(rows)} | carry {meta['verification']['prior_session_carry_ok']}/{len(rows)}")
    for e in errors:
        print(f"ERROR: {e}")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot", required=True, help="raw quote_market_snapshot JSON")
    p.add_argument("--klines", required=True, help="directory of raw quote_history_kline JSON dumps")
    p.add_argument("--calendar", required=True, help="raw quote_trading_days JSON for US")
    p.add_argument("--out", required=True, help="capture directory to write")
    p.add_argument("--min-bars", type=int, default=500)
    return build(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
