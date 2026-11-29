# Robustness lab

## Final configuration (strategy freeze)

Frozen on 2026-11-17 by the human desk owner, not the coach, at the supported exit combination
from the Part A study: `exit.breakeven_at_r` 0.75, `exit.partial.at_r` 1.5,
`exit.time_stop.sessions` 10. Those three values are the only change. Capture
`data/market_data/2026-11-17-robustness`, 740 closed sessions (2023-12-05 to 2026-11-16), 691
evaluated.

| Metric | Value |
|---|---|
| Closed trades | 436 |
| Win rate | 47.94% |
| Average R per trade | 0.1071 |
| Total return | 16.34% |
| Max drawdown | 3.47% |
| Return / max drawdown | 4.71 |
| Final equity | 116,341.79 USD |
| Fees paid | 954.37 USD |
| Pooled out-of-sample average R | 0.0989 (382 trades) |
| Out-of-sample P&L | 12,510.44 USD |
| Windows where the sign held | 11/15 |

Walk-forward: train 120 sessions, test 40, rolling by 40. Monte Carlo: same trades reshuffled
1,000 times, seed 20261117.

| Monte Carlo metric | Value |
|---|---|
| Drawdown median | 3.81% |
| Drawdown 95th percentile | 5.76% |
| Drawdown worst | 8.78% |
| Worst / original drawdown | 2.53x |
| 4% reached, share of reshuffles | 42.40% |
| 6% reached, share of reshuffles | 3.80% |

The realized ordering never fires the 4% drawdown rung (max drawdown 3.47%). Raw results:
`logs/robustness/strategy-freeze-2026-11-16.json`.

The sections below are historical lab output. Apart from this freeze, no parameter was changed
while they were produced, and nothing here is a recommendation to trade. Every number below comes
from `scripts/robustness.py` running the replay harness over a verified capture; the raw results
are in `logs/robustness/2026-11-16.json`, the gate evidence in `logs/robustness/gate.json`.

Reproduce with:

```
.venv/Scripts/python.exe scripts/robustness.py --md-out logs/robustness/REPORT.md
```

## Judgement gates in replay

The HARD/SOFT/RUMOR catalyst-label gate and the skeptic vote gate were added after this evidence
was produced. The capture has no historical labels or skeptic votes, so `scripts/replay.py`
screens with `screen_entries(replay_bypass=True)`, a flag with no path into `run_cycle.py`.
Neither gate is tested historically: every robustness number here assumes both gates would have
passed every candidate.

## Data and baseline

- Capture `data/market_data/2026-11-17-robustness`: 33 tickers, 740 completed daily bars each
  (2023-12-05 to 2026-11-16), merged from two Moomoo kline windows, no calendar gaps, last bar
  verified as the settled close against the snapshot (`meta.json`: `last_closed_session`
  2026-11-16; settled 33/33, prior-session carry 33/33). US sessions only; the 2026-11-16 bar is
  the last closed session, so no in-progress session is used.
- Replay: 740 closed sessions, 691 evaluated (49 skipped for missing regime warm-up), 586 closed
  trades, none open at the end.

| Metric | Value |
|---|---|
| Closed trades | 586 |
| Win rate | 49.32% |
| Average R per trade | 0.0521 |
| Expectancy | 9.34 USD per trade |
| Total return | 5.47% |
| Max drawdown | 3.62% |
| Final equity | 105,470.58 USD |
| Fees paid | 1,204.75 USD |

## 1. Monte Carlo: trade order reshuffled 1,000 times

Same 586 trades, same starting equity, order permuted with a fixed seed (20261117).

| Metric | Median | 5th pct | 95th pct | Worst case |
|---|---|---|---|---|
| Max drawdown % | 4.48 | 3.04 | 7.05 | 10.16 |
| Final return % | 5.47 | 5.47 | 5.47 | 5.47 |

Worst-case drawdown is 2.81x the original. The final return never changes: the trades are the
same, so only the path moves. Share of runs whose drawdown reached each ladder step: 2%
100.00%, 4% 69.00%, 6% 12.80%.

Reading: the actual order was a lucky one. The median reshuffle draws down 4.48%, not 3.62%,
and one in twenty draws down more than 7.05%. Every possible order touches the 2% step, which
halves risk, so the 254 half-risk sessions in the baseline are not an anomaly but a normal
outcome of this trade set.

## 2. Walk-forward: train 120 sessions, test 40, roll 40

Rules are not fitted, so there is nothing to fit on the training half. The windows measure
whether the edge is stable over time, not whether it generalises from a fitting procedure.

