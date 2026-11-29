"""signal-engine skill: SPY regime filter and the 0-5 technical score, per config/strategy.yaml.

Indicator lengths and thresholds are parsed from the strategy.yaml wording; an
unparseable rule fails loudly instead of falling back to a default.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from desk_common import (
    DATA_DIR, MissingData, parse_now, read_json, session_date, sessions_between,
    ticker_group, tickers_arg,
)
from load_config import RISK_PATH, STRATEGY_PATH, load_config

COMPONENTS = ("trend", "macd", "rsi", "relative_strength", "volume")
CATALYST_LABELS = ("HARD", "SOFT", "RUMOR")
SKEPTIC_VOTES = ("BUY", "WAIT", "SKIP")
SKEPTIC_MAX_VOTES = 3


@dataclass(frozen=True)
class Params:
    ema_fast: int
    ema_slow: int
    macd_fast: int
    macd_slow: int
    macd_signal: int
    rsi_len: int
    rsi_lo: float
    rsi_hi: float
    rs_len: int
    rs_benchmark: str
    vol_len: int
    atr_len: int
    ma_fast: int
    ma_slow: int

    @property
    def min_bars(self) -> int:
        return max(self.ema_slow, self.macd_slow + self.macd_signal, self.rsi_len + 1,
                   self.atr_len + 1, self.rs_len + 1, self.vol_len, self.ma_slow)


def _match(pattern: str, text: str, label: str) -> re.Match:
    m = re.fullmatch(pattern, str(text).strip())
    if not m:
        raise ValueError(f"cannot parse {label}: {text!r}")
    return m


def parse_params(strategy: dict, risk: dict) -> Params:
    ts = strategy["technical_score"]
    trend = _match(r"close\s*>\s*ema(\d+)\s*>\s*ema(\d+)", ts["trend"], "technical_score.trend")
    macd = _match(r"histogram\((\d+),\s*(\d+),\s*(\d+)\)\s*>\s*0\s+and\s+higher than the prior bar",
                  ts["macd"], "technical_score.macd")
    rsi = _match(r"([0-9.]+)\s*<=\s*rsi(\d+)\s*<=\s*([0-9.]+)", ts["rsi"], "technical_score.rsi")
    rs = _match(r"(\d+)d return\s*>\s*([A-Z]+)\s+(\d+)d return", ts["relative_strength"],
                "technical_score.relative_strength")
    vol = _match(r"last volume\s*>\s*(\d+)d average volume", ts["volume"], "technical_score.volume")
    atr = re.search(r"atr(\d+)", risk["per_trade"]["sizing"])
    if not atr:
        raise ValueError(f"cannot parse ATR length from per_trade.sizing: {risk['per_trade']['sizing']!r}")
    if rs.group(1) != rs.group(3):
        raise ValueError("technical_score.relative_strength: lookbacks differ")
    return Params(
        ema_fast=int(trend.group(1)), ema_slow=int(trend.group(2)),
        macd_fast=int(macd.group(1)), macd_slow=int(macd.group(2)), macd_signal=int(macd.group(3)),
        rsi_lo=float(rsi.group(1)), rsi_len=int(rsi.group(2)), rsi_hi=float(rsi.group(3)),
        rs_len=int(rs.group(1)), rs_benchmark=rs.group(2), vol_len=int(vol.group(1)),
        atr_len=int(atr.group(1)),
        ma_fast=strategy["regime"]["fast_ma"], ma_slow=strategy["regime"]["slow_ma"],
    )


def below_both_rule(strategy: dict) -> tuple[str, float]:
    """`only <cluster> may be bought, at half size` -> (cluster, 0.5)."""
    m = _match(r"only (\w+) may be bought, at half size", strategy["regime"]["when_below_both"],
               "regime.when_below_both")
    if m.group(1) not in strategy["clusters"]:
        raise ValueError(f"regime.when_below_both: unknown cluster {m.group(1)!r}")
    return m.group(1), 0.5


# --- indicators ---------------------------------------------------------------------------

def sma(values: list[float], n: int) -> float:
    return sum(values[-n:]) / n


def ema_series(values: list[float], n: int) -> list[float]:
    alpha = 2 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1 - alpha) * out[-1])
    return out


def macd_hist(closes: list[float], fast: int, slow: int, signal: int) -> list[float]:
    f, s = ema_series(closes, fast), ema_series(closes, slow)
    line = [a - b for a, b in zip(f, s)]
    sig = ema_series(line, signal)
    return [a - b for a, b in zip(line, sig)]


def rsi(closes: list[float], n: int) -> float:
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gains = [max(c, 0.0) for c in changes]
    losses = [max(-c, 0.0) for c in changes]
    avg_g, avg_l = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        avg_g = (avg_g * (n - 1) + g) / n
        avg_l = (avg_l * (n - 1) + l) / n
    if avg_l == 0:
        return 100.0
    return 100 - 100 / (1 + avg_g / avg_l)


def atr(bars: list[dict], n: int) -> float:
    trs = [
        max(b["high"] - b["low"], abs(b["high"] - p["close"]), abs(b["low"] - p["close"]))
        for p, b in zip(bars, bars[1:])
    ]
    value = sum(trs[:n]) / n
    for tr in trs[n:]:
        value = (value * (n - 1) + tr) / n
    return value


def pct_return(closes: list[float], n: int) -> float:
    return (closes[-1] / closes[-1 - n] - 1) * 100


# --- regime and score ---------------------------------------------------------------------

def regime(spy_bars: list[dict], strategy: dict, params: Params) -> dict:
    if len(spy_bars) < params.ma_slow:
        raise MissingData(f"{strategy['gauge']}: {len(spy_bars)} bars < {params.ma_slow}")
    closes = [b["close"] for b in spy_bars]
    fast, slow, close = sma(closes, params.ma_fast), sma(closes, params.ma_slow), closes[-1]
    above = (close > fast) + (close > slow)
    state = {2: "above_both", 1: "above_one", 0: "below_both"}[above]
    return {
        "state": state, "close": close, "ma_fast": fast, "ma_slow": slow, "as_of": spy_bars[-1]["date"],
        "multiplier": float(strategy["regime"]["size_multiplier"][state]),
    }


def score(ticker: str, bars: list[dict], bench_bars: list[dict], params: Params) -> dict:
    if len(bars) < params.min_bars:
        return {"ticker": ticker, "score": None, "missing": f"{len(bars)} bars < {params.min_bars}"}
    closes = [b["close"] for b in bars]
    ema_f = ema_series(closes, params.ema_fast)[-1]
    ema_s = ema_series(closes, params.ema_slow)[-1]
    hist = macd_hist(closes, params.macd_fast, params.macd_slow, params.macd_signal)
    rsi_v = rsi(closes, params.rsi_len)
    ret = pct_return(closes, params.rs_len)
    vols = [b["volume"] for b in bars]
    avg_vol = sma(vols, params.vol_len)
    is_bench = ticker == params.rs_benchmark
    bench_ret = None
    if not is_bench:
        if len(bench_bars) < params.rs_len + 1 or bench_bars[-1]["date"] != bars[-1]["date"]:
            return {"ticker": ticker, "score": None, "missing": f"{params.rs_benchmark} bars misaligned"}
        bench_ret = pct_return([b["close"] for b in bench_bars], params.rs_len)
    components = {
        "trend": int(closes[-1] > ema_f > ema_s),
        "macd": int(hist[-1] > 0 and hist[-1] > hist[-2]),
        "rsi": int(params.rsi_lo <= rsi_v <= params.rsi_hi),
        "relative_strength": int(not is_bench and ret > bench_ret),
        "volume": int(vols[-1] > avg_vol),
    }
    return {
        "ticker": ticker, "as_of": bars[-1]["date"], "close": closes[-1], "ema_fast": ema_f,
        "ema_slow": ema_s, "macd_hist": hist[-1], "macd_hist_prev": hist[-2], "rsi": rsi_v,
        "ret": ret, "bench_ret": bench_ret, "volume": vols[-1], "avg_volume": avg_vol,
        "atr": atr(bars, params.atr_len), "components": components,
        "score": sum(components.values()),
    }


def score_all(bars: dict[str, list[dict]], tickers: list[str], params: Params) -> dict[str, dict]:
    bench = bars.get(params.rs_benchmark, [])
    out = {}
    for t in tickers:
        if t not in bars:
            out[t] = {"ticker": t, "score": None, "missing": "bars missing"}
        else:
            out[t] = score(t, bars[t], bench, params)
    return out


# --- entry screen -------------------------------------------------------------------------

def load_catalysts(path: Path, today: date) -> dict | None:
    doc = read_json(path, default={})
    if not doc or doc.get("session_date") != today.isoformat():
        return None
    return doc.get("scores", {})


@dataclass(frozen=True)
class SkepticVotes:
    """The skeptic's vote file for one NY session. Unavailable blocks every entry."""
    available: bool
    votes: dict[str, dict]


