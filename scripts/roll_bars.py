"""Merge the latest daily bars into the session's raw kline files.

The local automation fetches only the last few bars per ticker (quote_cur_kline), saves those
responses under a scratch directory and runs this script to roll them onto the previous
session's raw klines. Every bar is copied verbatim from a saved Moomoo response: nothing is
interpolated, and a date that appears twice with different values is an error, not a merge.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from check_universe import norm_name
from market_data import BAR_KEYS

FIELDS = ("open", "high", "low", "close", "volume")


def _values(bar: dict, label: str) -> dict:
    out = {}
    for target, keys in BAR_KEYS.items():
        key = next((k for k in keys if k in bar), None)
        if key is None:
            raise ValueError(f"{label}: bar {bar.get('date')} has no {target}")
        out[target] = float(bar[key])
    return out


def _bars(doc: dict, label: str) -> tuple[str, list[dict]]:
    if doc.get("ret_code") != 0:
        raise ValueError(f"{label}: ret_code {doc.get('ret_code')}: {doc.get('ret_msg')}")
    raw = doc["data"]["kline_list"]
    if not raw:
        raise ValueError(f"{label}: empty kline_list")
    name = raw[0].get("name")
    if not name:
        raise ValueError(f"{label}: first bar has no name")
    return name, raw


def merge_docs(prev: dict, new: dict, session_date: str | None = None) -> tuple[str, list[dict]]:
    """Merge by date; with session_date, bars for that session or later (still forming) are dropped."""
    prev_name, prev_bars = _bars(prev, "prev")
    new_name, new_bars = _bars(new, "new")
    if norm_name(prev_name) != norm_name(new_name):
        raise ValueError(f"name mismatch: prev {prev_name!r}, new {new_name!r}")
    by_date: dict[str, dict] = {}
    for bar in prev_bars:
        by_date[str(bar["date"])] = _values(bar, "prev")
    cutoff = session_date.replace("-", "") if session_date else None
    for bar in new_bars:
        key = str(bar["date"])
        if cutoff is not None and key >= cutoff:
            continue
        values = _values(bar, "new")
        if key in by_date and by_date[key] != values:
            raise ValueError(f"conflict: bar {key} differs between prev and new")
        by_date[key] = values
    dates = sorted(by_date)
    return prev_name, [{"date": d, **by_date[d]} for d in dates]


def raw_doc(name: str, bars: list[dict], keep: int) -> dict:
    kept = bars[-keep:]
    return {
        "ret_code": 0,
        "ret_msg": "success",
        "data": {
            "name": name,
            "kline_list": [{"date": int(b["date"]), "name": name,
                            **{k: b[k] for k in FIELDS}} for b in kept],
        },
    }


def roll(prev_dir: Path, new_dir: Path, out_dir: Path, tickers: list[str], keep: int,
         session_date: str | None = None) -> dict:
    missing, errors, rows = [], [], []
    out_dir.mkdir(parents=True, exist_ok=True)
    for ticker in tickers:
        prev_path = prev_dir / f"{ticker}.json"
        new_path = new_dir / f"{ticker}.json"
        if not prev_path.is_file():
            missing.append(f"{ticker}: no previous klines")
            continue
        if not new_path.is_file():
            missing.append(f"{ticker}: no new bars")
            continue
        try:
            name, bars = merge_docs(json.loads(prev_path.read_text(encoding="utf-8")),
                                    json.loads(new_path.read_text(encoding="utf-8")), session_date)
        except ValueError as exc:
            errors.append(f"{ticker}: {exc}")
            continue
        (out_dir / f"{ticker}.json").write_text(
            json.dumps(raw_doc(name, bars, keep), indent=2) + "\n", encoding="utf-8")
        rows.append({"ticker": ticker, "bars": len(bars), "last": bars[-1]["date"] if bars else None})
    return {"written": rows, "missing": missing, "errors": errors}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--prev", required=True)
    p.add_argument("--new", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--tickers", default=None, help="comma-separated; default: every file in --prev")
    p.add_argument("--session-date", default=None,
                   help="NY session date YYYY-MM-DD; newer still-forming bars are dropped")
    p.add_argument("--keep", type=int, default=200)
    args = p.parse_args(argv)
    prev_dir = Path(args.prev)
    tickers = ([t.strip() for t in args.tickers.split(",") if t.strip()] if args.tickers
               else sorted(path.stem for path in prev_dir.glob("*.json")))
    report = roll(prev_dir, Path(args.new), Path(args.out), tickers, args.keep, args.session_date)
    print(json.dumps(report, indent=2))
    return 1 if report["missing"] or report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
