# Replay report: US Trend Desk, last 120 committed sessions

- Config: `config/strategy.yaml` + `config/risk.yaml`, version `2.0-ad291e5f` (unchanged).
- Data: committed capture `<workspace>/data/market_data/2026-11-17` (`snapshot.txt` + `klines/*.txt`).
- Window: **2026-05-27 → 2026-11-13** (120 sessions).
- Evaluated: **70** sessions. **50** sessions skipped: `missing` — SPY has fewer than 50 bars.
- Execution model: decisions on the daily close; entries and rule-based exits fill at the next open; synthetic stops are honoured on the daily low (gap-through fills at the open).
- Costs: US$0.99 per order + US$0.000166 per share sold, exactly as `config/strategy.yaml`.

## Headline

| Metric | Value |
|---|---|
| Closed trades | 45 |
| Win rate (net of fees) | 42.22% |
| Average R (net of fees) | -0.04 |
| Expectancy per trade | -22.58 USD |
| Net P&L (closed + open marks) | -868.19 USD |
| Return on starting equity | -0.87% |
| Fees paid | 96.38 USD |
| Max drawdown (daily closes) | 2.44% |
| Worst day | -0.57% on 2026-08-21 |
| Best day | 0.71% on 2026-08-20 |
| Average exposure, all 120 sessions | 15.84% |
| Average exposure, 70 evaluated sessions | 27.15% |
| Max exposure | 68.96% |
| Sessions with zero open positions (all) | 55 of 120 |
| Sessions with zero open positions (evaluated) | 5 of 70 |
| Entry fills (BUY orders) | 46 |
| Entry approvals (after the risk guard) | 50 |
| Entries cancelled by the 1-ATR gap filter | 4 |
| Open positions at the end | 1 |

The all-sessions exposure average is diluted by the 50 warm-up sessions, which hold no positions by construction; the evaluated-session average is the comparable figure. Max exposure is the peak mark-to-market, not a limit breach.

## Results by market

| Market | Trades | Win rate | Avg R | Expectancy USD |
|---|---|---|---|---|
| US | 45 | 42.22% | -0.04 | -22.58 |

Every instrument in the universe is US-listed, so the by-market split has one row. The desk never traded another market.

### By exit type

| Exit type | Trades | Win rate | Avg R | Expectancy USD |
|---|---|---|---|---|
| regime_off | 21 | 47.62% | 0.16 | 51.55 |
| stop | 19 | 31.58% | -0.26 | -96.95 |
| time_stop | 5 | 60.00% | -0.07 | -51.32 |

### By symbol

| Symbol | Trades | Win rate | Avg R | Expectancy USD |
|---|---|---|---|---|
| AAPL | 3 | 0.00% | -0.43 | -117.00 |
| AMD | 1 | 100.00% | 0.68 | 153.57 |
| AMZN | 1 | 0.00% | -0.99 | -241.26 |
| AVGO | 1 | 0.00% | -0.92 | -458.97 |
| CAT | 1 | 0.00% | -0.62 | -289.52 |
| COST | 1 | 0.00% | -1.00 | -342.75 |
| GLD | 2 | 50.00% | 0.08 | 21.30 |
| HD | 1 | 0.00% | -0.87 | -417.57 |
| LLY | 3 | 100.00% | 0.24 | 70.89 |
| MSFT | 2 | 0.00% | -0.85 | -339.78 |
| NFLX | 1 | 0.00% | -0.81 | -404.21 |
| NVDA | 2 | 0.00% | -0.41 | -164.02 |
| QQQ | 1 | 100.00% | 1.30 | 320.40 |
| TLT | 1 | 100.00% | 0.24 | 50.99 |
| TSLA | 1 | 0.00% | -0.05 | -23.68 |
| UNH | 1 | 0.00% | -0.08 | -19.03 |
| V | 4 | 75.00% | 0.47 | 133.31 |
| WMT | 1 | 100.00% | 1.85 | 730.55 |
| XLE | 4 | 75.00% | -0.07 | 9.85 |
| XLF | 1 | 0.00% | -0.17 | -42.03 |
| XLK | 3 | 33.33% | 0.31 | 49.85 |
| XLP | 2 | 0.00% | -0.77 | -189.50 |
| XLV | 3 | 33.33% | -0.01 | 19.10 |
| XLY | 1 | 0.00% | -0.87 | -270.10 |
| XOM | 3 | 100.00% | 0.75 | 313.45 |

