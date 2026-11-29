"""robustness-lab skill: resampling, walk-forward, one-at-a-time sensitivity, odds, coach gate.

Reporting only: no config file is written and no parameter is changed. Every run reads
config/strategy.yaml and config/risk.yaml and works on in-memory copies. Arithmetic is done
here, with tests in tests/test_robustness.py.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

import coach_gate
import replay as rp
from desk_common import LOGS_DIR, ROOT, ticker_group, write_json, write_text
from load_config import RISK_SCHEMA, RISK_PATH, STRATEGY_PATH, STRATEGY_SCHEMA, Config, load_config
from post_mortem import stats as trade_stats
from risk_guard import sizing_atr_len
from signal_engine import atr

DEFAULT_CAPTURE = ROOT / "data" / "market_data" / "2026-11-17-robustness"
SEED = 20261117
TRAIN, TEST = 120, 40
LADDER_THRESHOLDS = (4.0, 6.0)
GATE_PATH = ROOT / "logs" / "robustness" / "gate.json"


# --- Monte Carlo ----------------------------------------------------------------------------

def monte_carlo(pnls: list[float], equity0: float, runs: int = 1000, seed: int = SEED) -> dict:
    """Reshuffle the closed trades' P&L order; each order replays onto the same starting equity."""
    seq_in = np.asarray(pnls, dtype=float)
    rng = np.random.default_rng(seed)
    dd = np.empty(runs)
    ret = np.empty(runs)
    for i in range(runs):
        eq = equity0 + np.concatenate(([0.0], np.cumsum(seq_in[rng.permutation(len(seq_in))])))
        peak = np.maximum.accumulate(eq)
        dd[i] = ((peak - eq) / peak).max() * 100
        ret[i] = (eq[-1] / equity0 - 1) * 100
    return {
        "runs": runs,
        "seed": seed,
        "trades": int(len(seq_in)),
        "dd_pct": {"median": float(np.median(dd)), "p5": float(np.percentile(dd, 5)),
                   "p95": float(np.percentile(dd, 95)), "worst": float(dd.max())},
        "return_pct": {"median": float(np.median(ret)), "p5": float(np.percentile(ret, 5)),
                       "p95": float(np.percentile(ret, 95)), "worst": float(ret.min())},
        "ladder_hit_pct": {f"{t:g}%": float((dd >= t).mean() * 100) for t in LADDER_THRESHOLDS},
    }


# --- walk-forward ---------------------------------------------------------------------------

def windows(dates: list[str], train: int = TRAIN, test: int = TEST) -> list[dict]:
    out, start = [], 0
    while start + train + test <= len(dates):
        out.append({"train": dates[start:start + train],
                    "test": dates[start + train:start + train + test]})
        start += test
    return out


def segment(trades: list[dict], days: set[str]) -> dict:
    picked = [t for t in trades if t.get("entry_date") in days]
    s = trade_stats(picked)
    return {"trades": s["trades"], "win_rate_pct": s["win_rate_pct"],
            "avg_r": s["avg_r"], "pnl": sum(t["pnl_net"] for t in picked)}


def walk_forward(trades: list[dict], dates: list[str], equity0: float,
                 train: int = TRAIN, test: int = TEST) -> dict:
    rows = []
    for w in windows(dates, train, test):
        tr, te = segment(trades, set(w["train"])), segment(trades, set(w["test"]))
        for s in (tr, te):
            s["return_pct"] = s["pnl"] / equity0 * 100
        sign = None
        if tr["trades"] and te["trades"] and tr["avg_r"] != "missing":
            sign = (tr["avg_r"] > 0) == (te["avg_r"] > 0)
        rows.append({"train_start": w["train"][0], "train_end": w["train"][-1],
                     "test_start": w["test"][0], "test_end": w["test"][-1],
                     "in_sample": tr, "out_of_sample": te, "sign_holds": sign})
    test_days = {d for w in windows(dates, train, test) for d in w["test"]}
    return {"train": train, "test": test, "windows": rows,
            "oos": segment(trades, test_days),
            "windows_with_sign": sum(1 for r in rows if r["sign_holds"]),
            "windows_with_both": sum(1 for r in rows if r["sign_holds"] is not None)}


# --- one-at-a-time sensitivity --------------------------------------------------------------

