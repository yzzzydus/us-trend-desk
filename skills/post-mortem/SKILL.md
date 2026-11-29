---
name: post-mortem
description: Use at daily_review (coach seat) to measure closed trades - win rate, average R and expectancy by market, score component and exit type - and draft lessons plus at most one fenced parameter change for the coach to consider.
---

# post-mortem

```
.venv/Scripts/python.exe scripts/post_mortem.py --date <NY date> [--strategy ...] [--risk ...] \
    [--tickers ...] [--state-dir state] [--out-dir logs/post_mortem] [--gate ...] [--changelog ...]
```

- Reads `state/ledger.json` `closed_trades` (net of fees, R = net P&L / initial risk).
- Persistent reports, CHANGELOG, lessons and cases use desk_common capped text/JSON I/O.
  Read with read_text/read_json and write or append with write_text/write_json/append_text;
  files above 96 KiB become hash-verified UTF-8 chunks, with no evidence or trade history lost.
  Never read a chunk manifest as the report or write a persistent memory directly.
- Breakdowns: overall, by market, by score component (on vs off), by exit type, by technical score.
- Writes `logs/post_mortem/<date>.md` (lessons draft, numbers) and `<date>.json`.
- **At most one** proposed change, in a ` ```yaml coach_fence ` block, only for keys in
  `risk.yaml coach_fence.editable`, only within the schema bounds, and only once the sample
  reaches the `invalidation` closed-trades threshold. Evidence = trade ids.
- The coach gate is mandatory: the change is drafted only when `logs/robustness/gate.json`
  (written by `scripts/robustness.py`) shows the new value is not worse out-of-sample and sits
  on a plateau. Without a passing entry the change is refused, rendered as
  ` ```yaml coach_refused ` in the report, and the refusal with its reason is appended to
  `memory/CHANGELOG.md`. Missing or unmatched gate evidence fails closed.
- It only drafts. The coach applies a change (max `coach_fence.max_changes_per_day`) and records
  the evidence in `memory/CHANGELOG.md`. Anything under limits, competition_rules,
  drawdown_ladder, control_states, kill_switches, invalidation or calendar is never proposed.