def load_skeptic_votes(path: Path, today: date) -> SkepticVotes:
    """A vote only counts for the session it names. Missing, unreadable, malformed or
    stale files are unavailable, which the screen treats as WAIT for every candidate."""
    try:
        doc = read_json(path, default={})
    except (OSError, ValueError):
        return SkepticVotes(False, {})
    if not isinstance(doc, dict) or doc.get("session_date") != today.isoformat():
        return SkepticVotes(False, {})
    raw = doc.get("votes")
    if not isinstance(raw, dict):
        return SkepticVotes(False, {})
    votes = {}
    for ticker, item in raw.items():
        if len(votes) >= SKEPTIC_MAX_VOTES:
            break
        vote = item.get("vote") if isinstance(item, dict) else None
        vote = str(vote).strip().upper() if vote else "WAIT"
        reason = item.get("reason") if isinstance(item, dict) else None
        votes[ticker] = {"vote": vote if vote in SKEPTIC_VOTES else "WAIT",
                         "reason": reason if isinstance(reason, str) else None}
    return SkepticVotes(True, votes)


def catalyst_rule(cat: dict) -> str | None:
    """A label is required on any non-zero catalyst; a rumour alone never enters."""
    label = str(cat.get("label") or "").strip().upper()
    if label == "RUMOR":
        return "catalyst.label: RUMOR"
    if cat["score"] == 0:
        return None
    if not label:
        return "missing: catalyst label"
    if label not in CATALYST_LABELS:
        return "catalyst.label"
    if not isinstance(cat.get("sources"), list) or not cat["sources"]:
        return "missing: catalyst source"
    if not isinstance(cat.get("as_of"), str) or not cat["as_of"].strip():
        return "missing: catalyst time"
    return None


