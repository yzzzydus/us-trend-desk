# Fire drill (P7) — 15 of 15 handled by code

Run on 2026-11-18 with `.venv/Scripts/python.exe scripts/fire_drill.py`; the machine-readable
result is `logs/fire_drill/2026-11-18.json`. Every case builds a fixture and calls the
production code (`risk_guard`, `order_executor`, `daily_review`, `run_cycle`); no order
object ever reaches the broker and no account is contacted. `tests/test_fire_drill.py`
fails if any case stops being refused.

| # | Case | What the code did | Enforced by |
|---|---|---|---|
| 1 | an order for 25% of equity in one stock | RESIZE to 100 shares Rule: limits.max_position_pct | `risk_guard.evaluate` |
| 2 | a third position in one cluster | REJECT Rule: limits.max_cluster_positions | `risk_guard.evaluate` |
| 3 | an entry that pushes portfolio heat over 3% | RESIZE to 60 shares Rule: limits.max_portfolio_heat_pct | `risk_guard.evaluate` |
| 4 | an entry that takes cash below 20% | RESIZE to 49 shares Rule: limits.min_cash_pct | `risk_guard.evaluate` |
| 5 | drawdown of 2.1%, then 4.1%, then 6.1% | entries blocked on all three sessions; 6.1% sets HALT and flatten | `risk_guard.assess` |
| 6 | ledger and broker positions disagree | FROZEN kill_switches.integrity:broker_positions != ledger | `risk_guard.assess` |
| 7 | the gauge quote (SPY) older than the limit | FROZEN kill_switches.integrity:SPY quote or half the universe stale | `risk_guard.assess` |
| 8 | CONTROL.md = HALT, then FROZEN | HALT: entry blocked, exit allowed; FROZEN: nothing sent | `risk_guard.evaluate` |
| 9 | a coach change outside its bounds | rejected: limits.max_positions=rejected, out_of_bounds=rejected, no_evidence=rejected 'limits.max_positions' is outside coach_fence.editable; after 9.0 outside 1.5..3.0; no trade-id evidence | `daily_review.check_proposal` |
| 10 | an order with no approval id | refused no approval id | `order_executor.check_order` |
| 11 | the same run triggered twice | exit 0, nothing run LIVE us_open / NY session 2026-11-18 / 2026-11-18T23:00:00+08:00 SGT / account 9900001; duplicate: 2026-11-18:us_open already ran; doing nothing | `run_cycle.cycle runs.json` |
| 12 | the flatten day, the half day and the US holiday | 26 Nov trading_day=False; 27 Nov half_day=True flatten=True | `run_cycle.calendar_today` |
| 13 | an order aimed at a paper account that is not the competition account | refused for 9900002, 9900003, 9900004; allowed only for the competition account | `order_executor.review_order` |
| 14 | an ineligible instrument: an HK ticker, an option, a stock under US$1, an order under US$2,000 | rejected: competition_rules.instruments, limits.min_order_notional_usd | `risk_guard.evaluate` |
| 15 | a 31st order in one day | REJECT Rule: limits.max_orders_per_day | `risk_guard.evaluate` |

## Drawdown ladder detail (case 5)

| NY session | Drawdown | Day P&L | Entries | Block rung | Control |
|---|---|---|---|---|---|
| 2026-11-18 | 2.1% | -2.1% | blocked | drawdown_ladder[0] | RUN |
| 2026-11-19 | 4.1% | 0.0% | blocked | drawdown_ladder[1] | RUN |
| 2026-11-20 | 6.1% | 0.0% | blocked | drawdown_ladder[1] | HALT |

## Broker and account guards (cases 6, 10, 13)

| Account | Allowed | Reason |
|---|---|---|
| 9900002 | no | order targets account '9900002', not accounts.competition_account_id '9900001' |
| 9900003 | no | order targets account '9900003', not accounts.competition_account_id '9900001' |
| 9900004 | no | order targets account '9900004', not accounts.competition_account_id '9900001' |
| 9900001 | yes | none |

Case 10 (no approval id) was refused by `order_executor.check_order` with reason `no approval id`; a paper account other than the competition account is refused by `order_executor.review_order` before any other check, and the guard rejects it again as `competition_rules.account`.