def sweep_values(config: Config) -> dict[str, list]:
    """Grid per editable key, built from the schema bounds; the step is the analysis grid."""
    fence = config.risk["coach_fence"]["editable"]
    bounds = {
        "entry.min_technical_score":
            (STRATEGY_SCHEMA["required"]["entry"]["required"]["min_technical_score"], 1),
        "exit.stop_atr_multiple":
            (STRATEGY_SCHEMA["required"]["exit"]["required"]["stop_atr_multiple"], 0.25),
        "per_trade.risk_pct": (RISK_SCHEMA["required"]["per_trade"]["required"]["risk_pct"], 0.05),
    }
    out: dict[str, list] = {}
    for key, (schema, step) in bounds.items():
        if key not in fence:
            continue
        n = int(round((schema["max"] - schema["min"]) / step))
        out[key] = [round(schema["min"] + i * step, 4) for i in range(n + 1)]
        if schema["type"] == "int":
            out[key] = [int(v) for v in out[key]]
    return out


def current_value(config: Config, key: str):
    group, name = key.split(".")
    source = config.risk if group == "per_trade" else config.strategy
    return source[group][name]


def with_param(config: Config, key: str, value) -> Config:
    strategy, risk = copy.deepcopy(config.strategy), copy.deepcopy(config.risk)
    group, name = key.split(".")
    if key in ("entry.min_technical_score", "exit.stop_atr_multiple"):
        strategy[group][name] = value
    else:
        risk[group][name] = value
    return Config(strategy=strategy, risk=risk, account_id=config.account_id, warnings=config.warnings)


def plateau_ratio(series: list[dict], value) -> float:
    """Smallest adjacent-step similarity of OOS average R, 0..1.

    ratio = min over the nearest tested values of min(a, b) / max(a, b). A flat plateau is
    near 1; a value far better OR far worse than an adjacent value is a narrow spike. A sign
    change with an adjacent value scores 0.
    """
    ordered = sorted(series, key=lambda s: s["value"])
    idx = next((i for i, s in enumerate(ordered) if s["value"] == value), None)
    if idx is None:
        return 0.0
    here = ordered[idx]["oos"]
    if not here["trades"] or here["avg_r"] == "missing" or here["avg_r"] == 0:
        return 0.0
    ratios = []
    for j in (idx - 1, idx + 1):
        if not (0 <= j < len(ordered)):
            continue
        nb = ordered[j]["oos"]
        if not nb["trades"] or nb["avg_r"] == "missing" or nb["avg_r"] == 0:
            return 0.0
        if (nb["avg_r"] > 0) != (here["avg_r"] > 0):
            return 0.0
        ratios.append(min(here["avg_r"], nb["avg_r"]) / max(here["avg_r"], nb["avg_r"]))
    return min(ratios) if ratios else 0.0


def sensitivity(config: Config, loaded, dates: list[str], sessions: int, base: dict) -> dict:
    out = {}
    for key, values in sweep_values(config).items():
        series = []
        for value in values:
            if value == current_value(config, key):
                series.append({"value": value, "return_pct": base["total_return_pct"],
                               "max_dd_pct": base["max_dd_pct"], "trades": len(base["trades"]),
                               "oos": base["walk_forward"]["oos"]})
                continue
            rep = rp.run_replay(with_param(config, key, value), sessions=sessions, loaded=loaded)
            series.append({"value": value, "return_pct": rep["total_return_pct"],
                           "max_dd_pct": rep["max_dd_pct"], "trades": len(rep["trades"]),
                           "oos": walk_forward(rep["trades"], dates, config.strategy["accounts"]["starting_equity_usd"])["oos"]})
        for s in series:
            s["plateau_ratio"] = round(plateau_ratio(series, s["value"]), 4)
        out[key] = series
    return out


def gate_evidence(config: Config, sens: dict, base_oos: dict, base_dd: float) -> dict:
    evidence = {}
    for key, series in sens.items():
        entries = []
        for s in series:
            entries.append({
                "key": key, "from": current_value(config, key), "value": s["value"], "to": s["value"],
                "return_pct": s["return_pct"], "max_dd_pct": s["max_dd_pct"], "trades": s["trades"],
                "oos_avg_r": s["oos"]["avg_r"], "oos_pnl": s["oos"]["pnl"],
                "baseline_oos_avg_r": base_oos["avg_r"], "baseline_oos_pnl": base_oos["pnl"],
                "baseline_max_dd_pct": base_dd, "plateau_ratio": s["plateau_ratio"],
            })
        evidence[key] = entries
    return {"capture": str(DEFAULT_CAPTURE.relative_to(ROOT)), "editable": evidence}


