import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import load_config as lc  # noqa: E402


def _write_pair(tmp_path, strategy_mut=None, risk_mut=None):
    strategy = yaml.safe_load((ROOT / "config" / "strategy.yaml").read_text(encoding="utf-8"))
    risk = yaml.safe_load((ROOT / "config" / "risk.yaml").read_text(encoding="utf-8"))
    if strategy_mut:
        strategy_mut(strategy)
    if risk_mut:
        risk_mut(risk)
    strategy_path = tmp_path / "strategy.yaml"
    risk_path = tmp_path / "risk.yaml"
    strategy_path.write_text(yaml.safe_dump(strategy, sort_keys=False), encoding="utf-8")
    risk_path.write_text(yaml.safe_dump(risk, sort_keys=False), encoding="utf-8")
    return strategy_path, risk_path


def _errors(tmp_path, **kwargs):
    strategy_path, risk_path = _write_pair(tmp_path, **kwargs)
    with pytest.raises(lc.ConfigError) as exc:
        lc.load_config(strategy_path, risk_path)
    return exc.value.errors


@pytest.mark.parametrize("section,key,value", [
    ("participation", "min_distinct_tickers", 0),
    ("participation", "min_distinct_tickers", 1.5),
    ("participation", "check_date", date(2026, 12, 1)),
    ("participation", "check_run", "us_mid"),
    ("outlook", "sector_etfs", ["ZZZZ"]),
    ("outlook", "lookback_sessions", 0),
    ("outlook", "breadth_bear_pct", 100),
    ("outlook", "event_min_star", 4),
])
def test_briefing_schema_validates(tmp_path, section, key, value):
    errors = _errors(tmp_path, strategy_mut=lambda s: s[section].update({key: value}))
    assert any(section in error for error in errors)


def test_real_config_validates_confirmed():
    config = lc.load_config()
    assert config.account_id != lc.UNCONFIRMED
    assert config.account_confirmed is True
    assert config.warnings == ()


def test_main_prints_ok_without_warning(capsys):
    assert lc.main([]) == 0
    assert capsys.readouterr().out.strip().splitlines() == ["OK"]