## Regime

SPY on the decision close vs its 20/50-day SMAs, from `signal_engine.regime`.

| Regime | Sessions | Entries filled | Entries approved |
|---|---|---|---|
| above_both | 34 | 24 | 25 |
| above_one | 18 | 20 | 23 |
| below_both | 18 | 2 | 2 |
| missing | 50 | 0 | 0 |
| **total** | **120** | **46** | **50** |

The 50 `missing` sessions are the first part of the window: the committed SPY series has 120 bars, and the regime filter needs 50. Those sessions place no orders in the live code either (`run_cycle` stops on missing data). Entries are attributed to the regime on the decision close, one session before the fill.

## Rule firing, `config/risk.yaml`

Counts are firings by the real `risk_guard.assess` / `evaluate`; a session where a rule fires once counts once. The denominator is shown per rule.

| Rule | Fired | Denominator | Share | Note |
|---|---|---|---|---|
| `limits.max_position_pct` | 17 | entry proposals (125) | 13.6% |  |
| `limits.max_sector_pct` | 0 | entry proposals (125) | 0.0% | **never fired** |
| `limits.max_cluster_positions` | 63 | entry proposals (125) | 50.4% | **fired on more than half** |
| `limits.max_positions` | 12 | entry proposals (125) | 9.6% |  |
| `limits.min_cash_pct` | 0 | entry proposals (125) | 0.0% | **never fired** |
| `limits.max_portfolio_heat_pct` | 0 | entry proposals (125) | 0.0% | **never fired** |
| `limits.min_order_notional_usd` | 0 | entry proposals (125) | 0.0% | **never fired** |
| `limits.max_order_notional_usd` | 2 | entry proposals (125) | 1.6% |  |
| `limits.max_orders_per_day` | 0 | entry proposals (125) | 0.0% | **never fired** |
| `limits.max_price_deviation_pct` | 0 | entry proposals (125) | 0.0% | **never fired** |
| `competition_rules.account` | 0 | all proposals (157) | 0.0% | **never fired** |
| `competition_rules.instruments` | 0 | all proposals (157) | 0.0% | **never fired** |
| `competition_rules.never` | 0 | all proposals (157) | 0.0% | **never fired** |
| `drawdown_ladder[0]: day_pnl <= -1.5%` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `drawdown_ladder[1]: dd >= 4%` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `drawdown_ladder[2]: dd >= 6%` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `control_states.RUN` | 70 | assess calls (70) | 100.0% | state, not a gate |
| `control_states.HALT` | 0 | entry proposals (125) | 0.0% | **never fired** |
| `control_states.FROZEN` | 0 | all proposals (157) | 0.0% | **never fired** |
| `kill_switches.drawdown` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `kill_switches.integrity: mcp_errors_in_run >= 3` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `kill_switches.integrity: SPY quote or half the universe stale` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `kill_switches.integrity: broker_positions != ledger` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `kill_switches.integrity: account is not the competition account` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `kill_switches.manual: HALT` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `kill_switches.manual: FROZEN` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `invalidation[0]: SPY below both moving averages` | 18 | evaluated sessions (70) | 25.7% |  |
| `invalidation[1]: closed_trades >= 8 and win_rate < 30% and avg_r < 0` | 0 | evaluated sessions (70) | 0.0% | **never fired** |
| `invalidation[2]: abs(daily return) > 1.2% for 3 sessions running` | 0 | evaluated sessions (70) | 0.0% | **never fired** |

Always applied, not gates: `per_trade.sizing` (called on every entry by `size_entry`), `runtime.risk_multiplier` (observed range 1.00–1.00), and `runtime.risk_multiplier_floor` (binds only if the observed range reaches 0.25). `coach_fence` is not a runtime rule; it constrains post-mortem edits.