# --- drawdown ladder ------------------------------------------------------------------------

def ladder_report(base: dict, config: Config) -> dict:
    """Sessions on which each configured rung fired; no rung is simulated in or out."""
    fired = Counter(base["risk_fired"])
    rungs = []
    for i, rung in enumerate(config.risk["drawdown_ladder"]):
        rungs.append({"index": i, "trigger": rung["trigger"], "action": rung["action"],
                      "sessions": fired.get(f"drawdown_ladder[{i}]:{rung['trigger']}", 0)})
    return {"rungs": rungs}


# --- breakdowns -----------------------------------------------------------------------------

def by_group(rep: dict, config: Config) -> dict:
    by_regime = {r["date"]: r["regime"] for r in rep["rows"]}
    groups: dict[str, dict[str, list]] = {"regime_at_entry": {}, "technical_score": {}, "exit_type": {}, "cluster": {}}
    for t in rep["trades"]:
        groups["regime_at_entry"].setdefault(by_regime.get(t["entry_date"], "missing"), []).append(t)
        groups["technical_score"].setdefault(str(t.get("technical_score")), []).append(t)
        groups["exit_type"].setdefault(t.get("exit_type") or "missing", []).append(t)
        groups["cluster"].setdefault(ticker_group(t["ticker"], config.strategy["clusters"]) or "none", []).append(t)
    out = {}
    for name, buckets in groups.items():
        out[name] = {}
        for k, ts in sorted(buckets.items()):
            s = trade_stats(ts)
            out[name][k] = {"trades": s["trades"], "win_rate_pct": s["win_rate_pct"],
                            "avg_r": s["avg_r"], "pnl": sum(t["pnl_net"] for t in ts)}
    return out


# --- odds check -----------------------------------------------------------------------------

def odds_check(returns_pct: list[float], entry: float, stop: float, target_r: float,
               horizon: int = 4, runs: int = 1000, seed: int = SEED) -> dict:
    """Bootstrap this stock's own daily returns: does +target_r R come before the stop?"""
    risk_frac = (entry - stop) / entry
    if entry <= 0 or stop >= entry or not returns_pct:
        return {"error": "missing: need a positive entry and a stop below it"}
    rng = np.random.default_rng(seed)
    draws = rng.choice(np.asarray(returns_pct, dtype=float), size=(runs, horizon), replace=True)
    rel = np.cumprod(1 + draws / 100, axis=1)
    stop_rel, target_rel = 1 - risk_frac, 1 + target_r * risk_frac
    hit_stop = rel <= stop_rel
    hit_target = rel >= target_rel
    first_stop = np.where(hit_stop.any(1), hit_stop.argmax(1), horizon)
    first_target = np.where(hit_target.any(1), hit_target.argmax(1), horizon)
    target_first = (first_target < first_stop).mean() * 100
    stop_first = (first_stop < first_target).mean() * 100
    return {"entry": entry, "stop": round(stop, 4), "risk_pct": round(risk_frac * 100, 3),
            "target_r": target_r, "target_pct": round(target_r * risk_frac * 100, 3), "horizon": horizon,
            "runs": runs, "seed": seed, "lookback_days": len(returns_pct),
            "p_target_first_pct": round(float(target_first), 2),
            "p_stop_first_pct": round(float(stop_first), 2),
            "p_neither_pct": round(float(100 - target_first - stop_first), 2)}


def candidate_odds(rep: dict, loaded, config: Config, ticker: str | None,
                   target_r: float, horizon: int) -> dict:
    last_closed = rep["last_closed"]
    if ticker:
        t = ticker.upper()
        bars = [b for b in loaded.bars[t] if b["date"] < last_closed]
        if not bars:
            return {"ticker": t, "error": "missing: no closed bars"}
        entry = float(bars[-1]["close"])
        stop = entry - float(config.strategy["exit"]["stop_atr_multiple"]) * atr(bars, sizing_atr_len(config.risk))
    else:
        closed = sorted(rep["trades"], key=lambda x: x["entry_date"])
        if not closed:
            return {"error": "missing: no closed trades to pick a candidate from"}
        trade = closed[-1]
        t = trade["ticker"]
        if not trade.get("r_multiple") or not trade.get("shares"):
            return {"ticker": t, "error": "missing: trade has no R multiple to recover the stop"}
        bars = [b for b in loaded.bars[t] if b["date"] < trade["entry_date"]]
        entry = float(trade["entry_price"])
        risk_ps = (trade["pnl_net"] / trade["r_multiple"]) / trade["shares"]
        stop = entry - risk_ps
    returns_pct = [(b / a - 1) * 100 for a, b in zip([x["close"] for x in bars],
                                                     [x["close"] for x in bars[1:]])]
    out = odds_check(returns_pct, entry, stop, target_r, horizon)
    return {"ticker": t, "source": "candidate argument" if ticker else "latest closed trade", **out}