15 windows. The sign of average R held between the in-sample and out-of-sample halves in 7 of
15 windows. Pooled out-of-sample: 504 trades, win rate 50.20%, average 0.0596R, P&L 4,727.77
USD. Two of 15 in-sample halves and 8 of 15 out-of-sample halves had a negative return; 7 of 15
out-of-sample halves had a negative average R.

| Train start | Train end | Test start | Test end | IS trades | IS ret % | IS win % | IS avg R | OOS trades | OOS ret % | OOS win % | OOS avg R | Sign holds |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 2023-12-05 | 2024-05-28 | 2024-05-29 | 2024-07-25 | 69 | 1.47 | 47.83 | 0.0711 | 34 | 0.58 | 58.82 | 0.0578 | yes |
| 2024-02-02 | 2024-07-25 | 2024-07-26 | 2024-09-20 | 103 | 2.05 | 51.46 | 0.0667 | 43 | -0.30 | 53.49 | 0.1092 | yes |
| 2024-04-02 | 2024-09-20 | 2024-09-23 | 2024-11-15 | 106 | -0.41 | 50.00 | 0.0508 | 28 | -0.04 | 46.43 | 0.1564 | yes |
| 2024-05-29 | 2024-11-15 | 2024-11-18 | 2025-01-16 | 105 | 0.24 | 53.33 | 0.1052 | 26 | 2.51 | 65.38 | 0.4196 | yes |
| 2024-07-26 | 2025-01-16 | 2025-01-17 | 2025-03-17 | 97 | 2.17 | 54.64 | 0.2060 | 23 | -0.80 | 52.17 | -0.0117 | no |
| 2024-09-23 | 2025-03-17 | 2025-03-18 | 2025-05-13 | 77 | 1.68 | 54.55 | 0.1950 | 23 | 0.02 | 52.17 | -0.0512 | no |
| 2024-11-18 | 2025-05-13 | 2025-05-14 | 2025-07-11 | 72 | 1.74 | 56.94 | 0.1314 | 36 | 2.51 | 55.56 | 0.1536 | yes |
| 2025-01-17 | 2025-07-11 | 2025-07-14 | 2025-09-08 | 82 | 1.74 | 53.66 | 0.0498 | 42 | -0.55 | 50.00 | -0.0192 | no |
| 2025-03-18 | 2025-09-08 | 2025-09-09 | 2025-11-03 | 101 | 1.99 | 52.48 | 0.0351 | 40 | 2.42 | 47.50 | 0.1592 | yes |
| 2025-05-14 | 2025-11-03 | 2025-11-04 | 2025-12-31 | 118 | 4.38 | 50.85 | 0.0940 | 39 | -1.32 | 38.46 | -0.0594 | no |
| 2025-07-14 | 2025-12-31 | 2026-01-02 | 2026-03-02 | 121 | 0.55 | 45.45 | 0.0268 | 43 | -0.22 | 44.19 | -0.0397 | no |
| 2025-09-09 | 2026-03-02 | 2026-03-03 | 2026-04-28 | 122 | 0.87 | 43.44 | 0.0192 | 18 | 1.15 | 72.22 | 0.1869 | yes |
| 2025-11-04 | 2026-04-28 | 2026-04-29 | 2026-06-25 | 100 | -0.39 | 47.00 | -0.0066 | 40 | 1.76 | 55.00 | 0.1713 | no |
| 2026-01-02 | 2026-06-25 | 2026-06-26 | 2026-08-21 | 101 | 2.69 | 53.47 | 0.0842 | 43 | -2.51 | 44.19 | -0.1495 | no |
| 2026-03-03 | 2026-08-21 | 2026-08-24 | 2026-10-19 | 101 | 0.41 | 53.47 | 0.0375 | 26 | -0.49 | 30.77 | -0.0507 | no |

Reading: 7 of 15 is close to a coin flip. The edge is present in the pooled out-of-sample
average (0.0596R), but it is not stable in sign across consecutive windows, and the last two
windows are negative out-of-sample.

## 3. One-at-a-time sensitivity (inside the coach fence)

One parameter changed at a time, everything else as configured. "Plateau ratio" = smallest
similarity of pooled out-of-sample average R to an adjacent tested value (`min(a,b)/max(a,b)`);
1.0 is flat, a low ratio means an isolated peak or cliff.

### entry.min_technical_score (current 4)

