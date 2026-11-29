---
name: risk-guard
description: Use before any order is sent, to turn proposed orders plus the ledger, equity and config into APPROVE / RESIZE / REJECT with the rule that fired, and to compute the control state and runtime risk multiplier. Pure and deterministic, no model call, no I/O.
---

# risk-guard

`scripts/risk_guard.py` — called by `run_cycle.py`; import it to test a proposal directly:

```python
from risk_guard import Context, assess, evaluate
assessment, verdicts = evaluate(proposals, ledger, equity, config, ctx)
```

**assess()** (start of every run) covers, in this order: calendar probation multiplier,
calendar entry block, manual control state (state/CONTROL.md), every `drawdown_ladder` rung,
`kill_switches.drawdown` (HALT + flatten + cancel entries), every `kill_switches.integrity`
condition (MCP errors, SPY or half the universe stale, broker positions != ledger, wrong account
-> FROZEN), every `invalidation` rule, then the `runtime.risk_multiplier_floor`.
The multiplier is recomputed on every call from current state and returned in the Assessment;
sizing uses that value and nothing else. The copy written to `state/ledger.json` is a record only
and is never read back. `invalidation[0]` also sets `defensive_only`: on a below-both session
`evaluate` rejects any non-defensive buy and halves a defensive buy that was not already sized
with the regime multiplier.

**evaluate()** checks each proposal sequentially (cash, heat, counts carry forward):
- All orders: `competition_rules.account`, `competition_rules.never` (reset card / fund restore),
  FROZEN, universe, missing quote, `max_orders_per_day`, `max_price_deviation_pct`.
- SELL: long only, never more than held.
- BUY: `competition_rules.instruments` (price, market cap, status), entry blocks, below-both
  defensive-only restriction, stale quote, already held, `max_positions`, `max_cluster_positions`,
  then caps that RESIZE: `max_position_pct`, `max_order_notional_usd`, `max_sector_pct`,
  `max_portfolio_heat_pct`, `min_cash_pct` (and half size for a below-both defensive buy);
  below `min_order_notional_usd` -> REJECT (logged as SKIP).

Every threshold comes from config/risk.yaml; rule wording that cannot be parsed raises.