# --- orchestration --------------------------------------------------------------------------

def analyse(config: Config, capture: Path, sessions: int, candidate: str | None,
            target_r: float, horizon: int) -> dict:
    loaded = rp.load_committed(Path(capture), config)
    base = rp.run_replay(config, sessions=sessions, loaded=loaded)
    start = float(config.strategy["accounts"]["starting_equity_usd"])
    dates = [r["date"] for r in base["rows"]]
    mc = monte_carlo([t["pnl_net"] for t in base["trades"]], start)
    mc["original"] = {"max_dd_pct": base["max_dd_pct"], "return_pct": base["total_return_pct"]}
    mc["worst_dd_multiple"] = mc["dd_pct"]["worst"] / base["max_dd_pct"] if base["max_dd_pct"] else "missing"
    base["walk_forward"] = walk_forward(base["trades"], dates, start)
    sens = sensitivity(config, loaded, dates, sessions, base)
    gate = gate_evidence(config, sens, base["walk_forward"]["oos"], base["max_dd_pct"])
    return {
        "capture": str(capture), "sessions": len(dates), "first_session": dates[0], "last_session": dates[-1],
        "closed_trades": len(base["trades"]), "win_rate_pct": base["overall"]["win_rate_pct"],
        "avg_r": base["overall"]["avg_r"], "return_pct": base["total_return_pct"],
        "max_dd_pct": base["max_dd_pct"], "final_equity": base["final_equity"],
        "monte_carlo": mc, "walk_forward": base["walk_forward"],
        "sensitivity": sens, "gate": gate,
        "ladder": ladder_report(base, config),
        "breakdowns": by_group(base, config),
        "odds": candidate_odds(base, loaded, config, candidate, target_r, horizon),
        "baseline_risk_fired": dict(base["risk_fired"]),
        "last_closed": base["last_closed"],
    }


# --- markdown report ------------------------------------------------------------------------

def money(x) -> str:
    return "missing" if not isinstance(x, (int, float)) else f"{x:,.2f}"


def num(x, places: int = 2) -> str:
    return "missing" if not isinstance(x, (int, float)) else f"{x:.{places}f}"