| Value | Return % | Max DD % | Trades | OOS avg R | OOS P&L USD | Plateau ratio |
|---|---|---|---|---|---|---|
| 3 | 1.16 | 4.19 | 410 | 0.0522 | -1,442.15 | 0.876 |
| 4 | 5.47 | 3.62 | 586 | 0.0596 | 4,727.77 | 0.092 |
| 5 | -0.28 | 3.86 | 305 | 0.0055 | -464.55 | 0.092 |

### exit.stop_atr_multiple (current 2.0)

| Value | Return % | Max DD % | Trades | OOS avg R | OOS P&L USD | Plateau ratio |
|---|---|---|---|---|---|---|
| 1.5 | 8.17 | 3.42 | 574 | 0.1094 | 7,847.48 | 0.857 |
| 1.75 | 9.41 | 3.20 | 569 | 0.0937 | 8,555.17 | 0.636 |
| 2.0 | 5.47 | 3.62 | 586 | 0.0596 | 4,727.77 | 0.636 |
| 2.25 | 4.53 | 3.63 | 599 | 0.0484 | 3,567.59 | 0.812 |
| 2.5 | 6.89 | 3.40 | 606 | 0.0493 | 5,692.15 | 0.684 |
| 2.75 | 5.16 | 3.47 | 616 | 0.0337 | 3,640.56 | 0.684 |
| 3.0 | 2.88 | 3.09 | 628 | 0.0230 | 87.32 | 0.684 |

### per_trade.risk_pct (current 0.5)

| Value | Return % | Max DD % | Trades | OOS avg R | OOS P&L USD | Plateau ratio |
|---|---|---|---|---|---|---|
| 0.25 | 4.64 | 3.79 | 531 | 0.0497 | 3,129.11 | 0.873 |
| 0.3 | 4.87 | 3.81 | 565 | 0.0433 | 3,241.10 | 0.643 |
| 0.35 | 6.41 | 3.19 | 575 | 0.0674 | 5,131.56 | 0.643 |
| 0.4 | 3.16 | 3.23 | 573 | 0.0550 | 2,085.65 | 0.816 |
| 0.45 | 5.93 | 3.50 | 580 | 0.0625 | 5,059.29 | 0.879 |
| 0.5 | 5.47 | 3.62 | 586 | 0.0596 | 4,727.77 | 0.954 |
| 0.55 | 5.30 | 3.69 | 582 | 0.0579 | 4,942.60 | 0.971 |
| 0.6 | 5.98 | 3.72 | 584 | 0.0586 | 5,679.40 | 0.982 |
| 0.65 | 5.95 | 3.80 | 586 | 0.0596 | 5,393.22 | 0.802 |
| 0.7 | 8.95 | 4.03 | 584 | 0.0744 | 8,489.62 | 0.802 |
| 0.75 | 6.42 | 4.00 | 450 | 0.0659 | 4,996.23 | 0.886 |

Reading:

- `entry.min_technical_score = 4` is a narrow spike (adjacent ratio 0.09): 3 is nearly as good
  on out-of-sample average R but loses money out-of-sample, and 5 collapses to 0.0055R. The
  setting sits on a cliff, not a plateau.
- `exit.stop_atr_multiple = 2.0` is on a wide plateau (0.636): the whole 1.5 to 3.0 range keeps
  out-of-sample average R positive, and tighter stops score better in this sample.
- `per_trade.risk_pct = 0.5` is on a wide plateau (0.954). Above 0.6, drawdown rises above the
  baseline (3.80% to 4.03% versus 3.62%) for a return that is not higher in every case.

## 4. Odds check (informational; add to the decision record)

Candidate TLT (latest closed trade in the replay): entry 82.26 USD, stop 80.71 USD (1.89%
risk), target +2.0R (3.77%) within 4 sessions. Bootstrapped 1,000 times from this stock's own
732 daily returns: reached the target first 1.00% of the time, stopped out first 14.60%,
neither in 84.40%.

Reading: on this stock's own volatility, +2R inside 4 sessions is rare. Most trades end
neither at the stop nor at +2R in that window, which matches the replay's time_stop exit being
the most common exit (321 of 586 trades).

## 5. Drawdown ladder

The 2% step (`risk_multiplier x 0.5`) applied on 254 of 740 sessions. Two reporting-only
alternatives were rerun end to end (same rules, modified ladder logic; no config file touched):

| Alternative | Return % | Max DD % | Trades | Sessions with 2% step |
|---|---|---|---|---|
| (a) 2% step stays latched until drawdown recovers below 1% | 4.73 | 3.59 | 582 | 201 |
| (b) no 2% step, 4% and 6% kept | 7.92 | 3.96 | 591 | 0 |

