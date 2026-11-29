---
name: signal-engine
description: Use when you need the SPY regime (above_both / above_one / below_both) or the 0-5 technical score for US tickers, computed exactly as config/strategy.yaml words them. Deterministic; reads cached or raw bars only.
---

# signal-engine

```
.venv/Scripts/python.exe scripts/signal_engine.py --tickers NVDA,MSFT --raw-dir data/raw/<NY date> \
    [--strategy config/strategy.yaml] [--risk config/risk.yaml] [--now ISO]
```

- **Regime**: SPY close vs SMA `regime.fast_ma` and SMA `regime.slow_ma`; size multiplier from
  `regime.size_multiplier`. `when_below_both` is parsed: only that cluster, at half size.
- **Score** (1 point each, on completed daily bars): trend, macd, rsi, relative_strength, volume.
  Every length and bound is parsed from the `technical_score` wording; ATR length from
  `per_trade.sizing`. Unparseable wording raises; it never falls back to a default.
  SPY can score at most 4 (relative strength against itself is 0).
- Too few bars -> `score: null` with a `missing` reason, never a guess.
- `screen_entries()` (used by run_cycle) gives every ticker CANDIDATE or SKIP with the rule that
  fired: held, pending, min score, regime, event block, catalyst (state/catalysts.json from the
  scout), catalyst label, earnings blackout, re-entry cooldown, stale quote, gap >
  `entry.max_gap_atr`, top-N, skeptic (`skeptic.missing` / `skeptic.no_vote` / `skeptic.vote`).

Catalyst input (written by the scout, same NY session date):
`state/catalysts.json` = `{"session_date": "YYYY-MM-DD", "scores": {"NVDA": {"score": 1, "reason": "...", "sources": ["url"], "label": "HARD", "as_of": "2026-11-17T21:20:00+08:00", "next_earnings_sessions": 12}}}`
(`next_earnings_sessions: null` = no earnings scheduled; a missing key = `missing`, skip.)
A non-zero score needs `label` (HARD/SOFT/RUMOR), `sources` and `as_of`; RUMOR alone always skips.

Skeptic input (written by the skeptic in pre_market, read at us_open only):
`state/skeptic.json` = `{"session_date": "YYYY-MM-DD", "run": "pre_market", "votes": {"NVDA": {"vote": "BUY", "reason": "...", "sources": ["url"], "reviewed_at": "..."}}}`
Only the first 3 votes are read. BUY keeps a candidate; WAIT/SKIP or no vote blocks it; a
missing, unreadable or stale file blocks every entry. `replay_bypass=True` is for
`scripts/replay.py` only and switches both judgement gates off.
