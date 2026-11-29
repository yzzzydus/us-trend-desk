"""Risk statistics for the tracking site. Pure functions over close-to-close returns.

Anything with too little data reports "insufficient data" (or "missing"); nothing is
estimated. The organisers' Sharpe uses daily EOD NLV with sqrt(periods_per_year).
"""

from __future__ import annotations

import math

INSUFFICIENT = "insufficient data"


def returns_pct(values: list[float]) -> list[float]:
    return [(b / a - 1) * 100 for a, b in zip(values, values[1:]) if a]


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


def _sd(xs: list[float]) -> float:
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0.0


def sharpe(rets: list[float], periods: int) -> dict:
    if len(rets) < 2:
        return {"status": INSUFFICIENT, "n": len(rets)}
    m, sd = _mean(rets), _sd(rets)
    if sd == 0:
        return {"status": INSUFFICIENT, "n": len(rets), "reason": "zero standard deviation"}
    return {"status": "ok", "n": len(rets), "mean_daily_pct": m, "sd_daily_pct": sd,
            "sharpe_daily": m / sd, "sharpe_annualised": m / sd * math.sqrt(periods)}


def beta_split(desk_rets: list[float], bench_rets: list[float]) -> dict:
    """Beta to the benchmark and the daily return split: market part vs residual.

    Pairs of daily percentage returns, already aligned by date by the caller. The
    market part of each day is beta * benchmark return; the rest is the desk's own
    edge. Sums are cumulative over the paired days.
    """
    if len(desk_rets) != len(bench_rets):
        raise ValueError("desk and benchmark returns must be paired")
    n = len(desk_rets)
    if n < 2:
        return {"status": INSUFFICIENT, "n": n}
    md, mb = _mean(desk_rets), _mean(bench_rets)
    var = sum((b - mb) ** 2 for b in bench_rets) / (n - 1)
    if var == 0:
        return {"status": INSUFFICIENT, "n": n, "reason": "benchmark did not move"}
    cov = sum((d - md) * (b - mb) for d, b in zip(desk_rets, bench_rets)) / (n - 1)
    beta = cov / var
    market = [beta * b for b in bench_rets]
    residual = [d - m for d, m in zip(desk_rets, market)]
    return {"status": "ok", "n": n, "desk_beta": beta,
            "market_sum_pct": sum(market), "residual_sum_pct": sum(residual),
            "market_mean_pct": _mean(market), "residual_mean_pct": _mean(residual),
            "bench_sum_pct": sum(bench_rets), "desk_sum_pct": sum(desk_rets)}


def sortino(rets: list[float], periods: int) -> dict:
    if len(rets) < 2:
        return {"status": INSUFFICIENT, "n": len(rets)}
    down = math.sqrt(sum(min(r, 0.0) ** 2 for r in rets) / len(rets))
    if down == 0:
        return {"status": INSUFFICIENT, "n": len(rets), "reason": "no down days"}
    return {"status": "ok", "n": len(rets),
            "sortino_annualised": _mean(rets) / down * math.sqrt(periods)}


def max_drawdown(values: list[float]) -> float:
    peak, worst = -math.inf, 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak * 100)
    return worst


def calmar(total_return_pct: float, max_dd_pct: float) -> float | str:
    return total_return_pct / max_dd_pct if max_dd_pct > 0 else "missing"


def var_es(rets: list[float], confidence: float, min_returns: int) -> dict:
    """Historical 1-day VaR and Expected Shortfall, as positive loss percentages.

    Tail = the worst round(alpha * n) returns, alpha = 1 - confidence; at least one.
    """
    if len(rets) < min_returns:
        return {"status": INSUFFICIENT, "n": len(rets), "min_returns": min_returns}
    alpha = 1.0 - confidence
    ordered = sorted(rets)
    k = max(1, int(round(alpha * len(ordered))))
    tail = ordered[:k]
    return {"status": "ok", "n": len(rets), "confidence": confidence, "tail_n": k,
            "var_1d_pct": -tail[-1], "es_1d_pct": -_mean(tail)}


def probabilistic_sharpe(rets: list[float], periods: int, benchmark_sr: float = 0.0) -> dict:
    """Bailey & Lopez de Prado PSR: P(true annualised SR > benchmark_sr)."""
    if len(rets) < 2:
        return {"status": INSUFFICIENT, "n": len(rets)}
    m, sd = _mean(rets), _sd(rets)
    if sd == 0:
        return {"status": INSUFFICIENT, "n": len(rets), "reason": "zero standard deviation"}
    sr_per = m / sd
    sr = sr_per * math.sqrt(periods)
    sr_b = benchmark_sr / math.sqrt(periods)
    n = len(rets)
    skew = sum((r - m) ** 3 for r in rets) / n / (sd ** 3)
    kurt = sum((r - m) ** 4 for r in rets) / n / (sd ** 4)
    denom = 1 - skew * sr_per + (kurt - 1) / 4 * sr_per ** 2
    if denom <= 0:
        return {"status": INSUFFICIENT, "n": n, "reason": "degenerate denominator"}
    value = (sr_per - sr_b) * math.sqrt(n - 1) / math.sqrt(denom)
    return {"status": "ok", "n": n, "sharpe_annualised": sr,
            "psr_vs_zero": 0.5 * (1 + math.erf(value / math.sqrt(2)))}