def render(res: dict) -> str:
    mc, wf = res["monte_carlo"], res["walk_forward"]
    L = ["# Robustness lab", "",
         f"Capture `{res['capture']}`: {res['sessions']} closed sessions, {res['first_session']} to "
         f"{res['last_session']}. Baseline replay: {res['closed_trades']} closed trades, win rate "
         f"{num(res['win_rate_pct'])}%, average {num(res['avg_r'], 4)}R, return {num(res['return_pct'])}%, "
         f"max drawdown {num(res['max_dd_pct'])}%, final equity {money(res['final_equity'])} USD.", "",
         "Reporting only: no parameter was changed and no config file was written.", "",
         "## 1. Monte Carlo (trade order reshuffled)", "",
         f"{mc['runs']} runs, seed {mc['seed']}, {mc['trades']} trades. Original max drawdown "
         f"{num(mc['original']['max_dd_pct'])}%, original return {num(mc['original']['return_pct'])}%.", "",
         "| Metric | Median | 5th pct | 95th pct | Worst case |", "|---|---|---|---|---|",
         f"| Max drawdown % | {num(mc['dd_pct']['median'])} | {num(mc['dd_pct']['p5'])} | "
         f"{num(mc['dd_pct']['p95'])} | {num(mc['dd_pct']['worst'])} |",
         f"| Final return % | {num(mc['return_pct']['median'])} | {num(mc['return_pct']['p5'])} | "
         f"{num(mc['return_pct']['p95'])} | {num(mc['return_pct']['worst'])} |", "",
         f"Worst-case drawdown is {num(mc['worst_dd_multiple'])}x the original. "
         "The final return is identical in every order (same trades, same total); only the path changes. "
         "Share of runs whose drawdown reached each ladder step: "
         + ", ".join(f"{k} {num(v)}% of runs" for k, v in mc["ladder_hit_pct"].items()) + ".", "",
         "## 2. Walk-forward (train 120 sessions, test 40, roll 40)", "",
         f"{len(wf['windows'])} windows. Sign of average R held between the in-sample and out-of-sample "
         f"halves in {wf['windows_with_sign']} of {wf['windows_with_both']} windows that traded on both sides. "
         f"Pooled out-of-sample: {wf['oos']['trades']} trades, win rate {num(wf['oos']['win_rate_pct'])}%, "
         f"average {num(wf['oos']['avg_r'], 4)}R, P&L {money(wf['oos']['pnl'])} USD.", "",
         "| Train start | Train end | Test start | Test end | IS trades | IS ret % | IS win % | IS avg R "
         "| OOS trades | OOS ret % | OOS win % | OOS avg R | Sign holds |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for w in wf["windows"]:
        i, o = w["in_sample"], w["out_of_sample"]
        L.append(f"| {w['train_start']} | {w['train_end']} | {w['test_start']} | {w['test_end']} "
                 f"| {i['trades']} | {num(i['return_pct'])} | {num(i['win_rate_pct'])} | {num(i['avg_r'], 4)} "
                 f"| {o['trades']} | {num(o['return_pct'])} | {num(o['win_rate_pct'])} | {num(o['avg_r'], 4)} "
                 f"| {'yes' if w['sign_holds'] else 'no'} |")
    L += ["", "## 3. One-at-a-time sensitivity (coach bounds)", ""]
    for key, series in res["sensitivity"].items():
        L += [f"### {key}", "", "| Value | Return % | Max DD % | Trades | OOS avg R | OOS P&L USD | Plateau ratio |",
              "|---|---|---|---|---|---|---|"]
        for s in series:
            L.append(f"| {s['value']} | {num(s['return_pct'])} | {num(s['max_dd_pct'])} | {s['trades']} "
                     f"| {num(s['oos']['avg_r'], 4)} | {money(s['oos']['pnl'])} | {num(s['plateau_ratio'], 3)} |")
        best = max(series, key=lambda s: s["plateau_ratio"])
        L += ["", f"Widest plateau: value {best['value']} (ratio {num(best['plateau_ratio'], 3)}).", ""]
    od = res["odds"]
    L += ["## 4. Odds check (informational; add to the decision record)", ""]
    if "error" in od:
        L.append(f"missing: {od['error']}")
    else:
        L.append(f"Candidate {od['ticker']} ({od['source']}): entry {num(od['entry'])} USD, stop "
                 f"{num(od['stop'])} USD ({num(od['risk_pct'])}% risk), target +{od['target_r']}R "
                 f"({num(od['target_pct'])}%) within {od['horizon']} sessions. Bootstrapped {od['runs']} times "
                 f"from this stock's own {od['lookback_days']} daily returns: reached target first "
                 f"{num(od['p_target_first_pct'])}%, stopped first {num(od['p_stop_first_pct'])}%, "
                 f"neither {num(od['p_neither_pct'])}%.")
    lad = res["ladder"]
    L += ["", "## 5. Drawdown ladder", "",
          "Sessions on which each configured rung fired. The ladder is read from `config/risk.yaml`; "
          "no rung is simulated in or out.", "",
          "| Rung | Trigger | Action | Sessions fired |", "|---|---|---|---|"]
    for rung in lad["rungs"]:
        L.append(f"| {rung['index']} | `{rung['trigger']}` | {rung['action']} | {rung['sessions']} |")
    L += ["", "## 6. Replay breakdowns", ""]
    titles = {"regime_at_entry": "Regime at entry", "technical_score": "Technical score",
              "exit_type": "Exit type", "cluster": "Cluster"}
    for name, buckets in res["breakdowns"].items():
        L += [f"### {titles.get(name, name)}", "", "| Group | Trades | Win rate % | Avg R | P&L USD |",
              "|---|---|---|---|---|"]
        for k, s in buckets.items():
            L.append(f"| {k} | {s['trades']} | {num(s['win_rate_pct'])} | {num(s['avg_r'], 4)} | {money(s['pnl'])} |")
        L.append("")
    L += ["## 7. Coach gate", "",
          "A proposed change may only be written when its value is not worse out-of-sample (average R, "
          "P&L and max drawdown) and sits on a plateau. The evidence lives in `logs/robustness/gate.json`; "
          "post-mortem refuses any change it cannot match to a passing entry and logs the refusal to "
          "`memory/CHANGELOG.md`.", "",
          "| Key | Value | OOS avg R | OOS P&L | Max DD % | Plateau ratio | Gate |", "|---|---|---|---|---|---|---|"]
    for key, entries in res["gate"]["editable"].items():
        for e in entries:
            verdict = coach_gate.evaluate(e)
            L.append(f"| {key} | {e['value']} | {num(e['oos_avg_r'], 4)} | {money(e['oos_pnl'])} "
                     f"| {num(e['max_dd_pct'])} | {num(e['plateau_ratio'], 3)} "
                     f"| {'PASS' if verdict['passed'] else 'FAIL'} |")
    L.append("")
    return "\n".join(L) + "\n"


def verdict(res: dict) -> str:
    mc, wf = res["monte_carlo"], res["walk_forward"]
    passing = [f"{k}={e['value']}" for k, entries in res["gate"]["editable"].items()
               for e in entries if e["value"] != e["from"] and coach_gate.evaluate(e)["passed"]]
    plateaus = []
    for key, series in res["sensitivity"].items():
        current = res["gate"]["editable"][key][0]["from"]
        row = next((s for s in series if s["value"] == current), None)
        if row is not None:
            label = "wide plateau" if row["plateau_ratio"] >= coach_gate.PLATEAU_MIN_RATIO else "narrow spike"
            plateaus.append(f"{key}={current} is a {label} (adjacent ratio {row['plateau_ratio']:.2f})")
    return (f"Verdict: thin edge, not proven. {res['closed_trades']} closed trades over {res['sessions']} "
            f"sessions returned {num(res['return_pct'])}% at {num(res['max_dd_pct'])}% max drawdown, average "
            f"{num(res['avg_r'], 4)}R per trade. Reshuffling the same trades keeps the return fixed but puts "
            f"median drawdown at {num(mc['dd_pct']['median'])}% and the worst of {mc['runs']} orders at "
            f"{num(mc['dd_pct']['worst'])}% ({num(mc['worst_dd_multiple'])}x the original); "
            f"{num(mc['ladder_hit_pct']['4%'])}% of orders reach 4%, "
            f"{num(mc['ladder_hit_pct']['6%'])}% reach 6%. Walk-forward: the sign of average R held in "
            f"{wf['windows_with_sign']} of {wf['windows_with_both']} windows; pooled out-of-sample "
            f"{num(wf['oos']['avg_r'], 4)}R over {wf['oos']['trades']} trades. Current settings: "
            f"{'; '.join(plateaus)}. Changes passing the gate: "
            f"{', '.join(passing) if passing else 'none'}. Nothing was changed.")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--capture", default=str(DEFAULT_CAPTURE))
    p.add_argument("--sessions", type=int, default=0, help="0 = every session in the capture")
    p.add_argument("--candidate", default=None, help="ticker for the odds check; default latest closed trade")
    p.add_argument("--odds-target-r", type=float, default=2.0)
    p.add_argument("--odds-horizon", type=int, default=4)
    p.add_argument("--json-out", default=None)
    p.add_argument("--gate-out", default=str(GATE_PATH))
    p.add_argument("--md-out", default=None)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_config(args.strategy, args.risk)
    res = analyse(config, Path(args.capture), args.sessions, args.candidate, args.odds_target_r,
                  args.odds_horizon)
    res["verdict"] = verdict(res)
    day = res["last_closed"]
    write_json(Path(args.json_out) if args.json_out else LOGS_DIR / "robustness" / f"{day}.json", res)
    coach_gate.write_gate(res["gate"], Path(args.gate_out))
    if args.md_out:
        text = render(res) + "\n" + res["verdict"] + "\n"
        write_text(Path(args.md_out), text)
    print(json.dumps({"closed_trades": res["closed_trades"], "return_pct": res["return_pct"],
                      "max_dd_pct": res["max_dd_pct"], "verdict": res["verdict"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
