# CHANGELOG

Coach changes require evidence (trade ids), per `config/risk.yaml` `coach_fence`.

2026-11-16 robustness-lab (gate run, no change applied)
- Capture `data/market_data/2026-11-17-robustness`: 740 closed US sessions (2023-12-05 to
  2026-11-16), 33 tickers, last bar settled close verified against the snapshot. Baseline
  replay: 586 closed trades, 49.32% win rate, 0.0521R average, +5.47% return, 3.62% max
  drawdown. Monte Carlo: 1,000 reshuffles, seed 20261117, worst drawdown 10.16% (2.81x), 2%
  ladder step touched in 100.00% of orders.
- Gate on the only change post-mortem can propose, `entry.min_technical_score 4 -> 5`: FAIL.
  Pooled out-of-sample average R 0.0055 vs 0.0596, OOS P&L -464.55 vs 4,727.77 USD, max
  drawdown 3.86% vs 3.62%, adjacent plateau ratio 0.092 < 0.5. No change applied.
- Values that would pass the gate if proposed (not proposed, not applied): `exit.stop_atr_multiple`
  1.5 and 1.75; `per_trade.risk_pct` 0.35 and 0.45.
- Evidence: `logs/robustness/gate.json`, `logs/robustness/2026-11-16.json`, `docs/ROBUSTNESS.md`.

2026-11-17 risk change (explicit approval: "I approve changing risk", this change only)
- Removed from `config/risk.yaml` `drawdown_ladder`: `{trigger: "dd >= 2%", action:
  risk_multiplier x 0.5}`. Kept `day_pnl <= -1.5%`, `dd >= 4%` (no new entries, stops tightened
  to 1 ATR) and `dd >= 6%` (KILL) exactly as they were. The ladder is now three rungs.
- Capture `data/market_data/2026-11-17-robustness`, 740 closed sessions (2023-12-05 to
  2026-11-16), 691 evaluated. Before (2% rung kept): 586 closed trades, 49.32% win rate, 0.0521R
  average, +5.47% return, 3.62% max drawdown, fees 1,204.75 USD, final equity 105,470.58 USD.
  After: 591 closed trades, 50.25% win rate, 0.0546R average, +7.92% return, 3.96% max drawdown,
  fees 1,216.36 USD, final equity 107,920.02 USD.
- Walk-forward after: pooled out-of-sample 0.0614R over 508 trades, sign held in 8/15 windows
  (before: 0.0596R over 504 trades, 7/15 windows).
- Monte Carlo (seed 20261117, 1,000 reshuffles). Drawdown median / 5th / 95th / worst: before
  4.48 / 3.04 / 7.05 / 10.16%; after 4.72 / 3.12 / 7.11 / 9.61%. Share of runs reaching 4%:
  69.00% -> 74.50%; reaching 6%: 12.80% -> 15.80%. Return is order-invariant: 5.47% -> 7.92%.
- Exit study appended to `docs/ROBUSTNESS.md`: no change supported. Best combination
  (time_stop.sessions 10, min_r 0, partial.at_r 1.5, breakeven_at_r 0.75) reaches 0.1390R
  out-of-sample and 23.98% return at 3.62% drawdown, but is a spike on time_stop.sessions
  (0.000) and time_stop.min_r (0.477). Near miss: time_stop.min_r = 0 fails only the
  max-drawdown test (3.99% vs 3.96%) while improving OOS average R (0.0868 vs 0.0614) and
  return/drawdown (3.34 vs 2.00); not adopted.
- Finding (reporting only, no further change): with no multiplier rung, the 4% rung's
  no_new_entries has no recovery path once drawdown is at or above 4% and the book is flat. Seen
  in the time_stop.sessions = 8 variant: the rung fired on 551 sessions, the last entry was
  2024-09-05, and the book stayed flat afterwards. The post-change baseline peaks at 3.96%
  drawdown and never fires the 4% rung.
- Evidence: `logs/robustness/exits-2026-11-16.json`, `docs/ROBUSTNESS.md` Exit study. Tests: `tests/test_exit_study.py`, plus updated
  risk_guard/replay/robustness/load_config tests. `scripts/risk_guard.py` needed no change: it
  iterates every configured rung and assumes no index or count.

2026-11-17 drawdown-rung recovery (explicit approval: "I approve changing risk", this change only)
- `config/risk.yaml` `drawdown_ladder[1]` (`dd >= 4%`): action is now "no_new_entries and stops
  tightened to 1 ATR during cooldown, then reduced size until back within the recovery threshold",
  with `cooldown_sessions: 2`, `recover_dd_pct: 2`, `recover_multiplier: 0.5`. The day-loss rung
  and the 6% KILL rung are unchanged.
