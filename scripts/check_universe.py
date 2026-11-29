"""P1C universe check (read-only, market data only, no orders).

Validates every ticker in config/strategy.yaml against the saved moomoo
snapshot and daily K-lines:

  * symbol format US.<TICKER>
  * snapshot price above the T&C minimum (parsed from config/risk.yaml)
  * market cap above the T&C minimum (parsed from config/risk.yaml)
  * at least --min-bars daily bars loaded

Also reports the US quote-age brackets from the saved delay readings.
Exit code 0 only if every ticker passes every check.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

SYMBOL_RE = re.compile(r"^US\.[A-Z][A-Z0-9]{0,4}$")


def load_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def parse_thresholds(risk: dict) -> tuple[float, float]:
    """Price and market-cap floors, taken from risk.yaml competition_rules."""
    text = str(risk["competition_rules"]["instruments"])
    price = re.search(r"price\s*>=\s*([0-9.]+)\s*USD", text)
    mcap = re.search(r"market cap\s*>=\s*([0-9.]+)M\s*USD", text)
    if not price or not mcap:
        raise ValueError(f"cannot parse thresholds from competition_rules.instruments: {text!r}")
    return float(price.group(1)), float(mcap.group(1)) * 1_000_000


def norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def symbol_ok(ticker: str) -> bool:
    return bool(SYMBOL_RE.match(f"US.{ticker}"))


def pick_klines(docs: list[tuple[str, dict]]) -> dict[str, tuple[str, list[dict]]]:
    """Map normalised instrument name -> (file, bars) keeping the longest series."""
    best: dict[str, tuple[str, list[dict]]] = {}
    for path, doc in docs:
        bars = (doc.get("data") or {}).get("kline_list") or []
        if not bars or not bars[0].get("name"):
            continue
        key = norm_name(bars[0]["name"])
        if key not in best or len(bars) > len(best[key][1]):
            best[key] = (path, bars)
    return best


def delay_bounds(readings: dict) -> list[dict]:
    out = []
    for r in readings["readings"]:
        before = datetime.fromisoformat(r["before"].replace("Z", "+00:00"))
        quote = datetime.fromisoformat(r["data_time"].replace("Z", "+00:00"))
        after = datetime.fromisoformat(r["after"].replace("Z", "+00:00"))
        lower = max(0.0, (before - quote).total_seconds())
        upper = max(0.0, (after - quote).total_seconds())
        out.append({"lower_s": lower, "upper_s": upper})
    return out


def evaluate(
    universe: list[str],
    snap_items: list[dict],
    kline_docs: list[tuple[str, dict]],
    min_price: float,
    min_mcap: float,
    min_bars: int,
) -> tuple[list[dict], list[str]]:
    errors: list[str] = []
    by_code = {item["code"]: item for item in snap_items}
    name_index: dict[str, list[dict]] = {}
    for item in snap_items:
        name_index.setdefault(norm_name(item["name"]), []).append(item)

    expected = [f"US.{t}" for t in universe]
    missing = [c for c in expected if c not in by_code]
    extra = [c for c in by_code if c not in expected]
    if missing:
        errors.append(f"snapshot missing: {missing}")
    if extra:
        errors.append(f"snapshot has codes outside universe: {extra}")
    if len(expected) != len(set(universe)):
        errors.append("universe contains duplicates")

    klines = pick_klines(kline_docs)
    all_last_dates = [
        bars[-1]["date"] for _, bars in klines.values() if bars and bars[-1].get("date")
    ]
    latest_date = max(all_last_dates) if all_last_dates else None

    rows = []
    for ticker in universe:
        code = f"US.{ticker}"
        item = by_code.get(code)
        row = {"ticker": ticker, "code": code, "fails": []}

        row["symbol_ok"] = symbol_ok(ticker)
        if not row["symbol_ok"]:
            row["fails"].append("symbol format")

        if item is None:
            row["fails"].append("missing in snapshot")
            row.update(status="missing", price=None, mcap=None, bars=0, last_bar=None)
            rows.append(row)
            continue

        row["status"] = item.get("sec_status")
        if item.get("sec_status") != "NORMAL":
            row["fails"].append(f"sec_status {item.get('sec_status')}")

        price = item.get("last_price")
        row["price"] = price
        if not isinstance(price, (int, float)) or price <= min_price:
            row["fails"].append(f"price <= {min_price:g} USD")

        mcap = item.get("total_market_val")
        row["mcap"] = mcap
        if not isinstance(mcap, (int, float)) or mcap < min_mcap:
            row["fails"].append("market cap below floor")

        candidates = name_index.get(norm_name(item["name"]), [])
        if len(candidates) != 1:
            row["fails"].append(f"kline name match ambiguous/absent ({len(candidates)})")
            row["bars"] = 0
            row["last_bar"] = None
            rows.append(row)
            continue
        bars = klines.get(norm_name(item["name"]), ("", []))[1]
        row["bars"] = len(bars)
        row["last_bar"] = bars[-1]["date"] if bars else None

        if len(bars) < min_bars:
            row["fails"].append(f"{len(bars)} bars < {min_bars}")
        for field in ("open", "high", "low", "close", "volume"):
            if any(not isinstance(b.get(field), (int, float)) for b in bars):
                row["fails"].append(f"non-numeric {field}")
                break
        dates = [b.get("date") for b in bars]
        if any(not isinstance(d, int) for d in dates) or dates != sorted(set(dates)):
            row["fails"].append("bar dates not strictly increasing")
        if latest_date is not None and row["last_bar"] != latest_date:
            row["fails"].append(f"last bar {row['last_bar']} != latest {latest_date}")

        rows.append(row)

    return rows, errors


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(ROOT / "config" / "strategy.yaml"))
    p.add_argument("--risk", default=str(ROOT / "config" / "risk.yaml"))
    p.add_argument("--snapshot", required=True)
    p.add_argument("--kline-dir", required=True)
    p.add_argument("--min-bars", type=int, default=120)
    p.add_argument("--delay-readings", default=None)
    args = p.parse_args(argv)

    strategy = load_yaml(Path(args.strategy))
    risk = load_yaml(Path(args.risk))
    universe = list(strategy["universe"])
    min_price, min_mcap = parse_thresholds(risk)

    with open(args.snapshot, encoding="utf-8") as f:
        snap = json.load(f)
    snap_items = snap["data"]["snapshot_list"]

    kline_docs = []
    for path in sorted(Path(args.kline_dir).glob("*.txt")):
        try:
            with path.open(encoding="utf-8") as f:
                kline_docs.append((path.name, json.load(f)))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue

    rows, errors = evaluate(universe, snap_items, kline_docs, min_price, min_mcap, args.min_bars)

    print(f"universe: {len(universe)} tickers | price floor {min_price:g} USD | mcap floor {min_mcap:,.0f} USD | min bars {args.min_bars}")
    print()
    print("| ticker | code | status | price | mcap (bn) | bars | last bar | result |")
    print("|---|---|---|---|---|---|---|---|")
    for r in rows:
        price = f"{r['price']:.2f}" if isinstance(r.get("price"), (int, float)) else "missing"
        mcap = f"{r['mcap'] / 1e9:.1f}" if isinstance(r.get("mcap"), (int, float)) else "missing"
        result = "PASS" if not r["fails"] else "FAIL: " + ", ".join(r["fails"])
        print(f"| {r['ticker']} | {r['code']} | {r.get('status', 'missing')} | {price} | {mcap} | {r.get('bars', 0)} | {r.get('last_bar') or 'missing'} | {result} |")

    delayed = [r for r in rows if r.get("fails")]
    print()
    print(f"passed: {len(rows) - len(delayed)} / {len(rows)}")
    for e in errors:
        print(f"ERROR: {e}")

    if args.delay_readings:
        with open(args.delay_readings, encoding="utf-8") as f:
            readings = json.load(f)
        print()
        print(f"US quote age at delivery, {readings['symbol']} ({len(readings['readings'])} readings):")
        for i, d in enumerate(delay_bounds(readings), 1):
            print(f"  reading {i}: {d['lower_s']:.3f}s .. {d['upper_s']:.3f}s")

    return 1 if errors or delayed else 0


if __name__ == "__main__":
    sys.exit(main())
