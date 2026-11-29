---
name: dashboard-report
description: Use at daily_review, or whenever someone asks how the desk is doing, to rebuild dashboard/data.json and the self-contained dashboard/index.html from the ledger and logs.
---

# dashboard-report

```
.venv/Scripts/python.exe scripts/dashboard_report.py [--strategy ...] [--risk ...] [--tickers ...] \
    [--state-dir state] [--logs-dir logs] [--out-dir dashboard]
```

Shows: equity curve and drawdown; exposure (% equity) by market, sector and cluster; portfolio
heat vs `limits.max_portfolio_heat_pct`; open positions in R; control state; risk multiplier;
rule breaches (REJECT/RESIZE decisions); the last 20 decisions.

Metrics from every `logs/equity/<NY-date>[-segment].csv` segment (daily closes, starting equity prepended): Sharpe and Sortino
(annualised, 252), max drawdown, return / max drawdown. Fewer than two daily returns -> `missing`.

`index.html` has no external assets; the data is embedded as JSON and escaped. Large reports
paginate into capped HTML pages with Previous/Next links; shortened display text is explicitly
marked. Full `data.json` retains every record using hash-verified UTF-8 chunks when necessary;
read it with `desk_common.read_json`, not a raw file read. All physical files stay at or below
96 KiB. The run_cycle `daily_review` run writes it automatically on live runs.
