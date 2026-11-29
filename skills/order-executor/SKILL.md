---
name: order-executor
description: Use (trader seat only) to submit the tickets run_cycle.py approved, to cancel unfilled orders at the start of the next run, and to save order reports for fill reconciliation. Competition paper account only, regular session only, limit orders only.
---

# order-executor

`scripts/order_executor.py` emits tickets; the trader submits them. Python never talks to the broker.

```
.venv/Scripts/python.exe scripts/order_executor.py   # prints the account guard: live REFUSED while unconfirmed
```

## Guards (all must pass, else the ticket is `refused`)
- account == `accounts.competition_account_id`, never 9900002 / 9900003 / 9900004;
  while it is `unconfirmed`, live tickets are refused (dry runs only);
- an approval id from risk-guard;
- limit price within `limits.max_price_deviation_pct` of the last quote;
- limit orders only; inside the regular session (`instruments.session_hours`, half day aware);
- `order_trade_time_type` is always 1 (intraday only), mapped from `instruments.session: regular`;
  2 (pre/after) is never emitted and a non-regular session is refused (`trade_time_type`).

## Trader procedure, every us_open / us_mid / us_close
1. **Read status once** (never wait): `mcp__moomoo__sim_trade_*` order list for the competition
   account. Save `state/order_reports.json` =
   `{"reports": {"<approval_id>": {"order_id", "status", "filled_qty", "avg_fill_price"}}}`
   (approval id is in the order remark `text`). At the **start of every run** refresh
   `state/broker_cash.json` `{acc_id, total_asset, cash, fetched_at, run_key}` and
   `state/broker_positions.json` `{acc_id, positions: {TICKER: qty}, fetched_at, run_key}`.
   `fetched_at` is UTC ISO-8601; `run_key` is `<NY session>:<run>`. run_cycle refuses any snapshot
   not fetched for the current run, so a stale file stops the run. Never use `max_power_long`:
   sizing and the cash floor use only `total_asset` and `cash`.
2. Run `scripts/run_cycle.py --run <run>`. It reconciles fills into `state/ledger.json`
   (partial fills: position = filled qty, synthetic stop sized on the fill price and filled qty)
   and lists `cancels` for every unfilled remainder.
3. Submit every `cancels[]` ticket (`mcp__moomoo__sim_trade_cancel_order`), then every
   `tickets[]` with `status: ready` (`mcp__moomoo__sim_trade_input_order`) exactly as written in
   `state/approved_orders.json`. Never edit a ticket. Never use `trading_*` tools.

There is no time-in-force and no broker stop: unfilled entries are cancelled at the next run and
stops are synthetic (exits.py, checked at us_open, us_mid, us_close). Fees: `fees.per_order_usd`
per order that fills, plus `fees.sell_per_share_usd` per share sold, booked into P&L.

## Relay runs (current execution model)

`scripts/scheduled_run.py start|advance` drives the same rules without letting the agent decide
anything. Each JSON output carries `requests`; call exactly that `tool` with exactly those
`arguments`, save the raw reply verbatim at `save_to`, then advance. One request at a time, no
edits, no resends, no memory answers. A missing or rewritten reply stops with `no resend`.

- Partial fill: filled qty becomes the position (with its stop); the remainder gets a claimed
  cancel with reason `partial`. A still-working same-session order stays pending for the next
  run; a prior-session, kill or flatten order is cancelled. These are not HALTs.
- HALT is only for integrity failures: altered remark/arguments, another account, duplicates,
  timestamp order, incomplete pagination, position mismatch.
- Exits (stop, time stop, flatten) are SELL `limit` orders at `exit_limit(last)` — a marketable
  limit `entry.order.offset_pct` below the last quote — so they fill in the regular session.
- Broker-verified completion runs at `finish`; unknown broker states are UNRESOLVED, never guessed.
- Clearing a HALT is owner-only: `scripts/resume_gate.py check` shows every ledger/broker
  difference; `resume --confirm resume` writes RUN only after the book matches and the owner said
  `resume`.
