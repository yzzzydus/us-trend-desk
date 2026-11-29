# US Trend Desk: build spec v2.0 (read with config/strategy.yaml and config/risk.yaml)

Aligned to the official Participant Handbook and Terms & Conditions.

Thesis: liquid US large caps and sector ETFs that are already trending up, while the S&P 500 is itself trending up, tend to keep going for a few days. Long only, no margin, no options, regular session only, competition paper account only.

## Execution model: Route B (local desk, stateless cloud seats)
The cycle runs locally. Five Qoder Desktop Automations (times in `config/schedule.yaml`, Asia/Singapore)
start runs in this repo on the owner's laptop; `agents/local-runner.md` is the agent's procedure.
The local agent fetches data through the desktop Moomoo connector and runs Python; Python does all
arithmetic. Each run ends with `scripts/finalize_run.py`, which commits `state/` and `logs/` only.
Model: `fast` for us_open, us_mid and us_close; `efficient` for pre_market and daily_review.

Cloud use is stateless and one turn. pre_market calls Scout then Skeptic; daily_review calls the
coach (`cloud/route_b/seats.json`). `cloud/route_b/seat_call.py` creates the session, sends one
message, waits for the terminal state and reads the reply. Each prompt carries every input it needs
(candidates, catalyst notes, prior plan); seats read no files and have no memory store. Python
validates the JSON and writes `state/catalysts.json`, `state/skeptic.json`, `state/plan.json` and
`state/advice.json`. Credits are logged per call in `logs/cloud_calls/<SGT date>.jsonl`; a call above
`alert_credits` (10) raises an alert, and a pre_market total above 20 credits sets `merge_cloud_calls`.
`max_credit_cost` is not a hard stop, so the prompts stay minimal: JSON out, no file reads.
Measured 2026-11-18: one Scout turn over 6 tickers (7 web searches) cost 45.25 credits against a
budget of 8.00, so search count, not call count, drives cost; per-ticker prompts are capped before
any paid run.

Why the cycle is not a cloud session: in-session writes to the mounted memory store were not
persisted across sessions (`sess_PLACEHOLDER_SESSION`: files written in-sandbox under
`/data/.qoder/awareness` were absent from `ftsd-state` in a later session; only the API-created
`state/CONTROL.md` persisted), and Forward refuses a session whose resolved template config carries
a credential (`cloud/forward/apply_forward.py`), so the token cannot be handed to a cloud template.
Local state in this project folder is therefore the source of truth.

Slack: Forward channel sinks cover DingTalk, Feishu, WeCom, WeChat and Teams, and API-created
sessions carry no sink of their own, so cloud seats cannot post to Slack. The local scripts post the
pre_market plan, every live run summary and the daily review through an incoming webhook read from
`SLACK_WEBHOOK_URL` at call time; the URL is never printed or stored.

Market data: the local agent saves a projected snapshot (only the fields `market_data.py` reads) and
the last three daily bars per ticker (`quote_cur_kline`). `scripts/roll_bars.py` merges them onto the
previous session's raw klines for the session date, drops the still-forming bar, and treats the same
date with different values as an error. The first session after a gap falls back to a full history
pull. Raw files stay under `data/raw/` (gitignored).

## Competition rules that are hard blocks in code
- Only the dedicated competition paper account counts. Any other account: refuse.
- Only US-listed stocks, ETFs (and options, which we do not use). Price >= US$1, market cap >= US$500M.
- Max 200 executed orders a day, 100 positions, 40% in one stock (ours: 30 / 8 / 10%).
- No reset card or fund-restore feature, ever.
- Final results use the regular-session close on the final day (Fri 27 Nov, half day). After-hours trades that day do not count.
- Fees: US$0.99 per stock order, plus US$0.000166 per share sold. Include them in P&L.
- Fills need real market volume; orders may fill partially. Reconcile every run.