- `scripts/risk_guard.py`: two-session cooldown (trigger session plus next session block entries
  and use 1-ATR stops), then half-size entries while drawdown stays at or above 4%; state clears
  at 2%. Re-arms only on a fresh crossing: drawdown must fall below 4% first; staying at or above
  4% in cooldown or recovery does not restart it. State lives in `state/ledger.json`
  `drawdown_guard`, keyed by session, so same-session reruns neither decrement nor re-arm.
  `scripts/replay.py` and `scripts/run_cycle.py` persist it. `scripts/load_config.py` validates the
  optional rung keys (all three together, dd trigger only, at most one recovery rung, cooldown >= 1,
  0 < recover_dd_pct < 4, 0.25 <= recover_multiplier < 1).
- Step 4 replay on the default capture `data/market_data/2026-11-17` (120 sessions, 2026-05-27 to
  2026-11-13, 70 evaluated): before and after are identical apart from `config_version`
  (2.0-58d88d24 -> 2.0-5423cf00). 55 closed trades, 36.36% win rate, -0.1137R average, final
  equity 97,593.66 USD (-2.4063% return), 3.0753% max drawdown, fees 110.33 USD; the 4% rung never
  fired. Expectation confirmed.
- Exit study rerun on `data/market_data/2026-11-17-robustness`: the flat-book trap is gone
  (`time_stop.sessions` = 8 now has 455 trades, OOS 0.0697R, max DD 4.91%, plateau 0.767; = 10 has
  plateau 0.834). A supported combination exists: `breakeven_at_r` 0.75, `partial.at_r` 1.5,
  `time_stop.sessions` 10; 436 trades, 0.1071R average, +16.34% return, 3.47% max drawdown,
  return/drawdown 4.71, fees 954.37 USD, OOS 0.0989R over 382 trades, sign held in 11/15 windows,
  factor plateaus 0.995 / 0.887 / 0.834. Not adopted. Baseline exits never reach 4% drawdown on
  this capture, so the Part A Monte Carlo table is identical before and after (591 trades, 7.92%
  return, 3.96% max drawdown, 74.50% of runs reach 4%, 15.80% reach 6%).
- Evidence: `logs/robustness/exits-part-a-2026-11-16.json`, `docs/ROBUSTNESS.md` Exit study after
  Part A, `docs/SPEC.md` Risk multiplier. Tests: `tests/test_risk_guard.py`,
  `tests/test_load_config.py`, `tests/test_replay.py`, `tests/test_exit_study.py`.

2026-11-17 strategy freeze (human decision, not the coach)
- Adopted the exit-study combination from `docs/ROBUSTNESS.md`: `exit.breakeven_at_r` 1.0 -> 0.75,
  `exit.partial.at_r` 2.0 -> 1.5, `exit.time_stop.sessions` 4 -> 10 in `config/strategy.yaml`.
  No other value changed and no protected section was touched. The human desk owner chose it from
  the Part A study verdict; it was not proposed or applied by the coach.
- Evidence (740-session capture `data/market_data/2026-11-17-robustness`): pooled out-of-sample
  average R 0.0614 -> 0.0989; max drawdown 3.96% -> 3.47%. Factor plateaus at adoption:
  `breakeven_at_r` 0.995, `partial.at_r` 0.887, `time_stop.sessions` 0.834 (all at least 0.5).
- Frozen run: 436 trades, 47.94% win rate, 0.1071R average, +16.34% return, 3.47% max drawdown,
  return/drawdown 4.71, fees 954.37 USD, final equity 116,341.79 USD. Walk-forward out-of-sample
  0.0989R over 382 trades, sign held in 11/15 windows. Monte Carlo (seed 20261117, 1,000
  reshuffles): drawdown median 3.81%, p95 5.76%, worst 8.78%; 4% reached in 42.40% of reshuffles,
  6% in 3.80%. The 4% rung never fired in the realized ordering.
- Evidence: `logs/robustness/strategy-freeze-2026-11-16.json`, `docs/ROBUSTNESS.md` Final
  configuration (strategy freeze). Tag `strategy-freeze-v1`.

2026-11-17 organiser briefing additions (human-approved, reporting only)
- Added unprotected participation/outlook config, distinct-ticker reporting, an advisory us_open
  participation warning from the configured check date and an informational pre_market outlook.
