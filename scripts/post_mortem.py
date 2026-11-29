"""post-mortem skill: win rate, average R and expectancy by market, score component and exit type.

Drafts lessons and at most one parameter change, restricted to risk.yaml coach_fence.editable
and the schema bounds. The change is gated: it is only drafted when logs/robustness/gate.json
shows the new value is not worse out-of-sample and sits on a plateau (scripts/coach_gate.py).
A refused change is logged to memory/CHANGELOG.md with the reason and is not applied.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from desk_common import LOGS_DIR, STATE_DIR, read_json, write_json, write_text
from load_config import RISK_PATH, STRATEGY_PATH, STRATEGY_SCHEMA, load_config
from signal_engine import COMPONENTS

import coach_gate


def stats(trades: list[dict]) -> dict:
    if not trades:
        return {"trades": 0, "win_rate_pct": "missing", "avg_r": "missing", "expectancy_usd": "missing"}
    wins = [t for t in trades if t["pnl_net"] > 0]
    return {
        "trades": len(trades),
        "win_rate_pct": len(wins) / len(trades) * 100,
        "avg_r": sum(t["r_multiple"] for t in trades) / len(trades),
        "expectancy_usd": sum(t["pnl_net"] for t in trades) / len(trades),
        "trade_ids": [t["trade_id"] for t in trades],
    }


def breakdown(trades: list[dict]) -> dict:
    by_market: dict[str, list] = {}
    by_exit: dict[str, list] = {}
    by_score: dict[str, list] = {}
    for t in trades:
        by_market.setdefault(t.get("market") or "missing", []).append(t)
        by_exit.setdefault(t.get("exit_type") or "missing", []).append(t)
        by_score.setdefault(str(t.get("technical_score")), []).append(t)
    by_component = {}
    for c in COMPONENTS:
        on = [t for t in trades if (t.get("components") or {}).get(c) == 1]
        off = [t for t in trades if (t.get("components") or {}).get(c) == 0]
        by_component[c] = {"on": stats(on), "off": stats(off)}
    return {
        "overall": stats(trades),
        "by_market": {k: stats(v) for k, v in by_market.items()},
        "by_component": by_component,
        "by_exit_type": {k: stats(v) for k, v in by_exit.items()},
        "by_technical_score": {k: stats(v) for k, v in by_score.items()},
    }


def min_sample(risk: dict) -> int:
    for rule in risk["invalidation"]:
        if m := re.match(r"closed_trades >= (\d+)", rule["if"]):
            return int(m.group(1))
    raise ValueError("risk.yaml invalidation has no closed_trades sample size")


def candidate_change(report: dict, config) -> dict | None:
    """At most one fenced change. Only fires on a sample of at least the invalidation size."""
    strategy, risk = config.strategy, config.risk
    if "entry.min_technical_score" not in risk["coach_fence"]["editable"]:
        return None
    if report["overall"]["trades"] < min_sample(risk):
        return None
    current = strategy["entry"]["min_technical_score"]
    upper = STRATEGY_SCHEMA["required"]["entry"]["required"]["min_technical_score"]["max"]
    at_floor = report["by_technical_score"].get(str(current))
    above = [s for k, s in report["by_technical_score"].items() if k.isdigit() and int(k) > current]
    above_trades = [tid for s in above for tid in s.get("trade_ids", [])]
    if not at_floor or not above_trades or current >= upper:
        return None
    above_r = sum(s["avg_r"] * s["trades"] for s in above) / sum(s["trades"] for s in above)
    if at_floor["avg_r"] < 0 < above_r:
        return {"key": "entry.min_technical_score", "from": current, "to": current + 1,
                "why": f"score-{current} entries average negative R; higher scores average positive R",
                "evidence": at_floor["trade_ids"] + above_trades}
    return None


def gate_check(prop: dict, gate: dict | None, changelog: Path | None, day: str | None) -> dict:
    """The gate is mandatory: no evidence, no change. Every verdict is written to the changelog."""
    return coach_gate.record(prop, gate if gate is not None else coach_gate.load_gate(),
                             changelog=changelog or coach_gate.CHANGELOG_PATH, day=day)


def propose_change(report: dict, config, gate: dict | None = None,
                   changelog: Path | None = None, day: str | None = None) -> dict | None:
    """A change is returned only when the coach gate passes; a refusal is logged instead."""
    prop = candidate_change(report, config)
    if prop is None:
        return None
    verdict = gate_check(prop, gate, changelog, day)
    return {**prop, "gate": verdict} if verdict["passed"] else None


def lessons(report: dict) -> list[str]:
    out = []
    o = report["overall"]
    if o["trades"] == 0:
        return ["No closed trades yet: nothing to learn from, no change proposed."]
    out.append(f"{o['trades']} closed trades, win rate {o['win_rate_pct']:.1f}%, average {o['avg_r']:.2f}R, "
               f"expectancy {o['expectancy_usd']:.2f} USD per trade.")
    for exit_type, s in sorted(report["by_exit_type"].items()):
        out.append(f"Exit {exit_type}: {s['trades']} trades, average {s['avg_r']:.2f}R.")
    for c, s in report["by_component"].items():
        if s["on"]["trades"] and s["off"]["trades"]:
            out.append(f"{c}: {s['on']['avg_r']:.2f}R when on vs {s['off']['avg_r']:.2f}R when off.")
    return out


def gate_line(verdict: dict) -> str:
    entry = verdict.get("entry") or {}
    if not entry:
        return "gate: fail | " + "; ".join(verdict["reasons"])
    status = "pass" if verdict["passed"] else "fail"
    text = (f"gate: {status} | OOS avg R {entry['oos_avg_r']:.4f} vs base {entry['baseline_oos_avg_r']:.4f}"
            f" | OOS P&L {entry['oos_pnl']:.2f} vs base {entry['baseline_oos_pnl']:.2f}"
            f" | plateau ratio {entry['plateau_ratio']:.3f}")
    return text + (" | " + "; ".join(verdict["reasons"]) if verdict["reasons"] else "")


def render(day: str, report: dict, change: dict | None, refusal: dict | None = None) -> str:
    lines = [f"# Post-mortem {day}", "", "## Lessons (draft)", ""]
    lines += [f"- {x}" for x in lessons(report)]
    lines += ["", "## Proposed parameter change (at most one, coach_fence only, gate mandatory)", ""]
    if change:
        lines += ["```yaml coach_fence", f"{change['key']}: {change['from']} -> {change['to']}",
                  f"why: {change['why']}", f"evidence: {change['evidence']}",
                  gate_line(change["gate"]), "```"]
    elif refusal:
        prop, verdict = refusal["proposal"], refusal["verdict"]
        lines += ["```yaml coach_refused", f"{prop['key']}: {prop['from']} -> {prop['to']} (not applied)",
                  f"why: {prop['why']}", gate_line(verdict), "```",
                  "", "The coach gate did not pass, so no change may be applied and none was drafted."]
    else:
        lines.append("none")
    lines += ["", "## Numbers", "", "```json", json.dumps(report, indent=2, default=str), "```", ""]
    return "\n".join(lines)


def run(config, ledger: dict, day: str, out_dir: Path | None, gate: dict | None = None,
        changelog: Path | None = None) -> dict:
    report = breakdown(ledger.get("closed_trades", []))
    prop = candidate_change(report, config)
    change, refusal = None, None
    if prop is not None:
        verdict = gate_check(prop, gate, changelog, day)
        if verdict["passed"]:
            change = {**prop, "gate": verdict}
        else:
            refusal = {"proposal": prop, "verdict": verdict}
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        write_text(out_dir / f"{day}.md", render(day, report, change, refusal))
        write_json(out_dir / f"{day}.json", {"report": report, "change": change, "refusal": refusal})
    return {"report": report, "change": change, "refusal": refusal}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--tickers", default=None, help="restrict to these tickers (comma list)")
    p.add_argument("--state-dir", default=str(STATE_DIR))
    p.add_argument("--out-dir", default=str(LOGS_DIR / "post_mortem"))
    p.add_argument("--gate", default=None, help="gate evidence JSON; default logs/robustness/gate.json")
    p.add_argument("--changelog", default=None, help="where gate verdicts are recorded")
    p.add_argument("--date", required=True)
    args = p.parse_args(argv)
    config = load_config(args.strategy, args.risk)
    ledger = read_json(Path(args.state_dir) / "ledger.json", default={"closed_trades": []})
    if args.tickers:
        keep = {t.strip().upper() for t in args.tickers.split(",")}
        ledger = {**ledger, "closed_trades": [t for t in ledger.get("closed_trades", []) if t["ticker"] in keep]}
    gate = coach_gate.load_gate(Path(args.gate)) if args.gate else None
    out = run(config, ledger, args.date, Path(args.out_dir), gate=gate,
              changelog=Path(args.changelog) if args.changelog else None)
    print(json.dumps({"overall": out["report"]["overall"], "change": out["change"],
                      "refusal": out["refusal"]}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
