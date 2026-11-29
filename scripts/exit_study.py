"""Exit study: one-factor exit variants on a committed capture, reporting only.

Reads config/strategy.yaml and config/risk.yaml and works on in-memory copies. The tested grid is
fixed by the study request; current values are read from config, never assumed. Arithmetic and the
walk-forward/plateau calculations reuse robustness.py. No config file is written.

Usage:
    .venv/Scripts/python.exe scripts/exit_study.py [--capture DIR] [--json-out FILE] [--md-out FILE]
"""

from __future__ import annotations

import argparse
import copy
import itertools
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import coach_gate
import replay as rp
import robustness as rb
from desk_common import LOGS_DIR, ROOT, write_json, write_text
from load_config import STRATEGY_PATH, RISK_PATH, Config, load_config

DEFAULT_CAPTURE = ROOT / "data" / "market_data" / "2026-11-17-robustness"
TOLERANCE = 1e-9

# Study grid from the request. Keys are paths under strategy.exit.
FACTORS: dict[str, dict] = {
    "time_stop.sessions": {"path": ("time_stop", "sessions"), "values": [4, 6, 8, 10]},
    "time_stop.min_r": {"path": ("time_stop", "min_r"), "values": [0.5, 0.25, 0.0]},
    "partial.at_r": {"path": ("partial", "at_r"), "values": [2.0, 1.5, 1.0]},
    "breakeven_at_r": {"path": ("breakeven_at_r",), "values": [1.0, 0.75]},
}


def current_value(config: Config, key: str):
    node = config.strategy["exit"]
    for part in FACTORS[key]["path"]:
        node = node[part]
    return node


def with_exits(config: Config, changes: dict[str, object]) -> Config:
    strategy = copy.deepcopy(config.strategy)
    for key, value in changes.items():
        node = strategy["exit"]
        path = FACTORS[key]["path"]
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = value
    return Config(strategy=strategy, risk=copy.deepcopy(config.risk), account_id=config.account_id,
                  warnings=config.warnings)


def config_before_part1(config: Config) -> Config:
    """The pre-change ladder, in memory only, for the Monte Carlo before/after."""
    risk = copy.deepcopy(config.risk)
    risk["drawdown_ladder"].insert(1, {"trigger": "dd >= 2%", "action": "risk_multiplier x 0.5"})
    return Config(strategy=copy.deepcopy(config.strategy), risk=risk, account_id=config.account_id,
                  warnings=config.warnings)


def config_before_part_a(config: Config) -> Config:
    """The 4% rung as it was before the cooldown/recovery keys were added."""
    risk = copy.deepcopy(config.risk)
    rung = risk["drawdown_ladder"][1]
    for key in ("cooldown_sessions", "recover_dd_pct", "recover_multiplier"):
        rung.pop(key, None)
    rung["action"] = "no_new_entries and stops tightened to 1 ATR"
    return Config(strategy=copy.deepcopy(config.strategy), risk=risk, account_id=config.account_id,
                  warnings=config.warnings)


def row_from_rep(rep: dict, dates: list[str], start: float) -> dict:
    wf = rb.walk_forward(rep["trades"], dates, start)
    dd = rep["max_dd_pct"]
    return {
        "trades": len(rep["trades"]),
        "win_rate_pct": rep["overall"]["win_rate_pct"],
        "avg_r": rep["overall"]["avg_r"],
        "return_pct": rep["total_return_pct"],
        "max_dd_pct": dd,
        "return_dd": rep["total_return_pct"] / dd if dd > 0 else None,
        "fees": rep["fees_paid"],
        "oos_avg_r": wf["oos"]["avg_r"],
        "oos_pnl": wf["oos"]["pnl"],
        "oos_trades": wf["oos"]["trades"],
        "windows_with_sign": wf["windows_with_sign"],
        "windows_with_both": wf["windows_with_both"],
        "dd4_sessions": sum(1 for r in rep["rows"]
                            if any(x.startswith("drawdown_ladder[1]") for x in r["rules_fired"])),
        "last_entry": max((r["date"] for r in rep["rows"] if r["entries"]), default=None),
        "oos": {"avg_r": wf["oos"]["avg_r"], "trades": wf["oos"]["trades"]},
    }