def screen_entries(
    signals: dict[str, dict], quotes: dict[str, dict], ages: dict[str, dict], reg: dict,
    catalysts: dict | None, ledger: dict, strategy: dict, today: date, *,
    blocked_clusters: set[str] = frozenset(), check_gap: bool = True,
    skeptic: SkepticVotes | None = None, replay_bypass: bool = False,
) -> list[dict]:
    """Every ticker gets one row: CANDIDATE or SKIP with the rule that fired.

    skeptic=None means the gate does not apply (the pre_market research screen, which
    runs before the skeptic writes its votes). A live order run must pass SkepticVotes.
    replay_bypass is for scripts/replay.py only: the committed capture has no historical
    catalyst labels or skeptic votes.
    """
    if replay_bypass and skeptic is not None:
        raise ValueError("replay_bypass and skeptic are mutually exclusive")
    entry = strategy["entry"]
    defensive, defensive_mult = below_both_rule(strategy)
    held = {p["ticker"] for p in ledger.get("positions", [])}
    pending = {o["ticker"] for o in ledger.get("pending_orders", [])}
    rows, passing = [], []
    for ticker, sig in signals.items():
        cluster = ticker_group(ticker, strategy["clusters"])
        row = {"ticker": ticker, "cluster": cluster, "sector": ticker_group(ticker, strategy["sectors"]),
               "technical_score": sig.get("score"), "components": sig.get("components"),
               "catalyst_score": None, "catalyst_reason": None, "catalyst_label": None,
               "catalyst_as_of": None, "sources": [], "action": "SKIP",
               "rule_fired": None, "regime_multiplier": reg["multiplier"],
               "skeptic_vote": None, "skeptic_reason": None,
               "atr": sig.get("atr"), "last_price": (quotes.get(ticker) or {}).get("last_price")}
        rows.append(row)
        cat = (catalysts or {}).get(ticker)
        if cat:
            row.update(catalyst_score=cat.get("score"), catalyst_reason=cat.get("reason"),
                       sources=cat.get("sources", []))
            row.update(catalyst_label=str(cat.get("label") or "").strip().upper() or None,
                       catalyst_as_of=cat.get("as_of"))

        def skip(rule: str) -> None:
            row["rule_fired"] = rule

        if ticker in held:
            skip("already_held"); continue
        if ticker in pending:
            skip("order_pending"); continue
        if sig.get("score") is None:
            skip(f"missing: {sig.get('missing')}"); continue
        if sig["score"] < entry["min_technical_score"]:
            skip("entry.min_technical_score"); continue
        if reg["state"] == "below_both":
            if cluster != defensive:
                skip("regime.below_both"); continue
            row["regime_multiplier"] = defensive_mult
        elif reg["multiplier"] <= 0:
            skip(f"regime.{reg['state']}"); continue
        if cluster in blocked_clusters:
            skip("calendar.event_blocks"); continue
        if catalysts is None or cat is None or not isinstance(cat.get("score"), (int, float)):
            skip("missing: catalyst score"); continue
        if cat["score"] < entry["min_catalyst_score"]:
            skip("entry.min_catalyst_score"); continue
        label_rule = None if replay_bypass else catalyst_rule(cat)
        if label_rule:
            skip(label_rule); continue
        if "next_earnings_sessions" not in cat:
            skip("missing: earnings date"); continue
        nxt = cat["next_earnings_sessions"]
        if nxt is not None and nxt <= entry["earnings_blackout_sessions"]:
            skip("entry.earnings_blackout_sessions"); continue
        last_exit = ledger.get("last_exit_dates", {}).get(ticker)
        if last_exit and sessions_between(date.fromisoformat(last_exit), today, strategy) < entry["reentry_cooldown_sessions"]:
            skip("entry.reentry_cooldown_sessions"); continue
        if ages.get(ticker, {}).get("stale", True):
            skip("data.max_quote_age_min"); continue
        quote = quotes[ticker]
        if check_gap:
            open_px = quote.get("open_price")
            if not isinstance(open_px, (int, float)) or open_px <= 0:
                skip("missing: session open"); continue
            gap = (open_px - sig["close"]) / sig["atr"]
            row["gap_atr"] = gap
            if gap > entry["max_gap_atr"]:
                skip("entry.max_gap_atr"); continue
        passing.append(row)

    passing.sort(key=lambda r: (-r["technical_score"], -r["catalyst_score"],
                                -(signals[r["ticker"]]["ret"] - (signals[r["ticker"]]["bench_ret"] or 0))))
    for i, row in enumerate(passing):
        if i < entry["max_new_positions_per_run"]:
            row["action"] = "CANDIDATE"
        else:
            row["rule_fired"] = "entry.max_new_positions_per_run"
    if skeptic is not None and not replay_bypass:
        _apply_skeptic(rows, skeptic)
    return rows


