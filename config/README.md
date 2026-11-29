# Config

`strategy.yaml` and `risk.yaml` are the source of truth. Code reads them; nothing may hard-code a
symbol, size, offset, threshold or session.

## Protected sections

Changing any of the following requires the desk owner's explicit approval in the owner's own words;
the shipped default is to refuse:

- `risk.yaml`: `limits`, `competition_rules`, `drawdown_ladder`, `control_states`, `kill_switches`, `invalidation`
- `strategy.yaml`: `calendar`

Everything else is still a config change, not a code change: edit YAML and let the tests re-derive
the digests. Never edit config during a scheduled run.

## Placeholder account

`accounts.competition_account_id` ships as `9900001`, a placeholder. Replace it only with the
confirmed competition paper account. The other paper accounts listed in `AGENTS.md` are refused by
`scripts/load_config.py`.

## Files

- `strategy.yaml` — universe, signals, exits, fees, sessions, calendar, outlook.
- `risk.yaml` — position/cluster/sector/heat/cash limits, drawdown ladder, kill switches, controls.
- `schedule.yaml` — automation times and dry/live mode per run.
- `tracking.yaml` — reporting windows and alert thresholds.