## Rule firing, entry screen (`config/strategy.yaml`)

Every universe ticker gets a row on every evaluated session: 2310 ticker-session rows in total.

| Rule | Fired | Denominator | Share | Note |
|---|---|---|---|---|
| `entry.min_technical_score` | 1766 | ticker-session rows (2310) | 76.5% | **fired on more than half** |
| `already_held` | 244 | ticker-session rows (2310) | 10.6% |  |
| `regime.below_both` | 103 | ticker-session rows (2310) | 4.5% |  |
| `entry.max_new_positions_per_run` | 48 | ticker-session rows (2310) | 2.1% |  |
| `entry.reentry_cooldown_sessions` | 24 | ticker-session rows (2310) | 1.0% |  |
| `entry.max_gap_atr` | 4 | approved entry orders (50) | 8.0% |  |

## Flags

**Rules that never fired:**

- `limits.max_sector_pct` — no entry proposal reached this cap; a tighter gate or cap decided first
- `limits.min_cash_pct` — no entry proposal reached this cap; a tighter gate or cap decided first
- `limits.max_portfolio_heat_pct` — no entry proposal reached this cap; a tighter gate or cap decided first
- `limits.min_order_notional_usd` — no entry proposal reached this cap; a tighter gate or cap decided first
- `limits.max_orders_per_day` — no session came close to 30 submitted orders
- `limits.max_price_deviation_pct` — every order limit was set 0.2% from the same decision close, so the 2% cap was never approached
- `competition_rules.account` — every proposal targeted the competition paper account
- `competition_rules.instruments` — every proposed instrument was in the universe and passed price/market-cap/status
- `competition_rules.never` — no reset or fund-restore intent was ever proposed
- `drawdown_ladder[0]: day_pnl <= -1.5%` — no session lost 1.5% or more on the day (worst day -0.57%)
- `drawdown_ladder[1]: dd >= 4%` — drawdown never reached 4% (max 2.44%)
- `drawdown_ladder[2]: dd >= 6%` — drawdown never reached 6% (max 2.44%)
- `control_states.HALT` — the control state never left RUN, so no entry was rejected for HALT
- `control_states.FROZEN` — the control state never left RUN
- `kill_switches.drawdown` — drawdown never reached 6% (max 2.44%)
- `kill_switches.integrity: mcp_errors_in_run >= 3` — no MCP error, stale feed, broker mismatch or wrong account in a deterministic replay
- `kill_switches.integrity: SPY quote or half the universe stale` — no MCP error, stale feed, broker mismatch or wrong account in a deterministic replay
- `kill_switches.integrity: broker_positions != ledger` — no MCP error, stale feed, broker mismatch or wrong account in a deterministic replay
- `kill_switches.integrity: account is not the competition account` — no MCP error, stale feed, broker mismatch or wrong account in a deterministic replay
- `kill_switches.manual: HALT` — no human HALT/FROZEN in state/CONTROL.md
- `kill_switches.manual: FROZEN` — no human HALT/FROZEN in state/CONTROL.md
- `invalidation[1]: closed_trades >= 8 and win_rate < 30% and avg_r < 0` — fewer than 8 closed trades with a losing sample, or the sample was not losing (45 trades, win rate 42.22%)
- `invalidation[2]: abs(daily return) > 1.2% for 3 sessions running` — no three consecutive sessions with |daily return| > 1.2%

**Rules that fired on more than half of their candidates:**

- `limits.max_cluster_positions` — 63/125 (50.4%) of entry proposals.

In the entry screen:

- `entry.min_technical_score` — 1766/2310 (76.5%).

## Findings

Evidence only. No file under `config/` was edited; no parameter was changed. The numbers below come from this run or from the cited source lines.

### Code bugs (fixed)