Reading: removing the 2% step raises the return (7.92% versus 5.47%) and raises drawdown
(3.96% versus 3.62%); latching it longer lowers the return and lowers drawdown slightly. These
are reports, not proposals: the ladder is under `limits`-class protection and is never changed
without the explicit approval phrase.

## 6. Replay breakdowns

### Regime at entry

| Group | Trades | Win rate % | Avg R | P&L USD |
|---|---|---|---|---|
| above_both | 438 | 49.09 | 0.0235 | 1,925.81 |
| above_one | 122 | 50.00 | 0.1059 | 2,374.90 |
| below_both | 26 | 50.00 | 0.2809 | 1,169.87 |

### Technical score

| Group | Trades | Win rate % | Avg R | P&L USD |
|---|---|---|---|---|
| 4 | 412 | 49.76 | 0.0706 | 3,979.04 |
| 5 | 174 | 48.28 | 0.0083 | 1,491.54 |

### Exit type

| Group | Trades | Win rate % | Avg R | P&L USD |
|---|---|---|---|---|
| regime_off | 99 | 48.48 | 0.1839 | 4,359.73 |
| stop | 166 | 41.57 | 0.0692 | 1,388.13 |
| time_stop | 321 | 53.58 | 0.0026 | -277.28 |

No partial or trail exits occurred in this sample.

### Cluster

| Group | Trades | Win rate % | Avg R | P&L USD |
|---|---|---|---|---|
| ai_megacap | 173 | 47.40 | -0.0332 | -2,009.42 |
| broad_index | 35 | 48.57 | -0.0967 | -938.78 |
| consumer | 87 | 45.98 | 0.0210 | -110.83 |
| defensive_assets | 69 | 52.17 | 0.2393 | 3,040.98 |
| energy_industrial | 104 | 50.96 | 0.1260 | 3,042.37 |
| financials | 62 | 58.06 | 0.2156 | 2,802.97 |
| health | 56 | 44.64 | -0.0921 | -356.72 |

Reading: the P&L is carried by defensive_assets, energy_industrial and financials; ai_megacap is
the worst cluster by both trades and P&L, which is where the largest share of the sample sits.

## 7. Coach gate