- Explicit TEST_FIRE order text and test_fire fill metadata keep plumbing tests and their exits
  out of participation; the dashboard lists test trades separately. No test order was submitted.
- Added organiser-supplied FOMC minutes, PCE, Beige Book and thin-volume notes to catalysts.md only.
- Entry, exit, sizing, protected risk sections and calendar remain frozen at strategy-freeze-v1.

2026-11-20T00:09:29+08:00 TEST_FIRE_EXCEPTION_AUTHORIZED (TEST_FIRE-6fa300bdc0e1865c)
- Account: 9900001; supervised TEST_FIRE only; expiry: 2026-11-20T03:00:00+08:00.
- Approval: "Authorise a one-time, supervised TEST_FIRE exception for tonight only: TEST_FIRE may skip the entry-signal gates (technical score, catalyst score, skeptic vote) but must pass every risk and account guard: acc_id 9900001, regime defensive-asset rule (GLD first), min_order_notional_usd, position and cash limits, price deviation, order count. Log the exception with my approval and the reason (verify order-status mapping; no strategy trade qualifies) in logs/decisions.jsonl and memory/CHANGELOG.md. The exception cannot be used by any scheduled or strategy run, and expires when this session ends; add a test for that.\nThen prepare the TEST_FIRE BUY ticket (acc_id | ticker | side | quantity | limit price | estimated value | quote time) and wait for my \"go\".\n\ngo. To make it enforceable without tracking the conversation: create a single-use authorization file (state/test_fire_auth.json) with a random nonce, my approval text, the reason, and an expiry of 03:00 SGT tonight. The supervised TEST_FIRE preparer accepts it only if it is unexpired and unused, and marks it consumed atomically when the BUY ticket is prepared (the matching SELL is part of the same round trip). Scheduled runs and strategy paths must never read it; test that they ignore it, that it rejects reuse, expiry and a missing file. Time box: if this is not ready and passing by 01:30 SGT, stop and we stay in dry-run tonight."
- Reason: verify order-status mapping; no strategy trade qualifies. Waived gates: entry.min_technical_score, entry.min_catalyst_score, skeptic.vote.
- All risk/account guards remain mandatory; no strategy or scheduled-run permission.
- Details: {}

2026-11-20T00:10:30+08:00 TEST_FIRE_BUY_PREPARED (TEST_FIRE-6fa300bdc0e1865c)
- Account: 9900001; supervised TEST_FIRE only; expiry: 2026-11-20T03:00:00+08:00.
- Approval: "Authorise a one-time, supervised TEST_FIRE exception for tonight only: TEST_FIRE may skip the entry-signal gates (technical score, catalyst score, skeptic vote) but must pass every risk and account guard: acc_id 9900001, regime defensive-asset rule (GLD first), min_order_notional_usd, position and cash limits, price deviation, order count. Log the exception with my approval and the reason (verify order-status mapping; no strategy trade qualifies) in logs/decisions.jsonl and memory/CHANGELOG.md. The exception cannot be used by any scheduled or strategy run, and expires when this session ends; add a test for that.\nThen prepare the TEST_FIRE BUY ticket (acc_id | ticker | side | quantity | limit price | estimated value | quote time) and wait for my \"go\".\n\ngo. To make it enforceable without tracking the conversation: create a single-use authorization file (state/test_fire_auth.json) with a random nonce, my approval text, the reason, and an expiry of 03:00 SGT tonight. The supervised TEST_FIRE preparer accepts it only if it is unexpired and unused, and marks it consumed atomically when the BUY ticket is prepared (the matching SELL is part of the same round trip). Scheduled runs and strategy paths must never read it; test that they ignore it, that it rejects reuse, expiry and a missing file. Time box: if this is not ready and passing by 01:30 SGT, stop and we stay in dry-run tonight."
- Reason: verify order-status mapping; no strategy trade qualifies. Waived gates: entry.min_technical_score, entry.min_catalyst_score, skeptic.vote.
- All risk/account guards remain mandatory; no strategy or scheduled-run permission.
- Details: {"ticker": "GLD", "quantity": 6, "limit_price": "337.60", "approval_id": "20261119-supervised_test_fire-GLD-b53acda313", "submitted": false}

2026-11-20T01:04:34+08:00 TEST_FIRE_ROUND_TRIP_CLOSED (TEST_FIRE-6fa300bdc0e1865c)
- Competition paper account 9900001 only. BUY 3118276 filled 6 GLD at 337.026 USD;
  SELL 3118411 filled 6 GLD at 337.46 USD. Both raw broker statuses were 4 and mapped
  to FILLED_ALL, with cum_qty equal to order qty. Each order was submitted once.