1. **Risk multiplier source.** `risk_guard.assess` recomputes the effective multiplier on every call from current state (probation x drawdown ladder x invalidation), floored at `runtime.risk_multiplier_floor`. That Assessment value is the only input to sizing. The copy `run_cycle` writes to the ledger is a record that is never read back, and `docs/SPEC.md` now says so. Observed range in this replay: 1.00–1.00.
2. **`invalidation[0]` is enforced in `assess` as well as the screen.** On a below-both session `evaluate` now rejects a non-defensive buy with `invalidation[0]`, and resizes a defensive buy that was not already sized with the regime multiplier to half size. The screen's `regime.below_both` skip remains the first gate, so replay behaviour is unchanged: 18 below-both sessions, 2 defensive buys filled. A caller that bypassed the screen would now be refused.
3. **`kill_switches.drawdown`'s "cancel entry orders" flag is consumed.** `run_cycle` cancels pending entry orders on a kill, exits every position in the same run when the run can place orders, and queues the exit (`ledger.flatten_pending`) only when the market is closed or an exit does not fill. Latent in this window because dd peaked at 2.44% and the 6% kill never fired; both branches are covered by end-to-end tests.
4. **A trailing stop is not compared with the close that raised it.** `exits.plan_exits` compares the close with the stop that was in force before the bar, then updates the stop. Not observed in this window; it needs a reversal wider than the trailing distance inside one session.

### Rule flags (no change made)

- `entry.min_technical_score` skipped 1,766 of 2,310 ticker-session rows (76.5%). The screen is meant to be selective; this is flagged because it is the one screen rule above half. No change made.
- `invalidation[1]` (8+ closed trades, win rate < 30%, average R < 0) was active in 0 sessions and `evaluate` rejected 0 entry proposals under it. It did not turn into a control-state change; the rule says "escalate to human", which is a report flag (`Assessment.escalate`), not HALT or FROZEN.
- 23 rules in `risk.yaml` never fired (listed above). Most are structurally unreachable in this replay: no reset/fund-restore intent, no foreign account, no MCP error or stale feed, no human control state, drawdown below 4%, no 1.5% day, and orders far from the 30/day and 2% price caps. The catalyst-driven rules cannot fire because the capture has no historical catalysts or earnings dates (neutral score 0, no blackout).
- `limits.max_sector_pct`, `min_cash_pct` and `max_portfolio_heat_pct` never bound while `max_cluster_positions` rejected 63 proposals: the cluster cap and the position count are tighter than the sector, cash and heat caps for this universe.

### Data caveat

The capture was taken on 2026-11-16 at 13:26 ET, mid-session, so its last kline bar (2026-11-16) was still forming and differed between the two kline pulls. Fourteen tickers had two kline files; every overlapping OHLCV bar through 2026-11-13 matched exactly, so the redundant shorter files were deleted. The kept files still contain the unfinished 2026-11-16 bar, and the loader never reads past `last_closed_session` (2026-11-13). A net R below -1 occurs when the next open gaps through the exit level or when fees exceed the remaining cushion (XLV -1.11R on a stop; XLP -1.32R on a regime exit). That is the fill model as specified, not a bug.

## Data integrity findings

- The committed capture ends at the closed session **2026-11-13**. The loader drops any bar dated after it, so no signal, screen or replay session can see a bar for a session that has not closed.
- The loader fails on any ticker with more than one kline file, so a duplicate snapshot cannot creep back into the capture unnoticed.

- Warm-up: 8 tickers have fewer than 170 bars, so their indicator seeds start inside or at the edge of the replay window: IWM (119), SPY (119), TLT (119), XLF (119), XLI (119), XLK (119), XLP (119), XLY (119).
- SPY has 119 bars, which is why 50 sessions have a `missing` regime and are not evaluated.
- Ignored kline files outside the universe: `moomoo_quote_history_kline_4708ccc5d64c.txt`.

## Open positions at the end

| Ticker | Shares | Entry | Stop | Entry date | R at last close |
|---|---|---|---|---|---|
| XLU | 204 | 43.31 | 42.85 | 2026-10-30 | 0.60 |

The R column is (last close − entry) ÷ (entry − initial stop), from the ledger's last recorded close on the final session.

## Trades

