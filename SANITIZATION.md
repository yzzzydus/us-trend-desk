# Sanitization report

The package was built from the working workspace by `tools/build_submission.py` with a whitelist.
Excluded: `.git/` and all history (files only), `state/`, `logs/`, `data/raw/`, `data/cache/`,
`data/validation/`, `data/verify/`, `site/dist/`, `dist/`, caches (`__pycache__`, `.pytest_cache`),
`.venv/`, `.env*`, credentials and the generated `*.qoder.site` descriptor. The frozen replay
capture `data/market_data/` and the site source are shipped so the replay, universe and site tests
run offline; the built site bundle is not.

## Excluded from the package

| Path | Why |
|---|---|
| `media/` | screen recordings and captures of the desk owner's machine |
| `data/cache/` | cached downloads |
| `data/validation/` | ad-hoc validation output |
| `dashboard/` | local dashboards |
| `.qoder/` | editor and agent configuration |
| `state/` | live desk state, including state/run_records/ raw broker replies |
| `site/dist/` | built site bundle (served by Qoder Sites, not shipped) |
| `dist/` | build output and earlier packages |
| `*.qoder.site` | generated site descriptor (rewritten by each publish) |
| `.env, .env.*` | secrets |
| `<userprofile>` | no file outside the workspace whitelist; text scan rejects user-home paths |
| `scripts/build_deck*, scripts/deck_v2*, tests/test_build_deck.py, tests/test_deck_v2.py` | presentation toolchain; deck renders from local art and is a separate deliverable |
| `scripts/net_keepalive.py, tests/test_net_keepalive.py, config/network.json` | owner-machine network keepalive; its config names the owner's Wi-Fi profiles |

Nothing under the desk owner's user profile is copied; the builder only walks the workspace
whitelist, and the secret scan rejects any remaining user-home path or credential.

## Replacements

