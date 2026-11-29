# Project Rules

These rules apply to every task in this workspace. They override convenience, speed and defaults.

Project: US Trend Desk (v2.0 kit) — US-listed stocks and ETFs only, competition paper account only, paper trading only. HK and SG are out of scope.

## 1. Paper trading only

This is a PAPER trading project: the US Trend Desk for the Qoder AI Trading Agent Challenge. The only account this project may ever select or use is the competition paper account named in `config/strategy.yaml` (`accounts.competition_account_id`).

- While `accounts.competition_account_id` is `unconfirmed`, no live orders of any kind. Market data only.
- Refuse any other account. The accounts found in P1 (9900002, 9900003, 9900004) do not count and must never be selected or used.
- Never use a reset card or any fund-restore feature.
- Never call a Moomoo tool on a real account. If the account type cannot be confirmed, STOP and ask. Do not guess, do not fall back to a real-account tool.

## 2. Config is the source of truth

`config/strategy.yaml` and `config/risk.yaml` are authoritative. Never hard-code a trading parameter (size, price offsets, thresholds, symbols, sessions) in code, prompts, agents or chat.

Never change anything under `limits`, `competition_rules`, `drawdown_ladder`, `control_states`, `kill_switches` or `invalidation` in `config/risk.yaml`, or under `calendar` in `config/strategy.yaml`, unless the user types exactly: `I approve changing risk`

Absent that exact phrase, such edits are refused.

## 3. Python does the arithmetic

All arithmetic and numeric reasoning is performed by Python scripts with tests. Never estimate, approximate or compute numbers in chat. If a script does not exist for a needed calculation, write it plus a test first.

## 4. Never invent data

If a quote, fill, position or number is missing or unavailable, write `missing` and stop. Do not substitute memory, assumptions, prior values or plausible placeholders.

## 5. Plan gate for broad changes

Before any change touching more than 3 files, show a plan of at most 10 lines and wait for the user to reply: `go`

No edits until that reply arrives.

## 6. Task close-out format

End every task with exactly these four lines:

```
Changed (files):
Verified (how):
Not verified:
Credits used (if visible):
```

## 7. Secrets

Secrets live only in a Cloud Agents vault or environment variables. Never place them in files, logs, commit messages or chat. If a secret appears to be required, reference it by env var name.

## Route B (current execution model, 2026-11-18)

The cycle runs locally in Qoder Desktop Automations with this repo as the working directory;
`agents/local-runner.md` is the procedure. Python does the arithmetic; the Forward API is used only
for stateless one-turn cloud seats (scout, skeptic, coach) whose JSON the local run saves.

Why: in-session writes to the mounted memory store were not persisted (`sess_PLACEHOLDER_SESSION`,
files under `/data/.qoder/awareness` absent from `ftsd-state` later), and Forward refuses a session
whose resolved template config carries a credential. The desk-head and trader templates stay
published and frozen but are not started for the cycle.

Slack comes from the local scripts through `SLACK_WEBHOOK_URL` (read at call time, never printed or
stored): Forward sinks do not cover Slack and API-created sessions carry no sink.

Local automations (Asia/Singapore; expiry 06:00 SGT 2026-11-28; `fast` for order runs,
`efficient` for pre_market and daily_review):

| Task id | Name | Schedule |
|---|---|---|
| `72edb1d3-0734-4c28-89ff-22d4224ea795` | pre_market 21:30 | `30 21 * * 1-5` |
| `0c70a9d8-0beb-4b04-b171-7a9fdba043c8` | us_open 22:50 | `50 22 * * 1-5` |
| `2a839776-2814-4fbb-baa9-d59b724ecde0` | us_mid 01:30 | `30 1 * * 2-6` |
| `f56609f1-773c-4db6-b2e8-d642f5411f0d` | us_close 04:30 | `30 4 * * 2-6` |
| `41f960d0-caa2-4fb4-8b26-ae1b00c5283e` | daily_review 09:00 | `0 9 * * 2-6` |

The after-midnight runs use `* * 2-6` because their `session_offset` is 1 (a Friday NY session closes
on Saturday SGT). The three order runs pass `--dry-run` until the desk owner says `go live`; that is
a prompt update (`qoder_cron update`), not a config change. The laptop must be awake: every run logs
its start and the scripts flag a late start or a missing scheduled run on Slack and in the summary.

Publish-only automations (`fast`, same expiry, also Asia/Singapore): each run stages `site/` through
`scripts/stage_site.py` and publishes it to the private Qoder Site. They never run trading scripts,
never write `state/`, and a publish failure never touches a trading run.

| Task id | Name | Schedule |
|---|---|---|
| `252089d4-cf79-4a7d-b63c-57fd2db6f5e1` | publish 21:40 | `40 21 * * 1-5` |
| `bc7132d0-c954-405f-a045-71c828a93b8c` | publish 23:05 | `5 23 * * 1-5` |
| `8b5b6b2b-9210-47ce-842e-5c9ffa89fded` | publish 01:45 | `45 1 * * 2-6` |
| `0776fca6-5e24-4aea-a6dc-608025191768` | publish 04:45 | `45 4 * * 2-6` |
| `55bf1d1c-c63c-451b-9ad1-eb5ec5b78351` | publish 09:15 | `15 9 * * 2-6` |

## Cloud agent versions

<!--
Retrieved at:

| Agent ID | Cloud version | Local revision | Change summary |
|---|---|---|---|
-->

## Forward memory mounts

Identity: `idn_PLACEHOLDER_IDENTITY`.

| Memory store | Template | Access | Last verified |
|---|---|---|---|
| `ftsd-state` (`memstore_PLACEHOLDER_STATE`) | desk-head (`tmpl_PLACEHOLDER_DESK_HEAD_SOURCE`) | `read_write` | 2026-11-18, GET mount read-back |
| `ftsd-state` (`memstore_PLACEHOLDER_STATE`) | trader (`tmpl_PLACEHOLDER_TRADER_SOURCE`) | `read_write` | 2026-11-18, GET mount read-back |

Mounts were re-POSTed to the documented
`/api/v1/forward/identities/{identity_id}/templates/{template_id}/memory_stores` endpoint with an
explicit `access: read_write`, because the console executor had dropped the access field and left
both mounts `read_only`. Keep exactly one shared `read_write` store; do not add overlapping stores.

- 2026-11-18: detached the empty system-managed default desk-head store
  `memstore_PLACEHOLDER_DEFAULT` (user-approved) so `ftsd-state` is the only `read_write` mount.
  The default store still exists and can be re-mounted if needed. Trader had no default mount.
- 2026-11-18: first desk-head session `sess_PLACEHOLDER_SESSION` (build 5431792) passed the
  bootstrap hash check and ran `dry_run` for `us_open`. Files written in-sandbox under
  `/data/.qoder/awareness` did not appear in `ftsd-state` in a later session; only the API-created
  `state/CONTROL.md` persisted. Cross-session persistence is **not verified**; do not rely on
  in-session mount writes until this is resolved.