`scripts/robustness.py` writes `logs/robustness/gate.json`: one entry per tested value with
pooled out-of-sample average R, OOS P&L, max drawdown and plateau ratio. A value passes only if
it is not worse than the current value on all three (average R, P&L, max drawdown) and its
plateau ratio is at least 0.5. `scripts/post_mortem.py` can only draft a change that the gate
passes; a refusal is written as ` ```yaml coach_refused ` in the post-mortem and appended to
`memory/CHANGELOG.md` with the reason. Missing or unmatched evidence fails closed (tested).

| Key | Value | OOS avg R | OOS P&L | Max DD % | Plateau ratio | Gate |
|---|---|---|---|---|---|---|
| entry.min_technical_score | 3 | 0.0522 | -1,442.15 | 4.19 | 0.876 | FAIL |
| entry.min_technical_score | 4 | 0.0596 | 4,727.77 | 3.62 | 0.092 | FAIL |
| entry.min_technical_score | 5 | 0.0055 | -464.55 | 3.86 | 0.092 | FAIL |
| exit.stop_atr_multiple | 1.5 | 0.1094 | 7,847.48 | 3.42 | 0.857 | PASS |
| exit.stop_atr_multiple | 1.75 | 0.0937 | 8,555.17 | 3.20 | 0.636 | PASS |
| exit.stop_atr_multiple | 2.0 | 0.0596 | 4,727.77 | 3.62 | 0.636 | PASS |
| exit.stop_atr_multiple | 2.25 | 0.0484 | 3,567.59 | 3.63 | 0.812 | FAIL |
| exit.stop_atr_multiple | 2.5 | 0.0493 | 5,692.15 | 3.40 | 0.684 | FAIL |
| exit.stop_atr_multiple | 2.75 | 0.0337 | 3,640.56 | 3.47 | 0.684 | FAIL |
| exit.stop_atr_multiple | 3.0 | 0.0230 | 87.32 | 3.09 | 0.684 | FAIL |
| per_trade.risk_pct | 0.25 | 0.0497 | 3,129.11 | 3.79 | 0.873 | FAIL |
| per_trade.risk_pct | 0.3 | 0.0433 | 3,241.10 | 3.81 | 0.643 | FAIL |
| per_trade.risk_pct | 0.35 | 0.0674 | 5,131.56 | 3.19 | 0.643 | PASS |
| per_trade.risk_pct | 0.4 | 0.0550 | 2,085.65 | 3.23 | 0.816 | FAIL |
| per_trade.risk_pct | 0.45 | 0.0625 | 5,059.29 | 3.50 | 0.879 | PASS |
| per_trade.risk_pct | 0.5 | 0.0596 | 4,727.77 | 3.62 | 0.954 | PASS |
| per_trade.risk_pct | 0.55 | 0.0579 | 4,942.60 | 3.69 | 0.971 | FAIL |
| per_trade.risk_pct | 0.6 | 0.0586 | 5,679.40 | 3.72 | 0.982 | FAIL |
| per_trade.risk_pct | 0.65 | 0.0596 | 5,393.22 | 3.80 | 0.802 | FAIL |
| per_trade.risk_pct | 0.7 | 0.0744 | 8,489.62 | 4.03 | 0.802 | FAIL |
| per_trade.risk_pct | 0.75 | 0.0659 | 4,996.23 | 4.00 | 0.886 | FAIL |

The only change post-mortem can currently propose is `entry.min_technical_score 4 -> 5` (its
own trigger: score-4 entries average negative R once the sample is large enough). The gate
refuses that change: out-of-sample average R falls from 0.0596 to 0.0055, P&L falls from
4,727.77 to -464.55 USD, drawdown rises from 3.62% to 3.86%, and the value sits on a cliff.

## Verdict

Thin edge, not proven. 586 closed trades over 740 sessions returned 5.47% at 3.62% max
drawdown, average 0.0521R per trade. Reshuffling the same trades keeps the return fixed but
puts median drawdown at 4.48% and the worst of 1,000 orders at 10.16% (2.81x the original);
100.00% of orders touch the 2% step, 12.80% touch 6%. Walk-forward: the sign of average R held
in 7 of 15 windows; pooled out-of-sample 0.0596R over 504 trades.

Plain English: the desk makes a little money per trade, and the drawdown we actually saw was
kinder than the typical ordering of the same trades. The edge is not stable window to window.
The current settings are on a plateau for the stop distance and for risk per trade, but not for
the entry score. Nothing here justifies a parameter change, and the one change post-mortem
could propose is refused by the gate.

## What these numbers do NOT prove

- **Sample size and overlap.** 586 trades over 15 walk-forward windows is 18 to 43 trades per
  out-of-sample window, and the windows overlap in training data. Seven of 15 is not
  statistically distinguishable from a coin flip at this size; treat the walk-forward result as
  "unstable", not as "half the time it works".
- **One regime sample.** 2023-12 to 2026-11 is one stretch of US market history with a handful
  of drawdowns. Nothing here says how the rules behave in a crash, a prolonged chop, or a
  high-volatility regime that this sample does not contain well.
- **One universe.** 33 tickers chosen for this competition, daily bars only. Results are
  conditional on that list; they say nothing about other symbols, intraday behaviour, or
  liquidity beyond what the replay's fills assume.
- **Replay assumptions are the model.** Stops are evaluated on daily lows with the configured
  gap filter, entries fill at the next open, fees are the configured model, and no slippage
  beyond that is simulated. Real fills, halts, and partial sessions can be worse.
- **Monte Carlo is not a forecast.** Reshuffling assumes trades are independent draws from the
  same distribution. They are not: they share a regime, clusters and overlapping positions, so
  the true tail is probably worse than the reshuffle shows. The reshuffle also cannot change
  how many trades exist; it only reorders 586 known outcomes.
- **Walk-forward is a stability check, not a fitting test.** The rules were not fitted, so the
  in-sample half is not "learned" — a low sign-hold count measures noise in the edge, not
  overfitting of a fitting procedure.
- **Sensitivity is one-at-a-time.** Each value was tested with everything else fixed. It does
  not explore interactions (stop distance and risk per trade together, score and regime), and
  the plateau ratio is computed from the pooled out-of-sample trades of each run with all the
  overlap caveats above.
- **The odds check is conditional.** It resamples each stock's own daily returns assuming
  independence and identical distribution, ignores the desk's actual exit rules (breakeven,
  partial, trailing, time stop) and ignores costs. It is a rough shape of the risk, not a
  probability for this trade.
- **The gate is a filter, not evidence of an edge.** It can only refuse changes for which
  evidence was generated; a value that passes is "not worse on this sample", not "better".

---

## Exit study

This section supersedes the ladder alternatives in §5 and the headline baseline numbers above: the 2% drawdown rung was removed on 2026-11-17 with the explicit approval phrase, so the baseline here is the post-change config. Reporting only; this study changed no config. Capture `data/market_data/2026-11-17-robustness` (740 closed sessions, last closed 2026-11-16). Current exits:

| Setting | Value |
|---|---|
| `time_stop.sessions` | 4 |
| `time_stop.min_r` | 0.5 |
| `partial.at_r` | 2.0 |
| `breakeven_at_r` | 1.0 |

Current exits: 591 trades, win rate 50.25%, average 0.0546R, return 7.92%, max drawdown 3.96%, return/drawdown 2.00, fees 1,216.36 USD, pooled out-of-sample 0.0614R over 508 trades, sign held in 8/15 windows.

Plateau ratio is the existing test on pooled out-of-sample average R: the smallest adjacent-step similarity. At least 0.5 is a plateau; below 0.5 is a spike.

### time_stop.sessions

| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD | OOS avg R | OOS sign windows | Plateau ratio |
|---|---|---|---|---|---|---|---|---|---|---|
| 4 | 591 | 50.25 | 0.0546 | 7.92 | 3.96 | 2.00 | 1,216.36 | 0.0614 | 8/15 | 0.871 |
| 6 | 512 | 49.02 | 0.0507 | 8.00 | 3.84 | 2.08 | 1,059.04 | 0.0535 | 8/15 | 0.000 |
| 8 | 101 | 45.54 | 0.0637 | 2.23 | 4.91 | 0.45 | 214.31 | -0.1218 | 1/2 | 0.000 |
| 10 | 436 | 47.71 | 0.0945 | 14.25 | 3.59 | 3.97 | 916.74 | 0.0835 | 9/15 | 0.000 |

Note: at `8`, the 4% rung fired on 551 sessions; the last entry was 2024-09-05. With no open positions left, the book stayed flat while drawdown remained above 4%, so the rung kept new entries blocked.

### time_stop.min_r

| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD | OOS avg R | OOS sign windows | Plateau ratio |
|---|---|---|---|---|---|---|---|---|---|---|
| 0.5 | 591 | 50.25 | 0.0546 | 7.92 | 3.96 | 2.00 | 1,216.36 | 0.0614 | 8/15 | 0.674 |
| 0.25 | 538 | 46.47 | 0.0394 | 3.87 | 3.91 | 0.99 | 1,113.70 | 0.0414 | 8/15 | 0.477 |
| 0.0 | 461 | 39.91 | 0.0992 | 13.33 | 3.99 | 3.34 | 970.43 | 0.0868 | 10/15 | 0.477 |

### partial.at_r

| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD | OOS avg R | OOS sign windows | Plateau ratio |
|---|---|---|---|---|---|---|---|---|---|---|
| 2.0 | 591 | 50.25 | 0.0546 | 7.92 | 3.96 | 2.00 | 1,216.36 | 0.0614 | 8/15 | 0.887 |
| 1.5 | 591 | 50.25 | 0.0612 | 9.56 | 3.93 | 2.43 | 1,241.13 | 0.0692 | 8/15 | 0.887 |
| 1.0 | 591 | 50.25 | 0.0532 | 8.30 | 3.47 | 2.39 | 1,268.84 | 0.0624 | 8/15 | 0.902 |

### breakeven_at_r

| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD | OOS avg R | OOS sign windows | Plateau ratio |
|---|---|---|---|---|---|---|---|---|---|---|
| 1.0 | 591 | 50.25 | 0.0546 | 7.92 | 3.96 | 2.00 | 1,216.36 | 0.0614 | 8/15 | 0.995 |
| 0.75 | 592 | 50.17 | 0.0553 | 8.07 | 3.90 | 2.07 | 1,218.35 | 0.0617 | 8/15 | 0.995 |

### Best combination

Values: `{"breakeven_at_r": 0.75, "partial.at_r": 1.5, "time_stop.min_r": 0.0, "time_stop.sessions": 10}`.

| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD | OOS avg R | OOS sign windows | Plateau ratio |
|---|---|---|---|---|---|---|---|---|---|---|
| {"breakeven_at_r": 0.75, "partial.at_r": 1.5, "time_stop.min_r": 0.0, "time_stop.sessions": 10} | 388 | 44.59 | 0.1704 | 23.98 | 3.62 | 6.62 | 867.76 | 0.1390 | 10/15 | time_stop.sessions=0.000, time_stop.min_r=0.477, partial.at_r=0.887, breakeven_at_r=0.995 |

Factor plateaus for the changed factors: `time_stop.sessions` 0.000, `time_stop.min_r` 0.477, `partial.at_r` 0.887, `breakeven_at_r` 0.995.

### Part 1 effect on the Monte Carlo

Same seed (20261117), 1,000 reshuffles, trade set before and after the ladder change.

| Metric | Before (2% rung kept) | After (2% rung removed) |
|---|---|---|
| Closed trades | 586 | 591 |
| Return % | 5.47 | 7.92 |
| Original max drawdown % | 3.62 | 3.96 |
| Drawdown median % | 4.48 | 4.72 |
| Drawdown 5th pct % | 3.04 | 3.12 |
| Drawdown 95th pct % | 7.05 | 7.11 |
| Drawdown worst % | 10.16 | 9.61 |
| 4% reached, share of runs % | 69.00 | 74.50 |
| 6% reached, share of runs % | 12.80 | 15.80 |

### Verdict

**no change supported.**
The best combination fails: spike on `time_stop.sessions` (ratio 0.000), `time_stop.min_r` (ratio 0.477).

Single-factor variants that individually meet the same no-worse and plateau tests (tested one factor at a time, not as the combination, not adopted): `partial.at_r` = 1.5 (OOS 0.0692R, max DD 3.93%, plateau 0.887); `partial.at_r` = 1.0 (OOS 0.0624R, max DD 3.47%, plateau 0.902); `breakeven_at_r` = 0.75 (OOS 0.0617R, max DD 3.90%, plateau 0.995).

Near miss (fails only the max-drawdown test, but beats the current exits on both out-of-sample average R and return/max-drawdown; not adopted):

| Variant | Value | OOS avg R | Max DD % | Return % | Return/DD | Plateau ratio |
|---|---|---|---|---|---|---|
| `time_stop.min_r` | 0.0 | 0.0868 | 3.99 | 13.33 | 3.34 | 0.477 |

Reproduce with:

```
.venv/Scripts/python.exe scripts/exit_study.py --md-out logs/robustness/exit-study.md
```

Raw results: `logs/robustness/exits-2026-11-16.json`.

---

## Exit study after Part A: cooldown and recovery

Part A (2026-11-17) added a two-session cooldown and a half-size recovery phase to the 4% drawdown rung, cleared at 2% drawdown. The flat-book trap reported in the section above is gone: after the cooldown, entries resume at half size even while drawdown is still at or above 4%. This section reruns the same four factors, the same no-worse and plateau tests, and adds every multi-factor combination of the variants that pass individually. Reporting only; this study changed no config. Same capture and current exits as above.

The baseline is unchanged (591 trades, average 0.0546R, return 7.92%, max drawdown 3.96%, pooled out-of-sample 0.0614R over 508 trades, sign held in 8/15 windows) because the current exits never reach 4% drawdown on this capture. Only the `time_stop.sessions` rows move, because that factor produces the drawdown that trips the rung.

### time_stop.sessions

| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD | OOS avg R | OOS sign windows | Plateau ratio |
|---|---|---|---|---|---|---|---|---|---|---|
| 4 | 591 | 50.25 | 0.0546 | 7.92 | 3.96 | 2.00 | 1,216.36 | 0.0614 | 8/15 | 0.871 |
| 6 | 512 | 49.02 | 0.0507 | 8.00 | 3.84 | 2.08 | 1,059.04 | 0.0535 | 8/15 | 0.767 |
| 8 | 455 | 47.69 | 0.0869 | 13.60 | 4.91 | 2.77 | 951.39 | 0.0697 | 9/15 | 0.767 |
| 10 | 436 | 47.71 | 0.0945 | 14.25 | 3.59 | 3.97 | 916.74 | 0.0835 | 9/15 | 0.834 |

Note: at `8`, drawdown reached 4% or more on 110 sessions; the last entry was 2026-11-05.

`time_stop.min_r`, `partial.at_r` and `breakeven_at_r` are unchanged from the section above: none of their values causes a 4% drawdown, so Part A cannot affect them.

### Multi-factor combinations

Every combination of the single-factor variants that passed both tests, using at most one value per factor.

| Values | Trades | Return % | Max DD % | OOS avg R | OOS P&L USD | Factor plateaus | No worse |
|---|---|---|---|---|---|---|---|
| {"breakeven_at_r": 0.75, "partial.at_r": 1.5} | 592 | 9.68 | 3.88 | 0.0695 | 9,321.37 | breakeven_at_r=0.995, partial.at_r=0.887 | yes |
| {"breakeven_at_r": 0.75, "partial.at_r": 1.0} | 592 | 8.43 | 3.42 | 0.0627 | 8,436.89 | breakeven_at_r=0.995, partial.at_r=0.902 | yes |
| {"breakeven_at_r": 0.75, "time_stop.sessions": 10} | 436 | 14.54 | 3.59 | 0.0852 | 10,555.07 | breakeven_at_r=0.995, time_stop.sessions=0.834 | yes |
| {"partial.at_r": 1.5, "time_stop.sessions": 10} | 436 | 16.08 | 3.47 | 0.0973 | 12,261.87 | partial.at_r=0.887, time_stop.sessions=0.834 | yes |
| {"partial.at_r": 1.0, "time_stop.sessions": 10} | 436 | 13.92 | 3.77 | 0.0863 | 10,685.18 | partial.at_r=0.902, time_stop.sessions=0.834 | yes |
| {"breakeven_at_r": 0.75, "partial.at_r": 1.5, "time_stop.sessions": 10} | 436 | 16.34 | 3.47 | 0.0989 | 12,510.44 | breakeven_at_r=0.995, partial.at_r=0.887, time_stop.sessions=0.834 | yes |
| {"breakeven_at_r": 0.75, "partial.at_r": 1.0, "time_stop.sessions": 10} | 436 | 14.19 | 3.77 | 0.0880 | 10,947.52 | breakeven_at_r=0.995, partial.at_r=0.902, time_stop.sessions=0.834 | yes |

### Best combination

Values: `{"breakeven_at_r": 0.75, "partial.at_r": 1.5, "time_stop.sessions": 10}`.

| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD | OOS avg R | OOS sign windows | Plateau ratio |
|---|---|---|---|---|---|---|---|---|---|---|
| {"breakeven_at_r": 0.75, "partial.at_r": 1.5, "time_stop.sessions": 10} | 436 | 47.94 | 0.1071 | 16.34 | 3.47 | 4.71 | 954.37 | 0.0989 | 11/15 | breakeven_at_r=0.995, partial.at_r=0.887, time_stop.sessions=0.834 |

Factor plateaus for the changed factors: `breakeven_at_r` 0.995, `partial.at_r` 0.887, `time_stop.sessions` 0.834.

### Part A effect on the Monte Carlo

Same seed (20261117), 1,000 reshuffles, trade set before and after the cooldown/recovery keys were added to the 4% rung. The sets are identical because the baseline exits never reach the rung.

| Metric | Before (4% rung blocks only) | After (cooldown + recovery) |
|---|---|---|
| Closed trades | 591 | 591 |
| Return % | 7.92 | 7.92 |
| Original max drawdown % | 3.96 | 3.96 |
| Drawdown median % | 4.72 | 4.72 |
| Drawdown 5th pct % | 3.12 | 3.12 |
| Drawdown 95th pct % | 7.11 | 7.11 |
| Drawdown worst % | 9.61 | 9.61 |
| 4% reached, share of runs % | 74.50 | 74.50 |
| 6% reached, share of runs % | 15.80 | 15.80 |

### Verdict

A supported combination exists: `breakeven_at_r` = 0.75, `partial.at_r` = 1.5, `time_stop.sessions` = 10. It is no worse out-of-sample on average R, P&L and max drawdown, and every factor it changes sits on a plateau (ratio at least 0.5). It is not adopted here; adopting it is a separate config change under the usual approval rules.

Single-factor variants that individually meet the same no-worse and plateau tests (also the building blocks for the multi-factor combinations; not adopted): `time_stop.sessions` = 10 (OOS 0.0835R, max DD 3.59%, plateau 0.834); `partial.at_r` = 1.5 (OOS 0.0692R, max DD 3.93%, plateau 0.887); `partial.at_r` = 1.0 (OOS 0.0624R, max DD 3.47%, plateau 0.902); `breakeven_at_r` = 0.75 (OOS 0.0617R, max DD 3.90%, plateau 0.995).

Near misses (fail only the max-drawdown test, but beat the current exits on both out-of-sample average R and return/max-drawdown; not adopted):

| Variant | Value | OOS avg R | Max DD % | Return % | Return/DD | Plateau ratio |
|---|---|---|---|---|---|---|
| `time_stop.sessions` | 8 | 0.0697 | 4.91 | 13.60 | 2.77 | 0.767 |
| `time_stop.min_r` | 0.0 | 0.0868 | 3.99 | 13.33 | 3.34 | 0.477 |

Reproduce with:

```
.venv/Scripts/python.exe scripts/exit_study.py --md-out logs/robustness/part-a-exit-study.md --json-out logs/robustness/exits-part-a-2026-11-16.json
```

Raw results: `logs/robustness/exits-part-a-2026-11-16.json`.