def test_main_prints_warning_then_ok_for_unconfirmed(tmp_path, capsys):
    strategy_path, risk_path = _write_pair(
        tmp_path, strategy_mut=lambda s: s["accounts"].update(competition_account_id=lc.UNCONFIRMED)
    )
    assert lc.main(["--strategy", str(strategy_path), "--risk", str(risk_path)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0].startswith("WARNING:")
    assert lines[-1] == "OK"


def test_missing_key_fails_loudly(tmp_path):
    errors = _errors(tmp_path, strategy_mut=lambda s: s["entry"].pop("min_technical_score"))
    assert any("entry.min_technical_score: missing" in e for e in errors)


@pytest.mark.parametrize("value", [2, 6])
def test_min_technical_score_bounds(tmp_path, value):
    errors = _errors(tmp_path, strategy_mut=lambda s: s["entry"].update(min_technical_score=value))
    assert any("min_technical_score" in e for e in errors)


@pytest.mark.parametrize("value", [1.0, 3.5])
def test_stop_atr_multiple_bounds(tmp_path, value):
    errors = _errors(tmp_path, strategy_mut=lambda s: s["exit"].update(stop_atr_multiple=value))
    assert any("stop_atr_multiple" in e for e in errors)


def test_duplicate_universe(tmp_path):
    errors = _errors(tmp_path, strategy_mut=lambda s: s["universe"].append(s["universe"][0]))
    assert any("duplicate" in e for e in errors)


def test_cluster_member_outside_universe(tmp_path):
    errors = _errors(tmp_path, strategy_mut=lambda s: s["clusters"]["ai_megacap"].append("ZZZZ"))
    assert any("not in universe" in e for e in errors)


def test_calendar_date_outside_window(tmp_path):
    errors = _errors(
        tmp_path,
        strategy_mut=lambda s: s["calendar"].update(final_day=date(2026, 12, 1)),
    )
    assert any("final_day" in e and "outside window" in e for e in errors)


def test_event_block_unknown_cluster(tmp_path):
    errors = _errors(
        tmp_path,
        strategy_mut=lambda s: s["calendar"]["event_blocks"][0].update(block_clusters=["nope"]),
    )
    assert any("is not a cluster" in e for e in errors)


def test_unenforceable_time_in_force_rejected(tmp_path):
    errors = _errors(
        tmp_path,
        strategy_mut=lambda s: s["entry"]["order"].update(time_in_force="gtc"),
    )
    assert any("time_in_force" in e for e in errors)


def test_wrong_version_rejected(tmp_path):
    errors = _errors(tmp_path, strategy_mut=lambda s: s.update(version=1.1))
    assert any("version" in e for e in errors)


def test_wrong_type_rejected(tmp_path):
    errors = _errors(
        tmp_path,
        strategy_mut=lambda s: s["entry"].update(max_new_positions_per_run="3"),
    )
    assert any("expected int" in e for e in errors)


def test_unexpected_key_rejected(tmp_path):
    errors = _errors(tmp_path, strategy_mut=lambda s: s.update(extra_key=1))
    assert any("extra_key: unexpected key" in e for e in errors)


def test_prohibited_p1_account_rejected(tmp_path):
    errors = _errors(
        tmp_path,
        strategy_mut=lambda s: s["accounts"].update(competition_account_id="9900002"),
    )
    assert any("P1 account" in e for e in errors)


def test_risk_pct_bounds(tmp_path):
    errors = _errors(tmp_path, risk_mut=lambda r: r["per_trade"].update(risk_pct=0.9))
    assert any("risk_pct" in e for e in errors)


def test_risk_multiplier_floor(tmp_path):
    errors = _errors(tmp_path, risk_mut=lambda r: r["runtime"].update(risk_multiplier=0.1))
    assert any("risk_multiplier" in e for e in errors)


def test_competition_position_cap(tmp_path):
    errors = _errors(tmp_path, risk_mut=lambda r: r["limits"].update(max_positions=101))
    assert any("max_positions" in e for e in errors)


def test_order_notional_inversion(tmp_path):
    errors = _errors(
        tmp_path, risk_mut=lambda r: r["limits"].update(min_order_notional_usd=10000)
    )
    assert any("min_order_notional_usd" in e for e in errors)


def test_empty_drawdown_ladder(tmp_path):
    errors = _errors(tmp_path, risk_mut=lambda r: r.update(drawdown_ladder=[]))
    assert any("drawdown_ladder" in e for e in errors)


def test_drawdown_ladder_after_the_approved_change(config):
    assert [r["trigger"] for r in config.risk["drawdown_ladder"]] == [
        "day_pnl <= -1.5%", "dd >= 4%", "dd >= 6%"]


def test_recovery_rung_values(config):
    rung = config.risk["drawdown_ladder"][1]
    assert rung["cooldown_sessions"] == 2
    assert rung["recover_dd_pct"] == 2
    assert rung["recover_multiplier"] == 0.5


def test_recovery_keys_must_appear_together(tmp_path):
    errors = _errors(tmp_path,
                     risk_mut=lambda r: r["drawdown_ladder"][1].pop("recover_dd_pct"))
    assert any("must appear together" in e for e in errors)


@pytest.mark.parametrize("value", [0, 4, 5])
def test_recover_dd_pct_bounds(tmp_path, value):
    errors = _errors(tmp_path,
                     risk_mut=lambda r: r["drawdown_ladder"][1].update(recover_dd_pct=value))
    assert any("recover_dd_pct" in e for e in errors)


@pytest.mark.parametrize("value", [0.2, 1.0, 1.5])
def test_recover_multiplier_bounds(tmp_path, value):
    errors = _errors(tmp_path,
                     risk_mut=lambda r: r["drawdown_ladder"][1].update(recover_multiplier=value))
    assert any("recover_multiplier" in e for e in errors)


def test_cooldown_sessions_must_be_at_least_one(tmp_path):
    errors = _errors(tmp_path,
                     risk_mut=lambda r: r["drawdown_ladder"][1].update(cooldown_sessions=0))
    assert any("cooldown_sessions" in e for e in errors)


def test_recovery_keys_are_only_allowed_on_a_dd_trigger(tmp_path):
    def add_keys(r):
        r["drawdown_ladder"][0].update(cooldown_sessions=2, recover_dd_pct=2,
                                       recover_multiplier=0.5)
    errors = _errors(tmp_path, risk_mut=add_keys)
    assert any("must trigger on dd" in e for e in errors)


def test_at_most_one_recovery_rung(tmp_path):
    def duplicate(r):
        r["drawdown_ladder"][2].update(cooldown_sessions=2, recover_dd_pct=2,
                                       recover_multiplier=0.5)
    errors = _errors(tmp_path, risk_mut=duplicate)
    assert any("at most one rung" in e for e in errors)


def test_missing_control_state(tmp_path):
    errors = _errors(tmp_path, risk_mut=lambda r: r["control_states"].pop("FROZEN"))
    assert any("control_states.FROZEN: missing" in e for e in errors)


@pytest.mark.parametrize("value", [0, 7])
def test_retry_attempts_bounds(tmp_path, value):
    errors = _errors(tmp_path, strategy_mut=lambda s: s["data"]["retry"].update(max_attempts=value))
    assert any("data.retry.max_attempts" in error for error in errors)


def test_retry_backoff_must_cover_attempts(tmp_path):
    errors = _errors(tmp_path, strategy_mut=lambda s: s["data"]["retry"].update(backoff_seconds=[2, 5]))
    assert any("one delay per retry" in error for error in errors)


def test_retry_backoff_must_be_non_decreasing(tmp_path):
    errors = _errors(tmp_path, strategy_mut=lambda s: s["data"]["retry"].update(backoff_seconds=[5, 2, 1]))
    assert any("non-decreasing" in error for error in errors)


def test_real_config_has_retry_policy(config):
    retry = config.strategy["data"]["retry"]
    assert retry["max_attempts"] == 4
    assert retry["backoff_seconds"] == [2, 5, 10]


def test_main_reports_failure(tmp_path, capsys):
    strategy_path, risk_path = _write_pair(
        tmp_path, strategy_mut=lambda s: s["entry"].pop("min_technical_score")
    )
    assert lc.main(["--strategy", str(strategy_path), "--risk", str(risk_path)]) == 1
    assert "FAIL:" in capsys.readouterr().out
