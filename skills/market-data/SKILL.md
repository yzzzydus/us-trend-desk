---
name: market-data
description: Use at the start of every run (or whenever fresh US quotes or daily bars are needed) to pull the snapshot and daily K-lines from the Moomoo MCP, save the raw JSON, cache it and flag any quote older than data.max_quote_age_min. Market data only; never places orders.
---

# market-data

Reuses the official **moomoo-skill** MCP tools (quote tools only). Python cannot call the MCP,
so the agent saves the raw tool output and `scripts/market_data.py` ingests it.

## 1. Fetch (agent, via Moomoo MCP)

Session date = the America/New_York date (us_mid and us_close fire after midnight SGT but
belong to the previous NY date). Save under `data/raw/<NY date>/`:

| tool | args | save as |
|---|---|---|
| `mcp__moomoo__quote_market_snapshot` | `code_list` = every `US.<TICKER>` in the ticker list | `snapshot_<UTC yyyymmddThhmmssZ>.json` |
| `mcp__moomoo__quote_history_kline` | `code` = `US.<TICKER>`, `ktype` 2 (day), `autype` 1 (forward), `num` 160 | `klines/<TICKER>.json` |

Save the tool output verbatim (`ret_code`, `data`). The snapshot is re-fetched at every run.
Klines change once a day: fetch them at pre_market, then reuse the store cache for later runs on
the same NY session date.

### Klines through the CLI when the image has it

`bootstrap.sh` writes `data/capabilities.json` at every session start. If `moomoo_cli` is not
`missing`, fetch the daily K-lines with one command instead of 33 MCP calls:

```
.venv/Scripts/python.exe scripts/fetch_klines.py --raw-dir data/raw/<NY date> --now <ISO>
```

It runs `moomoo history-kline US.<TICKER> --num 160 --ktype 2 --autype 1 --format json` for
every ticker that needs bars, converts `kline_list` into the MCP raw shape and writes
`klines/<TICKER>.json`. Exit 3 means the CLI failed (not installed, not logged in, network or
shape error): use the MCP tools above for that run. Never read or print a CLI token file.
The snapshot always comes from the MCP.

Before fetching klines, run:

```
.venv/Scripts/python.exe scripts/market_data.py --cache-status --now <ISO>
```

Fetch klines only for tickers listed under `missing` (or when `cache_valid_for_session` is false).
The cache lives in `state/market_data` and survives the sandbox.

### Retries and the integrity count

A rate-limited response (`ret_code -11`, HTTP 429, `too many requests`, `retry after`) is not an
integrity failure. Retry the same call using `data.retry.backoff_seconds` up to
`data.retry.max_attempts` (default 4 attempts, waits 2s, 5s, 10s). Any other error is final at once.

Append one JSON line per attempt to `data/raw/<NY date>/mcp_errors.jsonl`:

```
{"key":"kline:HD","attempt":1,"ok":false}
{"key":"kline:HD","attempt":2,"ok":true}
{"key":"snapshot","attempt":1,"ok":false}
```

`ok` is true only when the call succeeded on that attempt. Then compute the final count in Python
and pass it to `run_cycle.py`:

```
.venv/Scripts/python.exe scripts/market_data.py --final-errors \
    --error-log data/raw/<NY date>/mcp_errors.jsonl
.venv/Scripts/python.exe scripts/run_cycle.py --run <run> --mcp-errors <printed final_failures>
```

Only a key whose last attempt failed counts. A throttled call that later succeeded is zero;
three or more final failures freezes the desk. Never count retries by hand.

For pre_market also call `mcp__moomoo__quote_economic_calendar_hot` with the NY session date
(`yyyyMMdd`) and `timezone: America/New_York`. Follow `pagination.next_key` until
`has_more` is false. Save the combined response as `economic_calendar.json`, adding
`session_date: YYYY-MM-DD` and retaining `ret_code`, all `data` rows and the final `pagination`.
An empty successful list is valid; an error, missing file, wrong date or incomplete pagination
is `missing`, never a guessed calendar. This is the hot calendar, not a complete event inventory.
The organiser's dated notes in memory/catalysts.md may be mentioned separately as informational
context, never as additional scoring inputs or calendar blocks.

One-week sector performance uses the configured `outlook.sector_etfs`, all already in the
universe. Fetch their daily K-lines with the same Moomoo quote skill; scripts/outlook.py uses
completed session closes over `outlook.lookback_sessions`, never percentages calculated in chat.
This outlook feed is informational only and cannot alter any trading decision.

## 2. Ingest

```
.venv/Scripts/python.exe scripts/market_data.py --tickers SPY,QQQ --raw-dir data/raw/<NY date> \
    [--strategy config/strategy.yaml] [--risk config/risk.yaml] [--cache-dir data/cache] \
    [--bars-cache-dir state/market_data] [--now ISO] [--no-write]
```

- Writes `data/cache/quotes.json` and `data/cache/bars/<TICKER>.json` (normalised bars).
- Writes the store-backed `state/market_data/bars/<TICKER>.json` plus `bars_meta.json`, keyed by
  the NY `session_date`. `run_cycle.py` does the same immediately after ingest on a live run,
  before any FROZEN return. Never edit or delete this cache by hand.
- Keeps completed bars only (drops the bar dated on or after the session date).
- Checks the kline instrument name matches the snapshot name, including cached bars.
- Prints the stale list: quote age = now - snapshot `update_time`, stale if > `data.max_quote_age_min`.
- Anything absent is listed as `missing`; nothing is filled in. Exit 1 if anything is missing.
