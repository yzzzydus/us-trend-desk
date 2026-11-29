"""Shadow indicators for every screened ticker, written to logs/shadow_indicators/.

Observational only: no trading or screening path reads these files back. Values are
computed from the same saved bars the desk trades on; a missing input stays "missing".
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from desk_common import LOGS_DIR, MissingData, STATE_DIR, read_json, ts_sgt, utc_now, write_json
from load_config import load_config
from signal_engine import ema_series, pct_return, rsi, sma
from tracking_snapshot import load_tracking

SHADOW_DIR = LOGS_DIR / "shadow_indicators"


def bollinger(closes: list[float], n: int, mult: float) -> dict | None:
    if len(closes) < n:
        return None
    window = closes[-n:]
    mid = sma(closes, n)
    sd = (sum((v - mid) ** 2 for v in window) / n) ** 0.5
    upper, lower = mid + mult * sd, mid - mult * sd
    return {"mid": mid, "upper": upper, "lower": lower,
            "pct_b": (closes[-1] - lower) / (upper - lower) if upper > lower else "missing"}


def adx(bars: list[dict], n: int) -> float | None:
    if len(bars) < 2 * n + 1:
        return None
    trs, plus, minus = [], [], []
    for prev, bar in zip(bars, bars[1:]):
        up, down = bar["high"] - prev["high"], prev["low"] - bar["low"]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        trs.append(max(bar["high"] - bar["low"], abs(bar["high"] - prev["close"]),
                       abs(bar["low"] - prev["close"])))

    def wilder(series: list[float]) -> list[float]:
        value = sum(series[:n])
        out = [value]
        for x in series[n:]:
            value = value - value / n + x
            out.append(value)
        return out

    dxs = []
    for tr, up, down in zip(wilder(trs), wilder(plus), wilder(minus)):
        di_sum = (up + down)
        dxs.append(0.0 if tr == 0 or di_sum == 0 else 100 * abs(up - down) / di_sum)
    value = sum(dxs[:n]) / n
    for dx in dxs[n:]:
        value = (value * (n - 1) + dx) / n
    return value


def obv(bars: list[dict]) -> list[float]:
    out = [0.0]
    for prev, bar in zip(bars, bars[1:]):
        step = bar["volume"] if bar["close"] > prev["close"] else -bar["volume"] if bar["close"] < prev["close"] else 0
        out.append(out[-1] + step)
    return out


def ticker_row(bars: list[dict], spy_bars: list[dict], params: dict, is_benchmark: bool) -> dict:
    row = {"as_of": bars[-1]["date"] if bars else "missing", "bars": len(bars)}
    if not bars:
        return {**row, "macd": "missing", "rsi": "missing", "bollinger": "missing", "adx": "missing",
                "obv": "missing", "rs": "missing"}
    closes = [b["close"] for b in bars]
    macd_p = params["macd"]
    fast, slow = ema_series(closes, macd_p["fast"]), ema_series(closes, macd_p["slow"])
    line = [a - b for a, b in zip(fast, slow)]
    signal = ema_series(line, macd_p["signal"])
    row["macd"] = {"line": line[-1], "signal": signal[-1], "hist": line[-1] - signal[-1],
                   "hist_prev": line[-2] - signal[-2]}
    row["rsi"] = rsi(closes, params["rsi"]) if len(closes) > params["rsi"] else "missing"
    row["bollinger"] = bollinger(closes, params["bollinger"]["length"], params["bollinger"]["std"]) or "missing"
    row["adx"] = adx(bars, params["adx"])
    if row["adx"] is None:
        row["adx"] = "missing"
    series = obv(bars)
    row["obv"] = {"last": series[-1], "change_20": series[-1] - series[-21] if len(series) > 20 else "missing"}
    rs = {"benchmark": None if is_benchmark else "self"}
    for n in params["rs_windows"]:
        if is_benchmark:
            rs[f"excess_{n}"] = 0.0
            continue
        window = n + 1
        if len(bars) < window or len(spy_bars) < window or spy_bars[-1]["date"] != bars[-1]["date"]:
            rs[f"excess_{n}"] = "missing"
            continue
        rs[f"excess_{n}"] = pct_return(closes, n) - pct_return([b["close"] for b in spy_bars], n)
    row["rs"] = rs
    return row


def report(state_dir: Path, session_day: str, tracking: dict | None = None, config=None,
           now: datetime | None = None) -> dict:
    config = config or load_config()
    tracking = tracking or load_tracking()
    params = tracking["shadow"]
    tickers = list(config.strategy["universe"])
    spy = _bars(state_dir, tracking["site"]["benchmark"])
    rows = {}
    for ticker in tickers:
        rows[ticker] = ticker_row(_bars(state_dir, ticker), spy, params,
                                  ticker == tracking["site"]["benchmark"])
    return {"schema": "shadow-indicators/1", "session_date": session_day,
            "generated_sgt": ts_sgt(now or utc_now()), "params": params, "benchmark": tracking["site"]["benchmark"],
            "note": "observational only; no decision path reads this file",
            "tickers": rows}


def _bars(state_dir: Path, ticker: str) -> list[dict]:
    doc = read_json(Path(state_dir) / "market_data" / "bars" / f"{ticker}.json", default={})
    return doc.get("bars", []) if isinstance(doc, dict) else []


def write_report(state_dir: Path = STATE_DIR, session_day: str | None = None, *,
                 out_dir: Path = SHADOW_DIR, tracking: dict | None = None, config=None,
                 now: datetime | None = None) -> Path:
    doc = report(Path(state_dir), session_day or "missing", tracking, config, now)
    path = Path(out_dir) / f"{doc['session_date']}.json"
    write_json(path, doc)
    return path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-dir", default=str(STATE_DIR))
    p.add_argument("--out-dir", default=str(SHADOW_DIR))
    p.add_argument("--session-date", default=None)
    p.add_argument("--now", default=None)
    args = p.parse_args(argv)
    now = datetime.fromisoformat(args.now) if args.now else None
    try:
        print(write_report(Path(args.state_dir), args.session_date, out_dir=Path(args.out_dir), now=now))
    except MissingData as exc:
        print(f"missing: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
