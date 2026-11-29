## Submission
- Deck: https://yzzzydus.github.io/us-trend-desk/deck/
- Demo video: demo/US-Trend-Desk-demo.mp4
- Result (17-27 Nov): final NLV US$100,000.61, 0% max drawdown; SPY -2.15% same window.

# US Trend Desk — agent submission

US-listed stocks and ETFs, competition paper account only, paper trading only. This package
contains the eight seat prompts, the Python desk, its skills, config, evals, tests and evidence
docs. It is a template: account and Qoder cloud identifiers are placeholders (see
`SANITIZATION.md`).

## Architecture (10 lines)

1. Python owns every number: signals, sizing, risk, ledger, reports; the model never computes a price or size.
2. `scripts/run_cycle.py` is the single entry point for pre_market, us_open, us_mid, us_close and daily_review.
3. `config/strategy.yaml` and `config/risk.yaml` are the only sources of trading parameters.
4. `scripts/market_data.py` reads a captured snapshot and daily bars; no in-cycle network guessing.
5. `scripts/signal_engine.py` scores trend, MACD, RSI, relative strength and volume.
6. `scripts/risk_guard.py` applies position, cluster, sector, heat, cash, drawdown and integrity rules.
7. `scripts/order_executor.py` turns approved intent into limit tickets; dry runs never send.
8. Cloud seats are stateless and JSON-only: Scout and Skeptic in pre_market, Coach in daily_review.
9. `scripts/finalize_run.py` commits only `state/` and `logs/`; `state/CONTROL.md` is the human override.
10. Evals replay five fixed scenarios through the real cycle and compare canonical digests.

## Setup

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt   # Windows
.venv/bin/python -m pip install -r requirements.txt           # macOS/Linux
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe scripts/run_evals.py
```

## Run a dry cycle

Dry mode writes `state/candidates.json` and `state/approved_orders.json` only; it never sends an
order. It needs a captured raw session under `data/raw/<NYSE date>/`.

```bash
.venv/Scripts/python.exe scripts/run_cycle.py --run us_open --dry-run \
  --raw-dir data/raw/2026-11-18 --now 2026-11-18T15:00:00+00:00
```

The five evals are broker-free and are the quickest end-to-end check:
`.venv/Scripts/python.exe scripts/run_evals.py`.

The frozen replay capture `data/market_data/` and the site source are shipped so the full suite
runs offline. `data/raw/` and `logs/` are not shipped; supply your own capture for a live dry cycle.

## Go live

Order automations in this project ship dry (`--dry-run`). Going live is a deliberate owner step:

1. Replace the `accounts.competition_account_id` placeholder in `config/strategy.yaml` with the
   competition paper account, and confirm its type with the broker before the first order.
2. Run the evals and a dry cycle on the same session; confirm zero live orders.
3. Remove `--dry-run` from the three order automations (or call
   `scripts/automation_run.py execute --run <run> --mode live`) and keep the pre_market and
   daily_review schedules unchanged.
4. Start with one session: reconcile `state/ledger.json` against the broker after every run.

Never point any script at a real-money account. Any account other than the confirmed competition
paper account is refused in code.

## HALT and resume

Write `HALT` (exits and stop management only) or `FROZEN` (no orders at all) to
`state/CONTROL.md`. Drawdown and integrity rules set these states themselves. Clearing a HALT is a
two-step owner action:

```bash
.venv/Scripts/python.exe scripts/resume_gate.py check  --positions <raw sim_trade_position_list reply>
.venv/Scripts/python.exe scripts/resume_gate.py resume --positions <same reply> --confirm resume
```

`resume` refuses while the ledger and broker positions differ, and never edits the ledger or sends
an order.

## Results

Paper account, 17–27 November 2026. Final NLV $100,000.61 on a $100,000.00 start: +$0.61
(+0.0006%), max drawdown 0.0%. Sharpe 6.00 annualised (0.378 daily, n = 7 daily close-to-close
returns) — the desk's own calculation; the organiser computes the official one.

Zero live trades and zero live closed trades. One supervised intraday test round trip (GLD,
19 Nov, 6 shares): +$2.60 gross, $1.99 fees, +$0.61 net. Every live entry candidate failed an
entry gate, so capital deployed was 0% at every close (6 closes). Backtest and robustness
evidence is in `docs/ROBUSTNESS.md` (the working repository's `logs/` tree is not shipped).

## Sanitization

Account numbers and Qoder cloud identifiers were replaced with placeholders. `SANITIZATION.md`
lists every hit and replacement. No secret values are included.

Package built 2026-11-28. MIT licensed (see `LICENSE`).
