"""Validate config/strategy.yaml and config/risk.yaml against the v2.0 schema.

Fails loudly on a missing key, an out-of-bounds value or a broken
cross-reference. An "unconfirmed" competition account is the one exception: it
prints a WARNING instead of failing, because the kit starts in
market-data-only mode.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
STRATEGY_PATH = ROOT / "config" / "strategy.yaml"
RISK_PATH = ROOT / "config" / "risk.yaml"

UNCONFIRMED = "unconfirmed"
PROHIBITED_ACCOUNTS = ("9900002", "9900003", "9900004")

DATE = {"type": "date"}
STR = {"type": "str", "min_len": 1}
NUMBER = {"type": "number"}
INT = {"type": "int"}
HHMM = {"type": "str", "regex": r"([01][0-9]|2[0-3]):[0-5][0-9]"}

STRATEGY_SCHEMA: dict[str, Any] = {
    "type": "map",
    "required": {
        "name": {"type": "str", "enum": ["us-trend-desk"]},
        "version": {"type": "number", "enum": [2.0]},
        "base_currency": {"type": "str", "enum": ["USD"]},
        "accounts": {
            "type": "map",
            "required": {
                "competition_account_id": {"type": "str", "min_len": 1},
                "starting_equity_usd": {"type": "number", "gt": 0},
            },
        },
        "instruments": {
            "type": "map",
            "required": {
                "long_only": {"type": "bool"},
                "options": {"type": "bool"},
                "session": {"type": "str", "enum": ["regular"]},
                "session_hours": {
                    "type": "map",
                    "required": {
                        "open": HHMM,
                        "close": HHMM,
                        "half_day_close": HHMM,
                        "tz": {"type": "str", "enum": ["America/New_York"]},
                    },
                },
            },
        },
        "fees": {
            "type": "map",
            "required": {
                "per_order_usd": {"type": "number", "gte": 0},
                "sell_per_share_usd": {"type": "number", "gte": 0},
            },
        },
        "gauge": {"type": "str", "min_len": 1},
        "universe": {
            "type": "list",
            "min_len": 1,
            "unique": True,
            "items": {"type": "str", "regex": r"[A-Z][A-Z0-9]{0,4}"},
        },
        "clusters": {
            "type": "map",
            "values": {"type": "list", "min_len": 1, "unique": True, "items": STR},
        },
        "sectors": {
            "type": "map",
            "values": {"type": "list", "min_len": 1, "unique": True, "items": STR},
        },
        "regime": {
            "type": "map",
            "required": {
                "fast_ma": {"type": "int", "gte": 1},
                "slow_ma": {"type": "int", "gte": 1},
                "size_multiplier": {
                    "type": "map",
                    "required": {
                        "above_both": {"type": "number", "min": 0, "max": 1},
                        "above_one": {"type": "number", "min": 0, "max": 1},
                        "below_both": {"type": "number", "min": 0, "max": 1},
                    },
                },
                "when_below_both": {"type": "str", "min_len": 1},
            },
        },
        "technical_score": {
            "type": "map",
            "required": {
                "trend": {"type": "str", "min_len": 1},
                "macd": {"type": "str", "min_len": 1},
                "rsi": {"type": "str", "min_len": 1},
                "relative_strength": {"type": "str", "min_len": 1},
                "volume": {"type": "str", "min_len": 1},
            },
        },
        "catalyst_score": {
            "type": "map",
            "required": {
                "min": {"type": "int"},
                "max": {"type": "int"},
                "scored_by": {"type": "str", "min_len": 1},
                "top_n": {"type": "int", "gte": 1},
            },
        },
        "entry": {
            "type": "map",
            "required": {
                "min_technical_score": {"type": "int", "min": 3, "max": 5},
                "min_catalyst_score": {"type": "int"},
                "earnings_blackout_sessions": {"type": "int", "gte": 0},
                "max_gap_atr": {"type": "number", "gt": 0},
                "max_new_positions_per_run": {"type": "int", "gte": 1},
                "reentry_cooldown_sessions": {"type": "int", "gte": 0},
                "order": {
                    "type": "map",
                    "required": {
                        "type": {"type": "str", "enum": ["limit"]},
                        "offset_pct": {"type": "number", "gte": 0},
                        "time_in_force": {"type": "str", "enum": ["day"]},
                        "cancel_unfilled": {"type": "str", "enum": ["at_next_run"]},
                    },
                },
            },
        },
        "exit": {
            "type": "map",
            "required": {
                "stop_atr_multiple": {"type": "number", "min": 1.5, "max": 3.0},
                "breakeven_at_r": {"type": "number", "gt": 0},
                "partial": {
                    "type": "map",
                    "required": {
                        "at_r": {"type": "number", "gt": 0},
                        "fraction": {"type": "number", "gt": 0, "max": 1},
                    },
                },
                "trail_atr_multiple": {"type": "number", "gt": 0},
                "time_stop": {
                    "type": "map",
                    "required": {
                        "sessions": {"type": "int", "gte": 1},
                        "min_r": {"type": "number", "gte": 0},
                    },
                },
                "on_negative_catalyst": {"type": "str", "enum": ["exit_next_run"]},
                "on_regime_off": {"type": "str", "enum": ["exit_next_run"]},
            },
        },
        "data": {
            "type": "map",
            "required": {
                "max_quote_age_min": {"type": "number", "gt": 0},
                "retry": {
                    "type": "map",
                    "required": {
                        "max_attempts": {"type": "int", "gte": 1, "max": 6},
                        "backoff_seconds": {
                            "type": "list",
                            "min_len": 1,
                            "items": {"type": "number", "gt": 0},
                        },
                    },
                },
            },
        },
        "participation": {
            "type": "map",
            "required": {
                "min_distinct_tickers": {"type": "int", "gte": 1},
                "check_date": DATE,
                "check_run": {"type": "str", "enum": ["us_open"]},
            },
        },
        "outlook": {
            "type": "map",
            "required": {
                "sector_etfs": {"type": "list", "min_len": 1, "unique": True, "items": STR},
                "lookback_sessions": {"type": "int", "gte": 1},
                "breadth_bull_pct": {"type": "number", "min": 0, "max": 100},
                "breadth_bear_pct": {"type": "number", "min": 0, "max": 100},
                "event_min_star": {"type": "int", "min": 1, "max": 3},
                "event_country": STR,
            },
        },
        "calendar": {
            "type": "map",
            "required": {
                "window": {
                    "type": "map",
                    "required": {"start": DATE, "end": DATE},
                },
                "probation": {
                    "type": "map",
                    "required": {
                        "date": DATE,
                        "risk_multiplier": {"type": "number", "gt": 0, "max": 1},
                    },
                },
                "us_closed": {"type": "list", "unique": True, "items": DATE},
                "us_half_day": {"type": "list", "unique": True, "items": DATE},
                "final_day": DATE,
                "flatten_all": DATE,
                "event_blocks": {
                    "type": "list",
                    "items": {
                        "type": "map",
                        "required": {
                            "date": DATE,
                            "block_clusters": {
                                "type": "list",
                                "min_len": 1,
                                "unique": True,
                                "items": STR,
                            },
                            "why": {"type": "str", "min_len": 1},
                        },
                    },
                },
            },
        },
    },
}

RISK_SCHEMA: dict[str, Any] = {
    "type": "map",
    "required": {
        "per_trade": {
            "type": "map",
            "required": {
                "risk_pct": {"type": "number", "min": 0.25, "max": 0.75},
                "sizing": {"type": "str", "min_len": 1},
            },
        },
        "runtime": {
            "type": "map",
            "required": {
                "risk_multiplier": {"type": "number", "gte": 0.25, "max": 1.0},
                "risk_multiplier_floor": {"type": "number", "gte": 0.25, "max": 1.0},
            },
        },
        "limits": {
            "type": "map",
            "required": {
                "max_position_pct": {"type": "number", "gt": 0, "max": 40},
                "max_sector_pct": {"type": "number", "gt": 0, "max": 100},
                "max_cluster_positions": {"type": "int", "gte": 1},
                "max_positions": {"type": "int", "gte": 1, "max": 100},
                "min_cash_pct": {"type": "number", "gte": 0, "max": 100},
                "max_portfolio_heat_pct": {"type": "number", "gt": 0, "max": 100},
                "min_order_notional_usd": {"type": "number", "gt": 0},
                "max_order_notional_usd": {"type": "number", "gt": 0},
                "max_orders_per_day": {"type": "int", "gte": 1, "max": 200},
                "max_price_deviation_pct": {"type": "number", "gt": 0, "max": 100},
            },
        },
        "competition_rules": {
            "type": "map",
            "required": {
                "account": {"type": "str", "min_len": 1},
                "instruments": {"type": "str", "min_len": 1},
                "never": {"type": "list", "min_len": 1, "items": STR},
            },
        },
        "drawdown_ladder": {
            "type": "list",
            "min_len": 1,
            "items": {
                "type": "map",
                "required": {
                    "trigger": {"type": "str", "min_len": 1},
                    "action": {"type": "str", "min_len": 1},
                },
                "optional": {
                    "cooldown_sessions": {"type": "int", "gte": 1},
                    "recover_dd_pct": {"type": "number", "gt": 0, "lt": 4},
                    "recover_multiplier": {"type": "number", "gte": 0.25, "lt": 1},
                },
            },
        },
        "control_states": {
            "type": "map",
            "required": {
                "RUN": {"type": "str", "min_len": 1},
                "HALT": {"type": "str", "min_len": 1},
                "FROZEN": {"type": "str", "min_len": 1},
            },
        },
        "kill_switches": {
            "type": "map",
            "required": {
                "drawdown": {
                    "type": "map",
                    "required": {
                        "when": {"type": "str", "min_len": 1},
                        "do": {"type": "str", "min_len": 1},
                    },
                },
                "integrity": {
                    "type": "map",
                    "required": {
                        "when": {"type": "list", "min_len": 1, "items": STR},
                        "do": {"type": "str", "min_len": 1},
                    },
                },
                "manual": {
                    "type": "map",
                    "required": {"when": {"type": "str", "min_len": 1}},
                    "optional": {"do": {"type": "str", "min_len": 1}},
                },
            },
        },
        "invalidation": {
            "type": "list",
            "min_len": 1,
            "items": {
                "type": "map",
                "required": {
                    "if": {"type": "str", "min_len": 1},
                    "then": {"type": "str", "min_len": 1},
                },
            },
        },
        "coach_fence": {
            "type": "map",
            "required": {
                "editable": {"type": "list", "min_len": 1, "items": STR},
                "max_changes_per_day": {"type": "int", "gte": 0},
                "requires": {"type": "str", "min_len": 1},
                "forbidden": {"type": "str", "min_len": 1},
            },
        },
    },
}


class ConfigError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


@dataclass(frozen=True)
class Config:
    strategy: dict[str, Any]
    risk: dict[str, Any]
    account_id: str
    warnings: tuple[str, ...] = ()

    @property
    def account_confirmed(self) -> bool:
        return self.account_id != UNCONFIRMED


def _type_ok(value: Any, kind: str) -> bool:
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "str":
        return isinstance(value, str)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "date":
        return isinstance(value, date)
    if kind == "map":
        return isinstance(value, dict)
    if kind == "list":
        return isinstance(value, list)
    raise AssertionError(f"unknown schema type {kind!r}")


def _check(value: Any, spec: dict[str, Any], path: str, errors: list[str]) -> None:
    kind = spec["type"]
    if not _type_ok(value, kind):
        errors.append(f"{path}: expected {kind}, got {type(value).__name__}")
        return

    if "enum" in spec and value not in spec["enum"]:
        errors.append(f"{path}: {value!r} not in {spec['enum']!r}")

    if kind in ("number", "int"):
        bounds = (
            ("gt", lambda v, b: v > b, ">"),
            ("gte", lambda v, b: v >= b, ">="),
            ("lt", lambda v, b: v < b, "<"),
            ("lte", lambda v, b: v <= b, "<="),
            ("min", lambda v, b: v >= b, ">="),
            ("max", lambda v, b: v <= b, "<="),
        )
        for key, compare, label in bounds:
            if key in spec and not compare(value, spec[key]):
                errors.append(f"{path}: {value!r} must be {label} {spec[key]!r}")

    if kind == "str":
        if "min_len" in spec and len(value) < spec["min_len"]:
            errors.append(f"{path}: string shorter than {spec['min_len']}")
        if "regex" in spec and not re.fullmatch(spec["regex"], value):
            errors.append(f"{path}: {value!r} does not match {spec['regex']!r}")

    if kind == "list":
        if "min_len" in spec and len(value) < spec["min_len"]:
            errors.append(f"{path}: needs at least {spec['min_len']} item(s)")
        if spec.get("unique") and len(set(value)) != len(value):
            errors.append(f"{path}: duplicate items")
        if "items" in spec:
            for i, item in enumerate(value):
                _check(item, spec["items"], f"{path}[{i}]", errors)

    if kind == "map":
        required = spec.get("required", {})
        optional = spec.get("optional", {})
        for key, subspec in required.items():
            if key not in value:
                errors.append(f"{path}.{key}: missing")
            else:
                _check(value[key], subspec, f"{path}.{key}", errors)
        for key, subspec in optional.items():
            if key in value:
                _check(value[key], subspec, f"{path}.{key}", errors)
        if "values" in spec:
            for key, item in value.items():
                if key not in required and key not in optional:
                    _check(item, spec["values"], f"{path}.{key}", errors)
        else:
            for key in value:
                if key not in required and key not in optional:
                    errors.append(f"{path}.{key}: unexpected key")


def _cross_checks(strategy: dict[str, Any], risk: dict[str, Any], errors: list[str]) -> None:
    universe = strategy["universe"]
    for ticker in strategy["outlook"]["sector_etfs"]:
        if ticker not in universe:
            errors.append(f"strategy.outlook.sector_etfs: {ticker!r} not in universe")
    if strategy["outlook"]["breadth_bear_pct"] >= strategy["outlook"]["breadth_bull_pct"]:
        errors.append("strategy.outlook: breadth_bear_pct must be below breadth_bull_pct")
    check_date = strategy["participation"]["check_date"]
    window = strategy["calendar"]["window"]
    if not window["start"] <= check_date <= window["end"]:
        errors.append("strategy.participation.check_date: outside window")

    if strategy["gauge"] not in universe:
        errors.append(f"strategy.yaml.gauge: {strategy['gauge']!r} is not in universe")
    for section in ("clusters", "sectors"):
        for name, members in strategy[section].items():
            for ticker in members:
                if ticker not in universe:
                    errors.append(f"strategy.yaml.{section}.{name}: {ticker!r} is not in universe")

    regime = strategy["regime"]
    if regime["fast_ma"] >= regime["slow_ma"]:
        errors.append("strategy.yaml.regime: fast_ma must be below slow_ma")

    retry = strategy["data"]["retry"]
    retries = retry["max_attempts"] - 1
    if len(retry["backoff_seconds"]) < retries:
        errors.append("strategy.yaml.data.retry.backoff_seconds: needs one delay per retry")
    if retry["backoff_seconds"] != sorted(retry["backoff_seconds"]):
        errors.append("strategy.yaml.data.retry.backoff_seconds: delays must be non-decreasing")

    catalyst = strategy["catalyst_score"]
    if catalyst["min"] > catalyst["max"]:
        errors.append("strategy.yaml.catalyst_score: min is above max")
    if catalyst["top_n"] > len(universe):
        errors.append("strategy.yaml.catalyst_score.top_n: exceeds universe size")
    if not catalyst["min"] <= strategy["entry"]["min_catalyst_score"] <= catalyst["max"]:
        errors.append("strategy.yaml.entry.min_catalyst_score: outside catalyst_score bounds")

    calendar = strategy["calendar"]
    start = calendar["window"]["start"]
    end = calendar["window"]["end"]
    if start > end:
        errors.append("strategy.yaml.calendar.window: start is after end")

    dated = [
        ("probation.date", calendar["probation"]["date"]),
        ("final_day", calendar["final_day"]),
        ("flatten_all", calendar["flatten_all"]),
    ]
    dated += [(f"us_closed[{i}]", d) for i, d in enumerate(calendar["us_closed"])]
    dated += [(f"us_half_day[{i}]", d) for i, d in enumerate(calendar["us_half_day"])]
    dated += [(f"event_blocks[{i}].date", b["date"]) for i, b in enumerate(calendar["event_blocks"])]
    for label, day in dated:
        if not start <= day <= end:
            errors.append(f"strategy.yaml.calendar.{label}: {day} outside window {start}..{end}")

    cluster_names = set(strategy["clusters"])
    for i, block in enumerate(calendar["event_blocks"]):
        for name in block["block_clusters"]:
            if name not in cluster_names:
                errors.append(
                    f"strategy.yaml.calendar.event_blocks[{i}].block_clusters: "
                    f"{name!r} is not a cluster"
                )

    limits = risk["limits"]
    runtime = risk["runtime"]
    if runtime["risk_multiplier"] < runtime["risk_multiplier_floor"]:
        errors.append("risk.yaml.runtime: risk_multiplier is below risk_multiplier_floor")
    hours = strategy["instruments"]["session_hours"]
    if not hours["open"] < hours["half_day_close"] <= hours["close"]:
        errors.append("strategy.yaml.instruments.session_hours: need open < half_day_close <= close")
    if limits["min_order_notional_usd"] >= limits["max_order_notional_usd"]:
        errors.append(
            "risk.yaml.limits: min_order_notional_usd must be below max_order_notional_usd"
        )
    if limits["max_cluster_positions"] > limits["max_positions"]:
        errors.append("risk.yaml.limits: max_cluster_positions exceeds max_positions")
    if strategy["entry"]["max_new_positions_per_run"] > limits["max_positions"]:
        errors.append(
            "strategy.yaml.entry.max_new_positions_per_run exceeds "
            "risk.yaml limits.max_positions"
        )

    recovery_keys = ("cooldown_sessions", "recover_dd_pct", "recover_multiplier")
    recovery_rungs = 0
    for i, rung in enumerate(risk["drawdown_ladder"]):
        present = [k for k in recovery_keys if k in rung]
        if not present:
            continue
        recovery_rungs += 1
        label = f"risk.yaml.drawdown_ladder[{i}]"
        missing = [k for k in recovery_keys if k not in rung]
        if missing:
            errors.append(f"{label}: recovery keys must appear together "
                          f"(missing {', '.join(missing)})")
            continue
        if not re.fullmatch(r"\s*dd\s*>=\s*-?[0-9.]+%\s*", str(rung["trigger"])):
            errors.append(f"{label}.trigger: a rung with recovery keys must trigger on dd >=")
        if not 0 < rung["recover_dd_pct"] < 4:
            errors.append(f"{label}.recover_dd_pct: must be between 0 and 4")
        if not 0.25 <= rung["recover_multiplier"] < 1:
            errors.append(f"{label}.recover_multiplier: must be between 0.25 and 1 (exclusive)")
        if rung["cooldown_sessions"] < 1:
            errors.append(f"{label}.cooldown_sessions: must be at least 1")
    if recovery_rungs > 1:
        errors.append("risk.yaml.drawdown_ladder: at most one rung may carry recovery keys")


def _read_yaml(path: Path, errors: list[str]) -> dict[str, Any] | None:
    try:
        with path.open(encoding="utf-8") as f:
            doc = yaml.safe_load(f)
    except FileNotFoundError:
        errors.append(f"{path.name}: file not found")
        return None
    except yaml.YAMLError as exc:
        errors.append(f"{path.name}: YAML error: {exc}")
        return None
    if not isinstance(doc, dict):
        errors.append(f"{path.name}: top level must be a mapping")
        return None
    return doc


def load_config(
    strategy_path: Path | str = STRATEGY_PATH,
    risk_path: Path | str = RISK_PATH,
) -> Config:
    strategy_path = Path(strategy_path)
    risk_path = Path(risk_path)
    errors: list[str] = []

    strategy = _read_yaml(strategy_path, errors)
    risk = _read_yaml(risk_path, errors)
    if strategy is not None:
        _check(strategy, STRATEGY_SCHEMA, strategy_path.name, errors)
    if risk is not None:
        _check(risk, RISK_SCHEMA, risk_path.name, errors)
    if not errors and strategy is not None and risk is not None:
        _cross_checks(strategy, risk, errors)

    account_id = ""
    if strategy is not None:
        accounts = strategy.get("accounts")
        if isinstance(accounts, dict):
            account_id = str(accounts.get("competition_account_id", ""))
        if account_id in PROHIBITED_ACCOUNTS:
            errors.append(
                f"{strategy_path.name}.accounts.competition_account_id: "
                f"{account_id!r} is a P1 account and must never be used"
            )

    if errors:
        raise ConfigError(errors)

    warnings: list[str] = []
    if account_id == UNCONFIRMED:
        warnings.append(
            'accounts.competition_account_id is "unconfirmed": market data and dry runs '
            "only; every live order is refused"
        )
    return Config(strategy=strategy, risk=risk, account_id=account_id, warnings=tuple(warnings))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", default=str(STRATEGY_PATH))
    parser.add_argument("--risk", default=str(RISK_PATH))
    args = parser.parse_args(argv)

    try:
        config = load_config(args.strategy, args.risk)
    except ConfigError as exc:
        print(f"FAIL: {len(exc.errors)} config error(s)")
        for error in exc.errors:
            print(f" - {error}")
        return 1

    for warning in config.warnings:
        print(f"WARNING: {warning}")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