| File | Kind | Original | Placeholder | Hits |
|---|---|---|---|---|
| `AGENTS.md` | account id | `21…` | `9900002` | 1 |
| `AGENTS.md` | account id | `21…` | `9900003` | 1 |
| `AGENTS.md` | account id | `21…` | `9900004` | 1 |
| `AGENTS.md` | cloud id | `idn_…13` | `idn_PLACEHOLDER_IDENTITY` | 1 |
| `AGENTS.md` | cloud id | `mems…is` | `memstore_PLACEHOLDER_STATE` | 2 |
| `AGENTS.md` | cloud id | `mems…vs` | `memstore_PLACEHOLDER_DEFAULT` | 1 |
| `AGENTS.md` | cloud id | `sess…qv` | `sess_PLACEHOLDER_SESSION` | 2 |
| `AGENTS.md` | cloud id | `tmpl…5c` | `tmpl_PLACEHOLDER_DESK_HEAD_SOURCE` | 1 |
| `AGENTS.md` | cloud id | `tmpl…c7` | `tmpl_PLACEHOLDER_TRADER_SOURCE` | 1 |
| `agents/local-runner.md` | account id | `21…` | `9900002` | 1 |
| `agents/local-runner.md` | account id | `21…` | `9900003` | 1 |
| `agents/local-runner.md` | account id | `21…` | `9900004` | 1 |
| `agents/local-runner.md` | account id | `58…` | `9900001` | 3 |
| `cloud/forward/seats.json` | cloud id | `idn_…13` | `idn_PLACEHOLDER_IDENTITY` | 1 |
| `cloud/forward/seats.json` | cloud id | `mems…is` | `memstore_PLACEHOLDER_STATE` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…d6` | `tmpl_PLACEHOLDER_QUANT` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…ef` | `tmpl_PLACEHOLDER_COACH` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…f5` | `tmpl_PLACEHOLDER_SCOUT` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…e1` | `tmpl_PLACEHOLDER_TRADER` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…5c` | `tmpl_PLACEHOLDER_DESK_HEAD_SOURCE` | 2 |
| `cloud/forward/seats.json` | cloud id | `tmpl…fd` | `tmpl_PLACEHOLDER_SCRIBE` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…46` | `tmpl_PLACEHOLDER_RISK_OFFICER` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…3d` | `tmpl_PLACEHOLDER_SKEPTIC` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…77` | `tmpl_PLACEHOLDER_DESK_HEAD` | 1 |
| `cloud/forward/seats.json` | cloud id | `tmpl…c7` | `tmpl_PLACEHOLDER_TRADER_SOURCE` | 1 |
| `cloud/route_b/seats.json` | cloud id | `idn_…13` | `idn_PLACEHOLDER_IDENTITY` | 1 |
| `cloud/route_b/seats.json` | cloud id | `tmpl…28` | `tmpl_PLACEHOLDER_ROUTE_B_SKEPTIC` | 1 |
| `cloud/route_b/seats.json` | cloud id | `tmpl…93` | `tmpl_PLACEHOLDER_ROUTE_B_COACH` | 1 |
| `cloud/route_b/seats.json` | cloud id | `tmpl…8c` | `tmpl_PLACEHOLDER_ROUTE_B_SCOUT` | 1 |
| `config/strategy.yaml` | account id | `58…` | `9900001` | 1 |
| `docs/FIRE_DRILL.md` | account id | `21…` | `9900002` | 3 |
| `docs/FIRE_DRILL.md` | account id | `21…` | `9900003` | 3 |
| `docs/FIRE_DRILL.md` | account id | `21…` | `9900004` | 3 |
| `docs/FIRE_DRILL.md` | account id | `58…` | `9900001` | 5 |
| `docs/LOCAL_RUNNER.md` | account id | `21…` | `9900002` | 1 |
| `docs/LOCAL_RUNNER.md` | account id | `21…` | `9900003` | 1 |
| `docs/LOCAL_RUNNER.md` | account id | `21…` | `9900004` | 1 |
| `docs/LOCAL_RUNNER.md` | account id | `58…` | `9900001` | 3 |
| `docs/REPLAY.md` | path/owner | `<removed>` | `<workspace>` | 1 |
| `docs/SPEC.md` | account id | `58…` | `9900001` | 1 |
| `docs/SPEC.md` | cloud id | `sess…qv` | `sess_PLACEHOLDER_SESSION` | 1 |
| `evals/cases/cap_breach/state/broker_cash.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/cap_breach/state/broker_positions.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/dry_run_us_open/state/broker_cash.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/dry_run_us_open/state/broker_positions.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/frozen_sends_nothing/state/broker_cash.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/frozen_sends_nothing/state/broker_positions.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/integrity_frozen/state/broker_cash.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/integrity_frozen/state/broker_positions.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/rumor_blocked/state/broker_cash.json` | account id | `58…` | `9900001` | 1 |
| `evals/cases/rumor_blocked/state/broker_positions.json` | account id | `58…` | `9900001` | 1 |
| `memory/CHANGELOG.md` | account id | `58…` | `9900001` | 6 |
| `memory/CHANGELOG.md` | path/owner | `<removed>` | `owned by the desk owner` | 1 |
| `scripts/broker_snapshot.py` | account id | `21…` | `9900002` | 1 |
| `scripts/broker_snapshot.py` | account id | `21…` | `9900003` | 1 |
| `scripts/broker_snapshot.py` | account id | `21…` | `9900004` | 1 |
| `scripts/fire_drill.py` | account id | `21…` | `9900002` | 2 |
| `scripts/fire_drill.py` | account id | `21…` | `9900003` | 2 |
| `scripts/fire_drill.py` | account id | `21…` | `9900004` | 2 |
| `scripts/load_config.py` | account id | `21…` | `9900002` | 1 |
| `scripts/load_config.py` | account id | `21…` | `9900003` | 1 |
| `scripts/load_config.py` | account id | `21…` | `9900004` | 1 |
| `scripts/sync_memory.py` | cloud id | `mems…is` | `memstore_PLACEHOLDER_STATE` | 1 |
| `skills/order-executor/SKILL.md` | account id | `21…` | `9900002` | 1 |
| `skills/order-executor/SKILL.md` | account id | `21…` | `9900003` | 1 |
| `skills/order-executor/SKILL.md` | account id | `21…` | `9900004` | 1 |
| `tests/fixtures/moomoo_real/account.json` | account id | `21…` | `9900002` | 1 |
| `tests/fixtures/moomoo_real/account.json` | account id | `21…` | `9900003` | 1 |
| `tests/fixtures/moomoo_real/account.json` | account id | `21…` | `9900004` | 1 |
| `tests/fixtures/moomoo_real/account.json` | account id | `21…` | `9900005` | 1 |
| `tests/fixtures/moomoo_real/account.json` | account id | `21…` | `9900006` | 1 |
| `tests/fixtures/moomoo_real/account.json` | account id | `21…` | `9900007` | 1 |
| `tests/fixtures/moomoo_real/account.json` | account id | `54…` | `9900008` | 1 |
| `tests/fixtures/moomoo_real/account.json` | account id | `58…` | `9900001` | 1 |
| `tests/test_broker_snapshot.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_broker_snapshot.py` | account id | `21…` | `9900003` | 1 |
| `tests/test_broker_snapshot.py` | account id | `21…` | `9900004` | 1 |
| `tests/test_flatten_ladder.py` | account id | `58…` | `9900001` | 2 |
| `tests/test_journal_reports.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_load_config.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_nlv.py` | account id | `58…` | `9900001` | 1 |
| `tests/test_order_completion.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_order_completion.py` | account id | `21…` | `9900003` | 1 |
| `tests/test_order_completion.py` | account id | `21…` | `9900004` | 1 |
| `tests/test_order_executor.py` | account id | `21…` | `9900002` | 3 |
| `tests/test_order_executor.py` | account id | `21…` | `9900004` | 2 |
| `tests/test_order_executor.py` | account id | `58…` | `9900001` | 1 |
| `tests/test_order_phase.py` | account id | `21…` | `9900002` | 3 |
| `tests/test_relay_rehearsal.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_resume_gate.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_resume_gate.py` | account id | `58…` | `9900001` | 1 |
| `tests/test_risk_guard.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_risk_guard.py` | account id | `21…` | `9900003` | 1 |
| `tests/test_scheduled_run.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_seat_call.py` | cloud id | `tmpl…73` | `tmpl_PLACEHOLDER_TEST_DEFAULT` | 1 |
| `tests/test_tracking.py` | account id | `21…` | `9900002` | 1 |
| `tests/test_tracking.py` | account id | `58…` | `9900001` | 1 |
| `tests/test_watchdog.py` | path/owner | `<removed>` | `http://hooks.slack.com/services/EXAMPLE` | 1 |
| `tests/test_watchdog.py` | path/owner | `<removed>` | `https://hooks.slack.com/services/EXAMPLE/EXAMPLE/EXAMPLE` | 1 |

All account numbers were replaced with distinct numeric placeholders so guard tests still prove
that only the configured competition account is allowed. All Qoder cloud resource identifiers
(identity, memory stores, session, source and published template ids) were replaced with stable
role-named placeholders. Placeholder ids are fake and cannot address a real vault, environment,
memory store or template. No vault id or environment id appears in the shipped files.

## Secret scan

The builder scans every shipped text file for Slack and GitHub tokens, OpenAI-style keys, AWS keys,
bearer tokens, `QODER_PAT` / `FTSD_MEMORY_TOKEN` assignments, email addresses and user-home paths,
and re-checks every original account and cloud id. The build fails if any hit remains. Slack stubs
in tests use the literal `EXAMPLE`/`TEST`/`T00000` path segments and the only e-mail-looking strings
sit on RFC 2606 reserved hosts (`.invalid`, `.test`); those are test fixtures, not credentials.

The only intentionally retained external identifiers are public API hostnames and the private desk
site URL; neither grants access. Secrets are referenced by environment-variable name only.
