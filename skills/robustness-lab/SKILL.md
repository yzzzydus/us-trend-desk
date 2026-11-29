---
name: robustness-lab
description: Use before the coach applies any parameter change, and whenever someone asks whether the edge is real. Reshuffles the replay's closed trades (Monte Carlo), runs walk-forward in-sample and out-of-sample windows, sweeps one parameter at a time inside the coach fence, bootstraps the odds for one candidate, and writes the out-of-sample + plateau gate that post-mortem must pass.
---

# robustness-lab

```
.venv/Scripts/python.exe scripts/robustness.py [--capture data/market_data/<capture>] [--sessions 0] \
    [--candidate TICKER] [--odds-target-r 2.0] [--odds-horizon 4] \
    [--json-out logs/robustness/<date>.json] [--gate-out logs/robustness/gate.json] \
    [--md-out docs/ROBUSTNESS.md]
```

Reporting only: no parameter is changed and no config file is written. Every variant is an
in-memory copy of `config/strategy.yaml` / `config/risk.yaml`.

- Input is a verified capture under `data/market_data/<name>/` (meta.json carries
  `last_closed_session`; the last bar is the settled close). `--sessions 0` uses every session;
  a positive value uses only the most recent N, as the replay does.
- **Monte Carlo**: the replay's closed trades, order reshuffled `runs=1000` times with a fixed
  seed. Reports median / 5th / 95th / worst max drawdown and final return, worst drawdown as a
  multiple of the original, and how often drawdown reached the 4% and 6% ladder steps.
- **Walk-forward**: consecutive windows, train 120 sessions, test the next 40, roll forward by
  40. Rules are not fitted, so this is a stability check: in-sample vs out-of-sample return, win
  rate and average R per window, and whether the sign of average R holds.
- **Sensitivity**: one parameter at a time inside `coach_fence.editable`, values generated from
  the schema bounds (`entry.min_technical_score` 3/4/5, `exit.stop_atr_multiple` 1.5..3.0 step
  0.25, `per_trade.risk_pct` 0.25..0.75 step 0.05). Reports return, max drawdown, trade count,
  pooled out-of-sample average R and P&L, and a plateau ratio: neighbour OOS average R divided by
  this value's OOS average R, 0 when a neighbour has the other sign or no out-of-sample trades.
  A wide plateau has a ratio near 1; below 0.5 is a narrow spike.
- **Odds check**: for one candidate (the latest closed trade, or `--candidate TICKER` priced from
  the last closed bar and the configured ATR stop), resamples that stock's own daily returns to
  estimate the chance of reaching +2R before the stop within 4 sessions. Informational only; paste
  the block into the decision record.
- **Breakdowns**: closed trades by regime at entry, technical score, exit type and cluster —
  trades, win rate, average R and P&L.
- **Drawdown ladder**: sessions on which each configured rung fired. The rungs are read from
  `config/risk.yaml`; no rung is simulated in or out.
- **Coach gate**: writes `logs/robustness/gate.json` with one entry per tested value. A value
  passes only when its pooled out-of-sample average R and P&L are not worse than the current
  value and its plateau ratio is at least 0.5. `scripts/post_mortem.py` will not draft a change
  that the gate does not pass; a refusal is appended to `memory/CHANGELOG.md` with the reason.
- Writes `logs/robustness/<last_closed>.json` and, with `--md-out`, the markdown report.
  Persistent outputs use desk_common.write_json/write_text and lossless UTF-8 chunks so every
  physical file stays at or below 96 KiB. Read complete reports with read_json/read_text;
  never treat the small chunk manifest as the report or modify a chunk directly.

Runtime is roughly ten minutes for 740 sessions on this machine (23 replays). Do not run it
inside the trading cycle; run it when preparing a coach review.