- Numeric statuses 1 through 7 follow the official simulated-order schema:
  https://open.moomoo.com/api/sim-trade/order-list#response-fields.
  Unknown or invalid statuses still stop processing; regression tests use both actual fills.
- The owner separately approved the closing SELL. Its approved limit remained 337.16 USD
  after quote refresh; the exit did not depend on the entry authorization or its expiry.
- Broker observations show GLD quantity and available quantity zero, no open orders,
  cash and total assets 100000.614 USD. Local positions and pending orders are empty;
  both fills and the closed trade are marked TEST_FIRE and excluded from distinct tickers.
- Python exact-decimal result: gross 2.604 USD; observed net cash gain 0.614 USD;
  broker-implied deductions 1.990 USD. Itemized broker fees: missing, not inferred.
- Configured fee estimate remains 1.980996 USD and configured net estimate 0.623004 USD.
  Observed cash is 0.009004 USD below that estimate; cash reconciliation is explicitly false.
  The ledger and fill journal retain configured fees, with the discrepancy recorded separately.
- Evidence: state/test_fire_round_trip.json, state/test_fire_exit.json,
  logs/decisions.jsonl and logs/fills/2026-11-19.csv. Consumed entry authorization and both
  submission claims remain preserved. No strategy, risk or automation settings changed;
  scheduled order runs remain dry-run. This round trip does not authorize scheduled trading.

2026-11-20 TEST_FIRE_CASH_RECONCILED (owner-approved, after fee fix 5f6f5ff)
- Competition paper account 9900001 only. Ledger cash now reconciles exactly to the observed
  broker cash of 100000.614 USD. The original broker-minus-ledger difference was -0.009004 USD.
- Owner-confirmed cause: the broker rounded the sell activity fee up to its 0.01 USD minimum,
  while the ledger recorded that component exactly, without rounding. The code now rounds only
  sell activity upward to cents; the fixed order fee, BUY fee and both config files are unchanged.
- Tested Python calculations give gross 2.604 USD, total fees 1.99 USD and net 0.614 USD.
  The closed trade's derived R and ledger totals were corrected from the original fill prices
  and BUY stop; gross float residue was normalized to the exact decimal fill result.
- Original broker replies, state/test_fire_round_trip.json and logs/fills/2026-11-19.csv remain
  unchanged as historical evidence. The ledger records the prior difference and its explanation.
  Itemized broker fees remain missing; the cause is owner-confirmed, not a new broker fee response.
- No trades or fills were replayed, no orders submitted, and no cloud calls made. Positions and
  pending orders remain empty; order counts and TEST_FIRE participation exclusion are unchanged.
  Research remains non-dry; order automations remain dry. No automation settings changed.

2026-11-20 WATCHDOG_WINDOWS_REGISTRATION_VERIFIED (owner-installed; read-only verification)
- The owner reports running scripts/register_watchdog.ps1 with a one-off ExecutionPolicy Bypass,
  without changing system policy. Readback at 2026-11-20T12:33:39+08:00 confirmed the effective
  PowerShell policy remains Restricted and Windows timezone is Singapore Standard Time.
- All five root-folder tasks named "US Trend Desk Watchdog - <run>" are Ready, owned by the desk owner,
  with Interactive logon and Limited run level. Actual next run times, in SGT:
  - pre_market: 2026-11-20 21:55
  - us_open: 2026-11-20 23:15
  - us_mid: 2026-11-21 01:55
  - us_close: 2026-11-21 04:55
  - daily_review: 2026-11-21 09:25
- Each daily task uses the absolute workspace .venv Python executable with -B, the absolute
  scripts/watchdog.py path and workspace working directory. Arguments preserve --until 2026-11-29
  and --primary-expires-sgt 2026-11-28T06:00:00+08:00. EndBoundary is 2026-11-30T00:00:00+08:00,
  making the watchdog period inclusive through 29 November without extending the primary jobs.
- StartWhenAvailable and WakeToRun are false. No task, policy, source, config or automation was
  changed or started during verification. Windows-triggered execution and delivery remain unverified;
  the earlier successful CLI self-test is not evidence of a Task Scheduler execution.

2026-11-22 decision (owner, Option A; no rule change)
- 2026-11-22: owner chose to keep the frozen strategy in the below_both regime; no rule changes.