def _num(value) -> float | None:
    return value if isinstance(value, (int, float)) else None


def display_capture(capture: Path) -> str:
    try:
        return str(Path(capture).resolve().relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        return str(capture).replace("\\", "/")


def no_worse(row: dict, base: dict) -> dict[str, bool]:
    """Coach-gate criteria: OOS average R and P&L not lower, max drawdown not higher."""
    return {
        "avg_r": _num(row["oos_avg_r"]) is not None
                 and _num(base["oos_avg_r"]) is not None
                 and row["oos_avg_r"] >= base["oos_avg_r"] - TOLERANCE,
        "pnl": _num(row["oos_pnl"]) is not None
               and _num(base["oos_pnl"]) is not None
               and row["oos_pnl"] >= base["oos_pnl"] - TOLERANCE,
        "dd": row["max_dd_pct"] <= base["max_dd_pct"] + TOLERANCE,
    }


def near_miss(row: dict, base: dict) -> bool:
    """Fails only the drawdown test but improves both OOS average R and return/drawdown."""
    checks = no_worse(row, base)
    return (checks["avg_r"] and checks["pnl"] and not checks["dd"]
            and _num(row["oos_avg_r"]) is not None and row["oos_avg_r"] > base["oos_avg_r"] + TOLERANCE
            and _num(row["return_dd"]) is not None and _num(base["return_dd"]) is not None
            and row["return_dd"] > base["return_dd"] + TOLERANCE)


def best_row(series: list[dict]) -> dict:
    """Highest pooled OOS average R; P&L, then lower drawdown break ties."""
    return max(series, key=lambda r: (_num(r["oos_avg_r"]) if _num(r["oos_avg_r"]) is not None else -1e9,
                                      _num(r["oos_pnl"]) if _num(r["oos_pnl"]) is not None else -1e9,
                                      -r["max_dd_pct"]))


def passing_values(series: dict[str, list[dict]], currents: dict, base: dict) -> dict[str, list[dict]]:
    """Single-factor variants that pass the same no-worse and plateau tests."""
    out: dict[str, list[dict]] = {}
    for key, rows in series.items():
        passed = [row for row in rows
                  if row["value"] != currents[key]
                  and all(no_worse(row, base).values())
                  and row["plateau_ratio"] >= coach_gate.PLATEAU_MIN_RATIO]
        if passed:
            out[key] = passed
    return out


def factor_combinations(passing: dict[str, list[dict]]) -> list[dict]:
    """Every multi-factor combination of passing values, at most one value per factor."""
    keys = sorted(passing)
    out: list[dict] = []
    for size in range(2, len(keys) + 1):
        for subset in itertools.combinations(keys, size):
            for chosen in itertools.product(*(passing[key] for key in subset)):
                out.append({
                    "value": {row["label"]: row["value"] for row in chosen},
                    "factor_plateaus": {row["label"]: row["plateau_ratio"] for row in chosen},
                })
    return out


def row_qualifies(row: dict, base: dict) -> bool:
    checks = no_worse(row, base)
    plateaus = row.get("factor_plateaus") or {}
    return all(checks.values()) and all(r >= coach_gate.PLATEAU_MIN_RATIO
                                        for r in plateaus.values())


def mc_summary(rep: dict, mc: dict) -> dict:
    return {"trades": len(rep["trades"]), "return_pct": rep["total_return_pct"],
            "max_dd_pct": rep["max_dd_pct"], **mc["dd_pct"],
            "hit_4pct": mc["ladder_hit_pct"].get("4%"),
            "hit_6pct": mc["ladder_hit_pct"].get("6%")}


def study(config: Config, capture: Path) -> dict:
    loaded = rp.load_committed(Path(capture), config)
    base_rep = rp.run_replay(config, capture, sessions=0, loaded=loaded)
    dates = [r["date"] for r in base_rep["rows"]]
    start = float(config.strategy["accounts"]["starting_equity_usd"])
    base = {"label": "current exits", "value": "current", **row_from_rep(base_rep, dates, start)}
    currents = {key: current_value(config, key) for key in FACTORS}
    for key, value in currents.items():
        if value not in FACTORS[key]["values"]:
            raise ValueError(f"{key}: config value {value} is outside the study grid "
                             f"{FACTORS[key]['values']}")

    series: dict[str, list[dict]] = {}
    for key, spec in FACTORS.items():
        rows = []
        for value in spec["values"]:
            if value == currents[key]:
                row = {"label": key, "value": value, **{k: base[k] for k in base if k not in ("label", "value")}}
            else:
                rep = rp.run_replay(with_exits(config, {key: value}), capture, sessions=0, loaded=loaded)
                row = {"label": key, "value": value, **row_from_rep(rep, dates, start)}
            rows.append(row)
        for row in rows:
            row["plateau_ratio"] = round(rb.plateau_ratio(rows, row["value"]), 4)
        series[key] = rows

    single_rows = [row for rows in series.values() for row in rows
                   if row["value"] != currents[row["label"]]]
    passing = passing_values(series, currents, base)

    candidates: list[dict] = []
    for key, rows in passing.items():
        for row in rows:
            candidates.append({
                "label": "combination", "value": {key: row["value"]},
                **{k: v for k, v in row.items()
                   if k not in ("label", "value", "plateau_ratio", "factor_plateaus")},
                "plateau_ratio": row["plateau_ratio"],
                "factor_plateaus": {key: row["plateau_ratio"]},
            })

    multi: list[dict] = []
    for spec in factor_combinations(passing):
        rep = rp.run_replay(with_exits(config, spec["value"]), capture, sessions=0, loaded=loaded)
        multi.append({"label": "multi-factor combination", "value": spec["value"],
                      **row_from_rep(rep, dates, start),
                      "factor_plateaus": spec["factor_plateaus"]})
    candidates.extend(multi)

    qualifying = [row for row in candidates if row_qualifies(row, base)]
    if qualifying:
        combo = best_row(qualifying)
    elif candidates:
        combo = best_row(candidates)
    else:
        combo = {"label": "best combination (no passing variant)", "value": {},
                 **{k: base[k] for k in base if k not in ("label", "value")},
                 "factor_plateaus": {}}

    checks = no_worse(combo, base)
    spikes = [key for key, ratio in combo["factor_plateaus"].items()
              if ratio < coach_gate.PLATEAU_MIN_RATIO]
    qualifies = bool(qualifying)

    variants = single_rows + multi
    misses = [{"label": row["label"], "value": row["value"], "oos_avg_r": row["oos_avg_r"],
               "oos_pnl": row["oos_pnl"], "return_pct": row["return_pct"],
               "max_dd_pct": row["max_dd_pct"], "return_dd": row["return_dd"],
               "plateau_ratio": row.get("plateau_ratio"),
               "factor_plateaus": row.get("factor_plateaus")}
              for row in variants if near_miss(row, base)]
    single_passes = [{"label": row["label"], "value": row["value"],
                      "oos_avg_r": row["oos_avg_r"], "oos_pnl": row["oos_pnl"],
                      "max_dd_pct": row["max_dd_pct"], "plateau_ratio": row["plateau_ratio"]}
                     for rows in passing.values() for row in rows]

    old_rep = rp.run_replay(config_before_part1(config), capture, sessions=0, loaded=loaded)
    old_mc = rb.monte_carlo([t["pnl_net"] for t in old_rep["trades"]], start)
    new_mc = rb.monte_carlo([t["pnl_net"] for t in base_rep["trades"]], start)
    before_a_rep = rp.run_replay(config_before_part_a(config), capture, sessions=0, loaded=loaded)
    before_a_mc = rb.monte_carlo([t["pnl_net"] for t in before_a_rep["trades"]], start)

    return {
        "capture": display_capture(capture), "last_closed": base_rep["last_closed"], "sessions": len(dates),
        "current": currents, "baseline": base, "series": series, "combination": combo,
        "combo_checks": checks, "combo_spikes": spikes, "qualifies": qualifies,
        "near_misses": misses, "single_passes": single_passes,
        "multi_factor_combinations": multi,
        "monte_carlo": {
            "seed": rb.SEED,
            "before": mc_summary(old_rep, old_mc),
            "after": mc_summary(base_rep, new_mc),
            "part_a": {"before": mc_summary(before_a_rep, before_a_mc),
                       "after": mc_summary(base_rep, new_mc)},
        },
    }


# --- markdown -------------------------------------------------------------------------------

def num(x, places: int = 2) -> str:
    return "missing" if not isinstance(x, (int, float)) else f"{x:.{places}f}"


def money(x) -> str:
    return "missing" if not isinstance(x, (int, float)) else f"{x:,.2f}"


def fmt_value(value):
    return json.dumps(value, sort_keys=True) if isinstance(value, dict) else str(value)


def plateau_cell(row: dict) -> str:
    if row.get("plateau_ratio") is not None:
        return num(row["plateau_ratio"], 3)
    factors = row.get("factor_plateaus") or {}
    if factors:
        return ", ".join(f"{k}={num(v, 3)}" for k, v in factors.items())
    return "n/a"


def row_cells(row: dict) -> str:
    return (f"| {fmt_value(row['value'])} | {row['trades']} | {num(row['win_rate_pct'])} "
            f"| {num(row['avg_r'], 4)} | {num(row['return_pct'])} | {num(row['max_dd_pct'])} "
            f"| {num(row['return_dd'], 2)} | {money(row['fees'])} | {num(row['oos_avg_r'], 4)} "
            f"| {row['windows_with_sign']}/{row['windows_with_both']} "
            f"| {plateau_cell(row)} |")


def render(res: dict) -> str:
    b = res["baseline"]
    L = ["## Exit study", "",
         "This section supersedes the ladder alternatives in §5 and the headline baseline numbers "
         "above: the 2% drawdown rung was removed on 2026-11-17 with the explicit approval phrase, "
         "so the baseline here is the post-change config. Reporting only; this study changed no "
         f"config. Capture `{res['capture']}` ({res['sessions']} closed sessions, last closed "
         f"{res['last_closed']}). Current exits:", "",
         "| Setting | Value |", "|---|---|"]
    for key in FACTORS:
        L.append(f"| `{key}` | {res['current'][key]} |")
    L += ["", f"Current exits: {b['trades']} trades, win rate {num(b['win_rate_pct'])}%, "
          f"average {num(b['avg_r'], 4)}R, return {num(b['return_pct'])}%, max drawdown "
          f"{num(b['max_dd_pct'])}%, return/drawdown {num(b['return_dd'], 2)}, fees "
          f"{money(b['fees'])} USD, pooled out-of-sample {num(b['oos_avg_r'], 4)}R over "
          f"{b['oos_trades']} trades, sign held in {b['windows_with_sign']}/{b['windows_with_both']} "
          "windows.", "",
          "Plateau ratio is the existing test on pooled out-of-sample average R: the smallest "
          "adjacent-step similarity. At least 0.5 is a plateau; below 0.5 is a spike.", ""]
    for key, rows in res["series"].items():
        L += [f"### {key}", "",
              "| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD "
              "| OOS avg R | OOS sign windows | Plateau ratio |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
        for row in rows:
            L.append(row_cells(row))
        L.append("")
        dd4 = [row for row in rows if row.get("dd4_sessions", 0) > 0]
        for row in dd4:
            L.append(f"Note: at `{row['value']}`, drawdown reached 4% or more on "
                     f"{row['dd4_sessions']} sessions; the last entry was {row['last_entry']}.")
        if dd4:
            L.append("")
    c = res["combination"]
    multi = res.get("multi_factor_combinations") or []
    L += ["### Multi-factor combinations", ""]
    if multi:
        L += ["Every combination of the single-factor variants that passed both tests, using at "
              "most one value per factor.", "",
              "| Values | Trades | Return % | Max DD % | OOS avg R | OOS P&L USD "
              "| Factor plateaus | No worse |",
              "|---|---|---|---|---|---|---|---|"]
        for row in multi:
            checks = no_worse(row, b)
            plateaus = ", ".join(f"{k}={num(v, 3)}" for k, v in row["factor_plateaus"].items())
            L.append(f"| {fmt_value(row['value'])} | {row['trades']} | {num(row['return_pct'])} "
                     f"| {num(row['max_dd_pct'])} | {num(row['oos_avg_r'], 4)} | {money(row['oos_pnl'])} "
                     f"| {plateaus} | {'yes' if all(checks.values()) else 'no'} |")
    else:
        L.append("No multi-factor combination was tested: no single-factor variant passed both "
                 "the no-worse and plateau tests.")
    L.append("")
    L += ["### Best combination", "",
          f"Values: `{json.dumps(c['value'], sort_keys=True)}`.", "",
          "| Value | Trades | Win rate % | Avg R | Return % | Max DD % | Return/DD | Fees USD "
          "| OOS avg R | OOS sign windows | Plateau ratio |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    L.append(row_cells(c))
    L += ["", "Factor plateaus for the changed factors: "
          + (", ".join(f"`{k}` {num(v, 3)}" for k, v in c["factor_plateaus"].items()) or "none changed")
          + ".", ""]
    mc = res["monte_carlo"]
    L += ["### Part 1 effect on the Monte Carlo", "",
          f"Same seed ({mc['seed']}), 1,000 reshuffles, trade set before and after the ladder change.", "",
          "| Metric | Before (2% rung kept) | After (2% rung removed) |",
          "|---|---|---|",
          f"| Closed trades | {mc['before']['trades']} | {mc['after']['trades']} |",
          f"| Return % | {num(mc['before']['return_pct'])} | {num(mc['after']['return_pct'])} |",
          f"| Original max drawdown % | {num(mc['before']['max_dd_pct'])} | {num(mc['after']['max_dd_pct'])} |",
          f"| Drawdown median % | {num(mc['before']['median'])} | {num(mc['after']['median'])} |",
          f"| Drawdown 5th pct % | {num(mc['before']['p5'])} | {num(mc['after']['p5'])} |",
          f"| Drawdown 95th pct % | {num(mc['before']['p95'])} | {num(mc['after']['p95'])} |",
          f"| Drawdown worst % | {num(mc['before']['worst'])} | {num(mc['after']['worst'])} |",
          f"| 4% reached, share of runs % | {num(mc['before']['hit_4pct'])} | {num(mc['after']['hit_4pct'])} |",
          f"| 6% reached, share of runs % | {num(mc['before']['hit_6pct'])} | {num(mc['after']['hit_6pct'])} |",
          ""]
    pa = mc["part_a"]
    L += ["### Part A effect on the Monte Carlo", "",
          f"Same seed ({mc['seed']}), 1,000 reshuffles, trade set before and after the "
          "cooldown/recovery keys were added to the 4% rung.", "",
          "| Metric | Before (4% rung blocks only) | After (cooldown + recovery) |",
          "|---|---|---|",
          f"| Closed trades | {pa['before']['trades']} | {pa['after']['trades']} |",
          f"| Return % | {num(pa['before']['return_pct'])} | {num(pa['after']['return_pct'])} |",
          f"| Original max drawdown % | {num(pa['before']['max_dd_pct'])} | {num(pa['after']['max_dd_pct'])} |",
          f"| Drawdown median % | {num(pa['before']['median'])} | {num(pa['after']['median'])} |",
          f"| Drawdown 5th pct % | {num(pa['before']['p5'])} | {num(pa['after']['p5'])} |",
          f"| Drawdown 95th pct % | {num(pa['before']['p95'])} | {num(pa['after']['p95'])} |",
          f"| Drawdown worst % | {num(pa['before']['worst'])} | {num(pa['after']['worst'])} |",
          f"| 4% reached, share of runs % | {num(pa['before']['hit_4pct'])} | {num(pa['after']['hit_4pct'])} |",
          f"| 6% reached, share of runs % | {num(pa['before']['hit_6pct'])} | {num(pa['after']['hit_6pct'])} |",
          ""]
    L += ["### Verdict", ""]
    if res["qualifies"]:
        L.append("A supported combination exists: " + ", ".join(
            f"`{k}` = {v}" for k, v in c["value"].items())
            + ". It is no worse out-of-sample on average R, P&L and max drawdown, and every factor "
            "it changes sits on a plateau (ratio at least 0.5).")
    else:
        L.append("**no change supported.**")
        reasons = []
        if not res["combo_checks"]["avg_r"]:
            reasons.append(f"out-of-sample average R {num(c['oos_avg_r'], 4)} vs current "
                           f"{num(b['oos_avg_r'], 4)}")
        if not res["combo_checks"]["pnl"]:
            reasons.append(f"out-of-sample P&L {money(c['oos_pnl'])} vs current {money(b['oos_pnl'])} USD")
        if not res["combo_checks"]["dd"]:
            reasons.append(f"max drawdown {num(c['max_dd_pct'])}% vs current {num(b['max_dd_pct'])}%")
        if res["combo_spikes"]:
            reasons.append("spike on " + ", ".join(
                f"`{k}` (ratio {num(c['factor_plateaus'][k], 3)})" for k in res["combo_spikes"]))
        if reasons:
            L.append("The best combination fails: " + "; ".join(reasons) + ".")
        if not res.get("single_passes"):
            L.append("No single-factor variant passed both tests, so no combination was eligible.")
    L.append("")
    if res.get("single_passes"):
        L += ["Single-factor variants that individually meet the same no-worse and plateau tests "
              "(also the building blocks for the multi-factor combinations; not adopted): "
              + "; ".join(f"`{r['label']}` = {r['value']} (OOS {num(r['oos_avg_r'], 4)}R, max DD "
                          f"{num(r['max_dd_pct'])}%, plateau {num(r['plateau_ratio'], 3)})"
                          for r in res["single_passes"]) + ".", ""]
    if res["near_misses"]:
        L += ["Near miss (fails only the max-drawdown test, but beats the current exits on both "
              "out-of-sample average R and return/max-drawdown; not adopted):", "",
              "| Variant | Value | OOS avg R | Max DD % | Return % | Return/DD | Plateau ratio |",
              "|---|---|---|---|---|---|---|"]
        for row in res["near_misses"]:
            L.append(f"| `{row['label']}` | {fmt_value(row['value'])} | {num(row['oos_avg_r'], 4)} "
                     f"| {num(row['max_dd_pct'])} | {num(row['return_pct'])} "
                     f"| {num(row['return_dd'], 2)} | {plateau_cell(row)} |")
    else:
        L.append("No near miss: no variant fails only the max-drawdown test while beating the "
                 "current exits on both out-of-sample average R and return/max-drawdown.")
    L.append("")
    return "\n".join(L)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--capture", default=str(DEFAULT_CAPTURE))
    p.add_argument("--json-out", default=None)
    p.add_argument("--md-out", default=None)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_config(args.strategy, args.risk)
    res = study(config, Path(args.capture))
    out = Path(args.json_out) if args.json_out else (
        LOGS_DIR / "robustness" / f"exits-{res['last_closed']}.json")
    write_json(out, res)
    if args.md_out:
        Path(args.md_out).parent.mkdir(parents=True, exist_ok=True)
        write_text(Path(args.md_out), render(res))
    print(json.dumps({"baseline": res["baseline"], "combination": res["combination"],
                      "qualifies": res["qualifies"], "near_misses": res["near_misses"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
