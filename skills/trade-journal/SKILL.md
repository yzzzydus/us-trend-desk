---
name: trade-journal
description: Use to record or read what the desk decided and what filled - logs/decisions/<NY-date>[-segment].jsonl (docs/SPEC.md decision schema), logs/fills/<NY-date>[-segment].csv and logs/equity/<NY-date>[-segment].csv. Append-only; never rewrite or delete a line.
---

# trade-journal

`scripts/trade_journal.py`; written by `run_cycle.py` on live runs only (never on `--dry-run`).

- `logs/decisions/<NY-date>[-segment].jsonl` — one JSON object per line with exactly the SPEC fields:
  ts_sgt, run, ticker, action (ENTER/EXIT/SKIP/REJECT/RESIZE), technical_score, components,
  catalyst_score, catalyst_reason, catalyst_label, catalyst_as_of, sources, regime, shares, price,
  stop, risk_usd, fees_usd, rule_fired, skeptic_vote, skeptic_reason, approval_id, order_id,
  fill_price, filled_qty, trade_id, config_version.
  Unknown fields or actions raise. Reconciled fills are appended as ENTER/EXIT with
  `rule_fired: fill`.
- `logs/fills/<NY-date>[-segment].csv` — every fill, including partials, with fee_usd and pnl_usd.
- `logs/equity/<NY-date>[-segment].csv` — one row per live run; the last row of each NY session date is the daily close.

```python
from trade_journal import append_decisions, read_decisions, daily_closes, daily_returns_pct
```
Journal segments are opened in append mode only. To correct an entry, append a new record.
Pass `session=<NY date>` to `append_decisions`; fills/equity carry `session_date`.
Each segment stays at or below 96 KiB, including UTF-8 bytes and CSV headers; same-day
rollover adds `-000001`, `-000002` and so on. An oversized record is refused before append.
`logs/index.json` contains only the current segment per kind; readers discover all segments.
Use `read_decisions`, `read_fills` and `read_equity`, never a single daily file. One writer
owns the journal; an overlapping local writer fails closed instead of racing the byte check.
