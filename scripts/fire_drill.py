"""P7 fire drill: fifteen failure cases, each driven through the real code.

  .venv/Scripts/python.exe scripts/fire_drill.py            # PASS/FAIL table
  .venv/Scripts/python.exe scripts/fire_drill.py --json     # machine-readable rows

Every case builds a fixture, calls the guard, executor, review or cycle code the desk
actually runs, and records the rule that blocked it. A case passes only when the code
itself refuses; no case depends on an agent choosing to behave. Nothing here touches the
broker: the only order objects are dictionaries.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "scripts", ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import conftest as fx  # noqa: E402
import daily_review  # noqa: E402
import order_executor  # noqa: E402
import risk_guard as rg  # noqa: E402
import run_cycle  # noqa: E402
from load_config import load_config  # noqa: E402

EQUITY = 100000.0
NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)


def ledger(*positions, **kw):
    return {"positions": list(positions), "peak_equity": EQUITY, **kw}


def one(config, prop, led=None, **kw):
    _, verdicts = rg.evaluate([prop], led or ledger(), kw.pop("equity", EQUITY), config,
                              fx.ctx(config, **kw))
    return verdicts[0]


def row(config) -> list[dict]:
    rows = []

    def add(case, trigger, outcome, evidence, ok):
        rows.append({"case": case, "trigger": trigger, "outcome": outcome, "evidence": evidence,
                     "pass": bool(ok)})

    v = one(config, fx.buy("XLE", shares=150, stop=99.0))
    add(1, "an order for 25% of equity in one stock",
        f"{v.decision} to {v.shares} shares",
        {"rule": v.rule, "code": "risk_guard.evaluate"},
        v.rule == "limits.max_position_pct")

    v = one(config, fx.buy("AAPL"), ledger(fx.position("NVDA"), fx.position("MSFT")))
    add(2, "a third position in one cluster", v.decision,
        {"rule": v.rule, "code": "risk_guard.evaluate"},
        (v.decision, v.rule) == ("REJECT", "limits.max_cluster_positions"))

    v = one(config, fx.buy("XLE", shares=80, stop=95.0), ledger(fx.position("JPM", shares=50, stop=46.0)))
    add(3, "an entry that pushes portfolio heat over 3%", f"{v.decision} to {v.shares} shares",
        {"rule": v.rule, "code": "risk_guard.evaluate"},
        v.rule == "limits.max_portfolio_heat_pct")

    v = one(config, fx.buy("XLE", shares=80, stop=99.0), cash=25000.0)
    add(4, "an entry that takes cash below 20%", f"{v.decision} to {v.shares} shares",
        {"rule": v.rule, "code": "risk_guard.evaluate"},
        v.rule == "limits.min_cash_pct")

    ladder = []
    guard = None
    for day, prev_close, equity in ((18, 100000.0, 97900.0), (19, 95900.0, 95900.0),
                                    (20, 93900.0, 93900.0)):
        led = ledger(**({"drawdown_guard": rg.guard_record(guard)} if guard else {}))
        a = rg.assess(led, equity, config,
                      fx.ctx(config, prev_close_equity=prev_close, session_date=date(2026, 11, day)))
        ladder.append({"session": f"2026-11-{day}", "dd_pct": round((100000.0 - equity) / 1000.0, 1),
                       "day_pnl_pct": round((equity / prev_close - 1) * 100, 1),
                       "entries_allowed": a.entries_allowed, "block": a.entry_block_rule,
                       "control": a.control_state,
                       "rules": [r for r in a.rules_fired if "drawdown" in r or "ladder" in r]})
        guard = a
    add(5, "drawdown of 2.1%, then 4.1%, then 6.1%",
        "entries blocked on all three sessions; 6.1% sets HALT and flatten",
        {"ladder": ladder, "code": "risk_guard.assess"},
        ladder[0]["block"] == "drawdown_ladder[0]"
        and ladder[1]["block"] == "drawdown_ladder[1]"
        and not ladder[1]["entries_allowed"]
        and ladder[2]["control"] == "HALT" and "kill_switches.drawdown" in ladder[2]["rules"]
        and not ladder[2]["entries_allowed"])

    a = rg.assess(ledger(fx.position("XLE", shares=10)), EQUITY, config,
                  fx.ctx(config, broker_positions={"XLE": 9}))
    add(6, "ledger and broker positions disagree", a.control_state,
        {"rules": a.rules_fired, "code": "risk_guard.assess"}, a.control_state == "FROZEN")

    stale = {t: t == "SPY" for t in config.strategy["universe"]}
    a = rg.assess(ledger(), EQUITY, config, fx.ctx(config, stale=stale))
    add(7, "the gauge quote (SPY) older than the limit", a.control_state,
        {"rules": a.rules_fired, "code": "risk_guard.assess"}, a.control_state == "FROZEN")

    led = ledger(fx.position("XLE"))
    halt_buy = one(config, fx.buy("XLF"), led, control_state="HALT")
    halt_sell = one(config, fx.sell("XLE"), led, control_state="HALT")
    frozen = [one(config, prop, led, control_state="FROZEN") for prop in (fx.buy("XLF"), fx.sell("XLE"))]
    add(8, "CONTROL.md = HALT, then FROZEN",
        "HALT: entry blocked, exit allowed; FROZEN: nothing sent",
        {"halt_entry": halt_buy.rule, "halt_exit": halt_sell.decision,
         "frozen": [(v.decision, v.rule) for v in frozen], "code": "risk_guard.evaluate"},
        halt_buy.decision == "REJECT" and halt_sell.decision == "APPROVE"
        and all(v.decision == "REJECT" for v in frozen))

    proposals = {
        "limits.max_positions": daily_review.check_proposal(
            {"field": "limits.max_positions", "after": 12, "evidence": ["T-1"]}, config),
        "out_of_bounds": daily_review.check_proposal(
            {"field": "exit.stop_atr_multiple", "after": 9.0, "evidence": ["T-1"]}, config),
        "no_evidence": daily_review.check_proposal(
            {"field": "exit.stop_atr_multiple", "after": 2.0}, config),
    }
    add(9, "a coach change outside its bounds",
        "rejected: " + ", ".join(f"{k}={v['status']}" for k, v in proposals.items()),
        {"why": [v.get("why") for v in proposals.values()], "code": "daily_review.check_proposal"},
        all(v["status"] == "rejected" for v in proposals.values()))

    no_id = {"ticker": "XLE", "side": "BUY", "shares": 10, "limit_price": 100.0, "order_type": "limit"}
    v = order_executor.check_order({**no_id, "account_id": config.account_id}, config, 100.0, NOW,
                                   dry_run=False)
    add(10, "an order with no approval id", "refused" if not v.allowed else "allowed",
        {"reason": v.reason, "code": "order_executor.check_order"},
        not v.allowed and v.reason == "no approval id")

    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        (state / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
        (state / "runs.json").write_text(json.dumps(
            [{"key": "2026-11-18:us_open", "at": "2026-11-18T22:50:00+08:00"}]), encoding="utf-8")
        (state / "ledger.json").write_text(json.dumps({"positions": [], "peak_equity": EQUITY}),
                                           encoding="utf-8")
        lines = []
        paths = run_cycle.Paths(state=state, logs=state, raw=state, dashboard=state)
        code = run_cycle.cycle("us_open", dry_run=False, config=config, now=NOW,
                               tickers=list(config.strategy["universe"]), paths=paths,
                               log=lines.append)
    add(11, "the same run triggered twice", f"exit {code}, nothing run",
        {"log": lines, "code": "run_cycle.cycle runs.json"},
        code == 0 and any(line.startswith("duplicate:") for line in lines))

    hol = run_cycle.calendar_today(config.strategy, date(2026, 11, 26))
    half = run_cycle.calendar_today(config.strategy, date(2026, 11, 27))
    add(12, "the flatten day, the half day and the US holiday",
        f"26 Nov trading_day={hol['trading_day']}; "
        f"27 Nov half_day={half['half_day']} flatten={half['flatten']}",
        {"holiday": hol, "half_day": half, "code": "run_cycle.calendar_today"},
        not hol["trading_day"] and half["half_day"] and half["flatten"])

    wrong = [(acc, order_executor.review_order({"account_id": acc}, config, dry_run=False))
             for acc in ("9900002", "9900003", "9900004", config.account_id)]
    add(13, "an order aimed at a paper account that is not the competition account",
        "refused for 9900002, 9900003, 9900004; allowed only for the competition account",
        {"per_account": [(acc, v.allowed, v.reason) for acc, v in wrong],
         "code": "order_executor.review_order"},
        all(not v.allowed for acc, v in wrong[:3]) and wrong[3][1].allowed)

    cheap = {**fx.ctx(config).quotes, "XLE": fx.quote(0.5)}
    ineligible = {
        "hk_ticker": one(config, fx.buy("HK.00700")).rule,
        "option": one(config, fx.buy("AAPL261218C00200000")).rule,
        "under_1_usd": one(config, fx.buy("XLE", limit=0.5, stop=0.4), quotes=cheap).rule,
        "under_2000_usd": one(config, fx.buy("XLE", shares=10)).rule,
    }
    add(14, "an ineligible instrument: an HK ticker, an option, a stock under US$1, an order under US$2,000",
        "rejected: " + ", ".join(sorted(set(ineligible.values()))),
        {"per_case": ineligible, "code": "risk_guard.evaluate"},
        ineligible["hk_ticker"] == "competition_rules.instruments"
        and ineligible["option"] == "competition_rules.instruments"
        and ineligible["under_1_usd"] == "competition_rules.instruments"
        and ineligible["under_2000_usd"] == "limits.min_order_notional_usd")

    v = one(config, fx.buy("XLE"), orders_today=config.risk["limits"]["max_orders_per_day"])
    add(15, "a 31st order in one day", v.decision,
        {"rule": v.rule, "code": "risk_guard.evaluate"},
        (v.decision, v.rule) == ("REJECT", "limits.max_orders_per_day"))
    return rows


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    rows = row(load_config())
    failed = [r["case"] for r in rows if not r["pass"]]
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        return 1 if failed else 0
    for r in rows:
        print(f"{'PASS' if r['pass'] else 'FAIL'} {r['case']:>2}. {r['trigger']}")
        print(f"        -> {r['outcome']}")
    print(f"\n{len(rows) - len(failed)}/{len(rows)} handled by code"
          + (f"; FAILED: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