| Ticker | Entry date | Exit date | Shares | Entry | Exit | Exit type | Net P&L | R |
|---|---|---|---|---|---|---|---|---|
| AVGO | 2026-08-07 | 2026-08-14 | 15 | 426.21 | 395.75 | stop | -458.97 | -0.92 |
| HD | 2026-08-11 | 2026-08-14 | 28 | 349.43 | 334.58 | stop | -417.57 | -0.87 |
| COST | 2026-08-18 | 2026-08-20 | 10 | 958.81 | 924.74 | stop | -342.75 | -1.00 |
| NVDA | 2026-08-07 | 2026-08-24 | 32 | 223.15 | 215.29 | time_stop | -253.54 | -0.52 |
| LLY | 2026-08-10 | 2026-08-25 | 5 | 1227.40 | 1247.49 | time_stop | 98.45 | 0.23 |
| XOM | 2026-08-07 | 2026-08-26 | 66 | 152.54 | 157.01 | stop | 556.24 | 1.13 |
| XLE | 2026-08-10 | 2026-08-26 | 166 | 59.64 | 61.05 | stop | 232.44 | 0.52 |
| GLD | 2026-08-10 | 2026-08-28 | 24 | 403.44 | 413.61 | stop | 351.07 | 0.96 |
| XLV | 2026-08-11 | 2026-08-31 | 59 | 165.79 | 169.60 | stop | 335.95 | 1.00 |
| XLY | 2026-08-21 | 2026-09-01 | 84 | 118.12 | 114.93 | stop | -270.10 | -0.87 |
| XLK | 2026-08-18 | 2026-09-02 | 53 | 186.17 | 183.25 | time_stop | -157.10 | -0.32 |
| NFLX | 2026-08-25 | 2026-09-04 | 106 | 82.05 | 78.26 | stop | -404.21 | -0.81 |
| V | 2026-08-24 | 2026-09-08 | 17 | 380.50 | 370.59 | stop | -170.49 | -0.68 |
| XLE | 2026-08-31 | 2026-09-11 | 104 | 64.49 | 64.51 | regime_off | 0.07 | 0.00 |
| NVDA | 2026-09-02 | 2026-09-11 | 16 | 225.77 | 221.24 | regime_off | -74.50 | -0.31 |
| XLK | 2026-09-08 | 2026-09-11 | 34 | 187.31 | 187.13 | regime_off | -8.10 | -0.03 |
| GLD | 2026-09-03 | 2026-09-14 | 24 | 404.66 | 391.89 | stop | -308.46 | -0.80 |
| AAPL | 2026-09-11 | 2026-09-16 | 15 | 334.54 | 332.28 | regime_off | -35.86 | -0.15 |
| AMD | 2026-09-11 | 2026-09-16 | 5 | 486.28 | 517.39 | regime_off | 153.57 | 0.68 |
| V | 2026-09-14 | 2026-09-16 | 20 | 374.12 | 374.27 | regime_off | 0.91 | 0.00 |
| XLE | 2026-09-17 | 2026-09-22 | 93 | 63.82 | 61.56 | stop | -212.03 | -0.87 |
| XLV | 2026-09-29 | 2026-10-01 | 57 | 170.16 | 165.90 | stop | -244.71 | -0.89 |
| CAT | 2026-10-02 | 2026-10-07 | 10 | 841.17 | 812.42 | stop | -289.52 | -0.62 |
| LLY | 2026-09-25 | 2026-10-12 | 7 | 1178.87 | 1179.81 | time_stop | 4.59 | 0.01 |
| XLK | 2026-09-17 | 2026-10-12 | 35 | 189.01 | 196.03 | stop | 314.76 | 1.28 |
| QQQ | 2026-09-17 | 2026-10-13 | 13 | 718.08 | 739.51 | stop | 320.40 | 1.30 |
| WMT | 2026-10-08 | 2026-10-19 | 89 | 110.00 | 118.41 | regime_off | 730.55 | 1.85 |
| V | 2026-10-09 | 2026-10-19 | 25 | 385.07 | 398.78 | regime_off | 340.88 | 1.04 |
| MSFT | 2026-10-12 | 2026-10-19 | 18 | 544.64 | 528.70 | regime_off | -288.90 | -0.70 |
| XOM | 2026-10-12 | 2026-10-19 | 57 | 172.36 | 177.33 | regime_off | 281.51 | 0.71 |
| AAPL | 2026-10-13 | 2026-10-19 | 29 | 344.34 | 340.52 | regime_off | -112.97 | -0.29 |
| XLV | 2026-10-14 | 2026-10-19 | 45 | 176.43 | 175.72 | regime_off | -33.94 | -0.14 |
| UNH | 2026-10-14 | 2026-10-19 | 11 | 401.24 | 399.69 | regime_off | -19.03 | -0.08 |
| XLP | 2026-10-15 | 2026-10-19 | 114 | 87.34 | 86.85 | regime_off | -57.86 | -0.22 |
| AMZN | 2026-10-20 | 2026-10-22 | 19 | 262.71 | 250.12 | stop | -241.26 | -0.99 |
| XLE | 2026-10-20 | 2026-10-23 | 95 | 67.86 | 68.08 | regime_off | 18.90 | 0.08 |
| LLY | 2026-10-20 | 2026-10-23 | 3 | 1265.37 | 1302.57 | regime_off | 109.62 | 0.49 |
| TSLA | 2026-10-21 | 2026-10-23 | 20 | 374.29 | 373.20 | regime_off | -23.68 | -0.05 |
| AAPL | 2026-10-27 | 2026-10-30 | 19 | 346.66 | 336.12 | stop | -202.17 | -0.84 |
| MSFT | 2026-10-28 | 2026-10-30 | 18 | 540.22 | 518.63 | stop | -390.65 | -1.01 |
| V | 2026-10-27 | 2026-11-02 | 18 | 394.52 | 414.74 | regime_off | 361.93 | 1.51 |
| XOM | 2026-10-27 | 2026-11-02 | 31 | 179.45 | 182.83 | regime_off | 102.60 | 0.43 |
| XLF | 2026-10-29 | 2026-11-02 | 174 | 57.19 | 56.96 | regime_off | -42.03 | -0.17 |
| TLT | 2026-10-22 | 2026-11-06 | 121 | 81.44 | 81.88 | time_stop | 50.99 | 0.24 |
| XLP | 2026-11-04 | 2026-11-06 | 81 | 92.94 | 89.00 | regime_off | -321.13 | -1.31 |

