"""Coach gate: a parameter change may be proposed only if it passes out-of-sample and a plateau test.

robustness.py writes the evidence JSON; post_mortem.py reads it and refuses any change whose
gate did not pass. Every verdict, pass or fail, is appended to memory/CHANGELOG.md.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from desk_common import ROOT, read_json, read_text, write_json, write_text

GATE_PATH = ROOT / "logs" / "robustness" / "gate.json"
CHANGELOG_PATH = ROOT / "memory" / "CHANGELOG.md"

PLATEAU_MIN_RATIO = 0.5
PLATEAU_TOLERANCE = 1e-9


def evaluate(entry: dict) -> dict:
    """Gate one proposal from one evidence entry.

    entry: {"key", "to", "oos_avg_r", "oos_pnl", "max_dd_pct", "plateau_ratio"} plus baseline_*.
    Passes only when the new value is not worse out-of-sample on average R and total P&L,
    does not add max drawdown, and the value sits on a plateau (each adjacent tested value
    keeps at least PLATEAU_MIN_RATIO of its out-of-sample average R).
    """
    worse_r = entry["oos_avg_r"] < entry["baseline_oos_avg_r"] - PLATEAU_TOLERANCE
    worse_pnl = entry["oos_pnl"] < entry["baseline_oos_pnl"] - PLATEAU_TOLERANCE
    worse_dd = ("max_dd_pct" in entry and "baseline_max_dd_pct" in entry
                and entry["max_dd_pct"] > entry["baseline_max_dd_pct"] + PLATEAU_TOLERANCE)
    on_plateau = entry["plateau_ratio"] >= PLATEAU_MIN_RATIO - PLATEAU_TOLERANCE
    passed = not (worse_r or worse_pnl or worse_dd) and on_plateau
    reasons = []
    if worse_r:
        reasons.append(f"out-of-sample average R falls to {entry['oos_avg_r']:.4f} "
                       f"from {entry['baseline_oos_avg_r']:.4f}")
    if worse_pnl:
        reasons.append(f"out-of-sample P&L falls to {entry['oos_pnl']:.2f} USD "
                       f"from {entry['baseline_oos_pnl']:.2f} USD")
    if worse_dd:
        reasons.append(f"max drawdown rises to {entry['max_dd_pct']:.2f}% "
                       f"from {entry['baseline_max_dd_pct']:.2f}%")
    if not on_plateau:
        reasons.append(f"narrow spike: adjacent ratio {entry['plateau_ratio']:.3f} "
                       f"< {PLATEAU_MIN_RATIO}")
    return {"passed": passed, "reasons": reasons}


def lookup(proposal: dict, gate: dict | None) -> tuple[dict | None, str]:
    """Find the evidence entry for exactly this key/value. Missing evidence fails closed."""
    if gate is None:
        return None, "no gate evidence file found"
    if proposal.get("key") not in gate.get("editable", {}):
        return None, f"gate evidence has no sweep for {proposal.get('key')}"
    for entry in gate["editable"][proposal["key"]]:
        if entry["value"] == proposal.get("to"):
            return entry, ""
    return None, f"gate evidence has no run for {proposal['key']} = {proposal.get('to')}"


def render_entry(entry: dict, verdict: dict) -> str:
    status = "PASS" if verdict["passed"] else "FAIL"
    text = (f"- gate {status}: `{entry['key']}: {entry['from']} -> {entry['to']}` | "
            f"OOS avg R {entry['oos_avg_r']:.4f} vs base {entry['baseline_oos_avg_r']:.4f} | "
            f"OOS P&L {entry['oos_pnl']:.2f} vs base {entry['baseline_oos_pnl']:.2f} | "
            f"max DD {entry.get('max_dd_pct', float('nan')):.2f} vs base "
            f"{entry.get('baseline_max_dd_pct', float('nan')):.2f} | "
            f"plateau ratio {entry['plateau_ratio']:.3f}")
    if verdict["reasons"]:
        text += " | " + "; ".join(verdict["reasons"])
    return text


def record(proposal: dict, gate: dict | None, changelog: Path = CHANGELOG_PATH,
           day: str | None = None) -> dict:
    """Write the verdict to the changelog and return it. A missing gate fails closed."""
    entry, why = lookup(proposal, gate)
    if entry is None:
        verdict = {"passed": False, "reasons": [why], "entry": None}
        line = (f"- gate FAIL: `{proposal.get('key')}: {proposal.get('from')} -> {proposal.get('to')}` | {why}")
    else:
        merged = {**entry, **{k: proposal[k] for k in ("key", "from", "to") if k in proposal}}
        outcome = evaluate(merged)
        verdict = {"passed": outcome["passed"], "reasons": outcome["reasons"], "entry": merged}
        line = render_entry(merged, verdict)
    stamp = day or date.today().isoformat()
    path = Path(changelog)
    path.parent.mkdir(parents=True, exist_ok=True)
    prior = read_text(path) if path.exists() else "# CHANGELOG\n"
    write_text(path, prior.rstrip("\n") + f"\n\n{stamp} post-mortem\n{line}\n")
    return verdict


def write_gate(gate: dict, path: Path = GATE_PATH) -> None:
    doc = {"generated": date.today().isoformat(), **gate}
    write_json(Path(path), doc)


def load_gate(path: Path = GATE_PATH) -> dict | None:
    path = Path(path)
    if not path.exists():
        return None
    try:
        return read_json(path)
    except json.JSONDecodeError:
        return None