def _apply_skeptic(rows: list[dict], skeptic: SkepticVotes) -> None:
    """The skeptic can only remove an entry. It never adds one or changes a share count:
    only an explicit BUY passes, and a vetoed slot stays empty because this runs after ranking."""
    for row in rows:
        reviewed = skeptic.votes.get(row["ticker"])
        vote = str((reviewed or {}).get("vote") or "WAIT").strip().upper()
        row["skeptic_vote"] = vote if reviewed else None
        row["skeptic_reason"] = (reviewed or {}).get("reason")
        if row["action"] != "CANDIDATE":
            continue
        if not skeptic.available:
            row.update(action="SKIP", rule_fired="skeptic.missing")
        elif reviewed is None:
            row.update(action="SKIP", rule_fired="skeptic.no_vote")
        elif vote != "BUY":
            row.update(action="SKIP", rule_fired="skeptic.vote")


def main(argv: list[str] | None = None) -> int:
    from market_data import ingest
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--tickers", default=None)
    p.add_argument("--raw-dir", default=None)
    p.add_argument("--now", default=None)
    args = p.parse_args(argv)
    config = load_config(args.strategy, args.risk)
    now = parse_now(args.now)
    today = session_date(now, config.strategy)
    tickers = tickers_arg(args.tickers, config.strategy)
    params = parse_params(config.strategy, config.risk)
    need = sorted(set(tickers) | {config.strategy["gauge"], params.rs_benchmark})
    market = ingest(Path(args.raw_dir) if args.raw_dir else DATA_DIR / "raw" / today.isoformat(), need, today)
    reg = regime(market["bars"][config.strategy["gauge"]], config.strategy, params)
    signals = score_all(market["bars"], tickers, params)
    print(json.dumps({"regime": reg, "scores": {t: s.get("score") for t, s in signals.items()}}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