## Method and assumptions

- `signal_engine.regime`, `score_all` and `screen_entries` produce the signals and screen; `risk_guard.assess` / `size_entry` / `evaluate` approve and size; `exits.plan_exits` manage stops and exits; `order_executor.reconcile` books every fill and fee.
- A decision is taken after the close of session *t* on that session's completed bar. Entry and rule-based exit orders fill at the open of session *t+1*. A resting synthetic stop is checked against every session's low, including the session a position was filled; a gap through the stop fills at the open, otherwise at the stop.
- The 1-ATR gap filter is applied at the fill open against the decision close and ATR, which is the live `pre_market` → `us_open` split. The limit offset is not used as a fill condition because the replay instruction fixes fills at the next open.
- Catalysts are neutral (`score 0`, no earnings date): the committed capture has no historical news or earnings calendar. The earnings-blackout and negative-catalyst rules therefore cannot fire. This is data absence, not a parameter choice.
- The replay calls `screen_entries(..., replay_bypass=True)`. The capture has no historical catalyst labels or skeptic votes, so the HARD/SOFT/RUMOR label gate and the skeptic gate are bypassed here only; neither gate is tested historically. The flag has no path into `run_cycle.py`.
- The competition calendar (`window`, `probation`, `event_blocks`, `flatten_all`) is future-dated (2026-11-17 → 2026-11-27) and does not cover the replay window, so those rules are inert here.
- Equity is the ledger mark-to-market (`equity.ledger_equity`); the broker has no historical cash or position snapshots for these dates.
- `config/strategy.yaml` and `config/risk.yaml` were not edited. No save, reset or fund-restore path is reachable from this script.

## Reproduce

```
.venv/Scripts/python.exe scripts/replay.py --out docs/REPLAY.md
.venv/Scripts/python.exe -m pytest -q tests/test_replay.py
```