## Seats
desk-head (coordinator), quant (researcher: signals), scout (researcher: news), skeptic (researcher: the case against), risk-officer (auditor), trader (executor), scribe, coach. System prompts in agents/*.md, used verbatim.

## Least privilege
- Moomoo trading tools: allowed for trader only. Quote tools: quant and trader. Nothing on always_ask.
- Pin skill and sub-agent versions on every agent that trades.

## State
Sandboxes are wiped after a session. scripts/ and config/ come from the frozen read-only runtime skill; state/, logs/, memory/, dashboard/ and docs/SPEC.md live in one Memory Store, ftsd-state, mounted read_write. The broker is the source of truth for positions. state/runs.json stops duplicate runs.

Memory Store files are capped at 100 KiB. Python keeps every physical file at or below
96 KiB: journals use daily, append-only segments with same-day overflow and a fixed-cardinality
logs/index.json. Readers discover all segments in chronological and numeric segment order;
the index is not an authority for history. An oversized single journal record is missing and
refused before append. Decision writers pass the NY session date explicitly.

All other JSON and text writes use desk_common.write_json/write_text; oversized snapshots
become a small hash/count manifest plus immutable UTF-8 chunks in <filename>.parts/<sha256>/.
desk_common.read_json/read_text verifies and reconstructs the full content. No trades, run
keys, risk inputs, lessons or evidence are dropped. Agent-authored memory, including
memory/cases/, must use the same Python helpers or persistence_audit.py --write-text/--append-text
with --input pointing to a scratch UTF-8 file; never write the persistent files directly.
The dashboard preserves full data.json and paginates capped HTML; long display text is marked
shortened, not changed in the full data. Startup audits all mounted persistent files and
sets FROZEN if a physical file exceeds the writer cap. Only a human clears FROZEN.

The committed replay capture declares `last_closed_session` in its `meta.json`. The loader drops
every bar dated after it, so no signal, screen or replay session can see a bar for a session that
has not closed, and it fails on any ticker with more than one kline file.

## Market-data retries and daily-bar cache
The agent fetches market data through the Moomoo MCP. A rate-limited response (`ret_code -11`,
HTTP 429, "too many requests") is retried with `data.retry.backoff_seconds` up to
`data.retry.max_attempts`; any other error is final at once. The agent records every attempt in the
run's MCP error log and `scripts/market_data.py --final-errors` counts only keys whose last attempt
failed. `run_cycle.py --mcp-errors N` receives that final count, so throttled-then-successful calls
never reach the integrity kill; three final failures still freeze the desk.
Completed daily bars are cached in `state/market_data/bars/`, keyed by NY `session_date`.
pre_market fetches klines and writes the cache; later runs on the same NY session date reuse it and
fetch only the snapshot. A missing, stale or corrupt cache falls back to raw klines, and anything
absent is `missing`.

## Cost controls and the run summary
Under Route B the desk-head coordinator is not started, so no per-run desk-head session exists:
the three order runs use Fast and pre_market and daily_review use Efficient. Cloud seat sessions are
created by the scripts with a budget from `cloud/route_b/seats.json` (`budget: {"type": "limit",
"max_credit_cost": ...}`), because the Forward Schedule API has no budget field and `max_credit_cost`
is not a hard stop; every call's credits are logged and a call above `alert_credits` raises an alert.
Within a run each seat makes one tool call per step, batches
shell work into one command, and never reads `scripts/`, `tests/`, `data/cache/` or
`data/raw/` into context.

A live run writes `state/run_summary.json` (schema 1, under 20 KB). It holds the headline,
control state, regime, equity, assessment, participation, skeptic availability, market
outlook, MCP final-error count, counts, at most 8 candidate rows, 40 skip rows, 10 exits,
12 verdicts, the post-mortem summary and a `memory_sync` slot. Agents read that file and
`state/approved_orders.json`; they do not read `state/candidates.json` or script output
they did not run. A dry run writes no run summary, exactly like journals and runs.json.
Early exits (outside the window, closed market, duplicate run, missing data) write none.

If the moomoo CLI is present in the cloud image (`data/capabilities.json`, rewritten by
`bootstrap.sh` at every session start), the agent uses `scripts/fetch_klines.py` for daily
bars: one command, 33 payloads kept out of the model context. The command converts the
CLI's `kline_list` JSON into the same raw shape the MCP tools produce and writes one file
per ticker. If the CLI is absent, unauthenticated or fails, the skill falls back to the
Moomoo MCP tools and records the attempt in `mcp_errors.jsonl`.

Seat models: desk-head, risk-officer, trader and scribe run Fast. Quant and scout (which
do the research work) run Ultimate. Skeptic and coach run a different model family from
quant and scout (`qmodel_latest`, Qwen). `cloud/forward/seats.yaml` in the repo is the
manifest; nothing here changes entry, exit, sizing, stops or any protected config section.

## Memory sync
`scripts/sync_memory.py` pushes state/, logs/, memory/, dashboard/ and docs/ to ftsd-state
through the Forward Memory Store API whenever `--sync-memory` is set or `FTSD_MEMORY_STORE`
is in the environment. It compares SHA-256 with the store, so unchanged files cost one list
call, and it never deletes. Chunked files and their `.parts` mirror one-to-one. The token
comes from `FTSD_MEMORY_TOKEN` or `QODER_PAT` only and is never printed. run_cycle pushes at
the end of every live run, including a FROZEN run; the trader pushes right after it writes
the ledger. A final failure is recorded in `state/sync_status.json` and reported as
`missing: memory sync` in the run summary. The next live run then rebuilds the ledger's open
positions from the broker snapshot: matching tickers keep their desk metadata and take the
broker quantity, and any ticker present on only one side freezes the desk instead of guessing.
After such a failure the trader takes open entry orders from the broker's order list rather
than the stale ledger, so a pending order that filled or vanished at the broker is not trusted
from the file.

## Day P&L
`risk_guard.assess` measures day P&L from the previous session's closing equity. On the first
session of a state, or after a missed close, it uses the first broker mark of that session, stored
in `state/ledger.json` as `session_open`. If that is absent it reports `missing`, skips
`drawdown_ladder[0]` and blocks new entries; it never substitutes `starting_equity_usd`. `us_close`
logs an equity row every session, including a FROZEN run.

## Control states (state/CONTROL.md holds one word)
RUN = normal. HALT = exits only. FROZEN = no orders at all until a human clears it.

## Risk multiplier
`risk_guard.assess` recomputes the effective risk multiplier at the start of every run from current
state: probation x `drawdown_ladder` x `invalidation`, floored at `runtime.risk_multiplier_floor`.
The ladder has three rungs: `day_pnl <= -1.5%` (no new entries today), `dd >= 4%` (two-session
cooldown, then half size until recovery) and `dd >= 6%` (KILL). The 2% half-risk rung was removed on
2026-11-17 with the explicit approval phrase; no rung other than those three remains.

The `dd >= 4%` rung runs a small state machine that lives in `state/ledger.json` as
`drawdown_guard`, not in config. A fresh crossing enters a two-session cooldown: the trigger session
and the next session block new entries and tighten stops to 1 ATR. After the cooldown, new entries
resume at the recovery multiplier (0.5x) even while drawdown is still at or above 4%. The state
returns to normal, and full size, when drawdown is at or below 2%. A new cooldown re-arms only on a
fresh crossing: drawdown must first fall back below 4%, either during the recovery phase or after
the state clears at 2%; staying at or above 4% while in cooldown or recovery never restarts it. The record
is keyed by session, so a same-session rerun neither advances the cooldown nor re-arms it. The
`dd >= 6%` KILL is evaluated independently and still fires during the recovery phase.

That computed value is returned in the assessment and is the only value sizing may use. The copy
written to `state/ledger.json` is a record for the dashboard and the journal; no code reads it back
as an input. No rule writes the multiplier to config.

`invalidation[0]` is enforced in two places. On a below-both session `screen_entries` restricts
candidates to the defensive cluster at half size, and `risk_guard.evaluate` independently rejects a
non-defensive buy and halves a defensive buy that was not already sized with the regime multiplier.
An order that bypasses the screen is still refused.

## Kill switch
When `kill_switches.drawdown` fires, pending entry orders are cancelled and every open position is
exited. If the run can place orders, the cancels and the exit orders are sent in that same run. If
the market is closed, or an exit does not fill, `ledger.flatten_pending` keeps the exit queued and it
is retried at the next run that can place orders.

## Catalyst labels
The scout labels every catalyst HARD (earnings, filing, official announcement), SOFT (analyst
note, sector move) or RUMOR (unconfirmed) and records its sources and `as_of` time in
`state/catalysts.json`:

`{"score": 1, "reason": "...", "sources": ["url"], "label": "HARD", "as_of": "2026-11-17T21:20:00+08:00", "next_earnings_sessions": 12}`

A non-zero catalyst with no label, no source or no time is `missing` and blocks the entry. A RUMOR
alone never earns an entry: `screen_entries` skips it with `catalyst.label: RUMOR`, whatever the
score. A score-0 catalyst needs no label. Labels gate entries only; they do not change exits,
sizing, stops or any config value.

## Skeptic gate
The skeptic runs once a day, in pre_market, on at most 3 candidates that passed the risk-officer.
It writes `state/skeptic.json`, keyed to the New York session date:

`{"session_date": "YYYY-MM-DD", "run": "pre_market", "votes": {"NVDA": {"vote": "BUY", "reason": "...", "sources": ["url"], "reviewed_at": "..."}}}`

At us_open, `screen_entries` applies the votes after ranking: BUY keeps a candidate; WAIT or SKIP
blocks it (`skeptic.vote`); a candidate with no vote this session is treated as WAIT
(`skeptic.no_vote`); a missing, unreadable or stale file blocks every new entry
(`skeptic.missing`) and run_cycle logs the warning. Only the first 3 votes are read; an unknown
vote value is WAIT. The gate can only remove an entry. It runs after ranking, so a vetoed slot
stays empty, and no skeptic figure reaches sizing: share counts come only from `risk_guard`.
pre_market screens without the gate because its verdicts are the skeptic's input and it creates no
order.

## Runs (Asia/Singapore time)
Route B: these five times are Qoder Desktop Automations (local execution) whose schedule is copied
in `config/schedule.yaml`; they are not read from the frozen `calendar` section.
- pre_market 21:30 Mon-Fri: research and plan, no orders; the skeptic votes here. Posted to Slack.
- us_open 22:50 Mon-Fri: full cycle.
- us_mid 01:30 Tue-Sat: exits only.
- us_close 04:30 Tue-Sat: exits only, equity log.
- daily_review 09:00 Tue-Sat: coach post-mortem, dashboard, daily report to Slack.
The simulated-order API has no broker-side stop fields, so our stops remain synthetic: checked at us_open, us_mid and us_close. The organiser's slides show app stop types; that does not extend the tool schema.
Schedules send only the run name. Holiday (26 Nov), half day and flatten (27 Nov), day-one half size and event blocks are applied by scripts/run_cycle.py.

## Informational briefing additions
The strategy remains frozen at `strategy-freeze-v1`. Only the unprotected `participation` and
`outlook` sections are added; entry, exit, sizing, risk and calendar are unchanged. These sections
change the audit config hash, not trading decisions.

The daily report shows distinct tickers with positive recorded fills in the competition window,
through the report's NY session. Repeated buys, sells and partial fills of one ticker count once.
An absent fill journal represents no recorded fills; missing fields are reported as `missing`.
At every configured `participation.check_run` on or after `participation.check_date`, a count below
`participation.min_distinct_tickers` produces a warning for desk-head's summary and configured
Slack channel. It never forces a trade or changes a verdict.

Explicit plumbing tests carry `test_fire: true` through tickets, pending orders, positions and
fills. Their order `text` starts with `TEST_FIRE`; `logs/fills/<NY-date>[-segment].csv` stores the `test_fire` column.
They and their exits are excluded from distinct tickers and shown separately as test trades on
the dashboard. A genuine later fill of the same ticker counts normally. No test order is created
automatically and no approval, entry, exit, sizing or risk guard is bypassed. Existing CSV files
must have the current header; a mismatched header fails rather than corrupting an append-only log.

The pre_market plan opens with the informational market outlook from Python. SPY regime votes
+1 / 0 / -1 for above_both / above_one / below_both; the configured one-week sector ETF breadth
votes +1 above the bullish boundary, -1 below the bearish boundary, otherwise 0. A positive sum
is Bullish, negative Bearish, zero Neutral. A same-day US hot-calendar event at the configured
importance moves the label one step to Neutral. Boundaries are inclusive. Completed Moomoo daily
closes supply sector returns; the fully paginated, date-stamped Moomoo hot calendar supplies events.
An empty successful hot list is valid, but is not a complete inventory of events. Unavailable
inputs produce `missing`, never a fabricated outlook or a new trading gate. Organiser events in
memory/catalysts.md may be mentioned separately; neither they nor the outlook feed scout scores,
the skeptic or any decision arithmetic.

## Orders
Schema rechecked read-only on 2026-11-17: `sim_trade_input_order.order_type` enumerates only
`1 = Limit` and `3 = Market`. All other input fields are `acc_id`, `market`, `symbol`,
`order_side`, `qty`, `price`, `order_trade_time_type` and `text`; there are no stop, trailing,
trigger or auxiliary-price fields. `sim_trade_modify_order` accepts only `acc_id`, `market`,
`order_id`, `new_qty` and `new_price`. The simulated account list identifies configured account
9900001 as the Moomoo x Qoder AI Paper Trading Agent Challenge account with market_id 100.
Schema discovery is global, not an account-specific order request; no order was sent to probe support.

- The paper API exposes limit and market orders only. It has no time-in-force field and no broker-side stop, stop-limit or trailing orders, so `entry.order.time_in_force: day` is strategy intent, not an API parameter.
- Because there is no day TIF, the trader cancels any unfilled entry order at the start of the next run.
- Stops are synthetic: stored in the ledger and checked at us_open, us_mid and us_close.

## One entry point
scripts/run_cycle.py --run {pre_market|us_open|us_mid|us_close|daily_review} [--dry-run] does all arithmetic. Agents add only catalyst judgement, execution, explanation.

## Decision record (logs/decisions/<NY-date>[-segment].jsonl, one JSON object per line)
ts_sgt, run, ticker, action (ENTER/EXIT/SKIP/REJECT/RESIZE), technical_score, components, catalyst_score, catalyst_reason, catalyst_label, catalyst_as_of, sources, regime, shares, price, stop, risk_usd, fees_usd, rule_fired, skeptic_vote, skeptic_reason, approval_id, order_id, fill_price, filled_qty, trade_id, config_version.

## Replay and the judgement gates
`screen_entries(replay_bypass=True)` turns off the catalyst-label and skeptic gates for
`scripts/replay.py` and the robustness lab only; the committed capture has no historical labels or
votes. The flag has no path into `run_cycle.py` (no parameter, no CLI option), and neither gate is
tested historically. See docs/REPLAY.md and docs/ROBUSTNESS.md.
