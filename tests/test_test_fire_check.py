"""Offline checks only: real dry-run fixtures, no broker, cloud or production writes."""

import json
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import socket
import subprocess
import sys

import pytest

import desk_common as dc
import run_cycle as rc
import signal_engine
import test_fire_check as check
from conftest import bars, write_skeptic
from test_run_cycle import WED_10ET, force, kill_setup, read, setup, snapshot_files, utc


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("FTSD_SESSION_DATE", raising=False)
    monkeypatch.setenv("FTSD_MEMORY_STORE", "must-not-sync")

    def forbidden(*args, **kwargs):
        pytest.fail("report-only check attempted network or live persistence")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(rc, "_commit_live", forbidden)
    monkeypatch.setattr(rc, "write_bars_cache", forbidden)
    monkeypatch.setattr(rc.sync_memory, "sync_from_env", forbidden)
    monkeypatch.setattr(rc.sync_memory, "root_from_env", forbidden)


def runtime(tmp_path, config, monkeypatch, now=WED_10ET, factory=setup, **kwargs):
    paths = factory(tmp_path, config, now, **kwargs)
    data = tmp_path / "data"
    raw = data / "raw" / dc.session_date(now, config.strategy).isoformat()
    raw.parent.mkdir(parents=True)
    paths.raw.rename(raw)
    for key, value in (("STATE_DIR", paths.state), ("LOGS_DIR", paths.logs),
                       ("DATA_DIR", data), ("DASHBOARD_DIR", paths.dashboard)):
        monkeypatch.setattr(dc, key, value)
    return replace(paths, raw=raw, cache=data / "cache", bars_cache=paths.state / "market_data")


def invoke(paths, capsys, now=WED_10ET):
    code = check.main([] if now is None else ["--now", now.isoformat()])
    captured = capsys.readouterr()
    assert not captured.err
    report = json.loads(captured.out)  # The only stdout is this JSON document.
    assert report == read(paths, "test_fire_report.json")
    assert report["run"] == "test_fire" and report["dry_run"] is True
    assert report["tickets"] == report["cancels"] == []
    assert report["test_fire_quantity_authorized"] is False
    assert report["authorization"] == "No eligible TEST_FIRE quantity is authorized by this check."
    return code, report


def test_direct_pipeline_defaults_and_no_authorization(tmp_path, config, monkeypatch, capsys):
    paths = runtime(tmp_path, config, monkeypatch)
    gauge = config.strategy["gauge"]
    force(monkeypatch, {gauge: {}})
    write_skeptic(paths.state, dc.session_date(WED_10ET, config.strategy).isoformat(),
                  {gauge: {"vote": "BUY"}})
    real = rc.cycle
    calls = []

    def cycle(run, **kwargs):
        calls.append((run, kwargs))
        assert kwargs["log"] is not print
        assert kwargs["paths"] == paths
        assert kwargs["paths"].sync is False and kwargs["paths"].memory_root is None
        return real(run, **kwargs)

    monkeypatch.setattr(rc, "cycle", cycle)
    before = snapshot_files(tmp_path)
    code, report = invoke(paths, capsys)
    assert code == 0 and report["status"] == "done"
    assert report["eligibility"] == "requires_supervised_guard_review"
    assert report["regime"]["state"] == "above_both" and report["candidate_path"] == gauge
    assert report["generated_at_sgt"] == dc.ts_sgt(WED_10ET)
    assert report["session_date"] == dc.session_date(WED_10ET, config.strategy).isoformat()
    assert len(calls) == 1 and calls[0][0] == "us_open"
    assert calls[0][1]["dry_run"] is True and calls[0][1]["now"] == WED_10ET
    assert calls[0][1]["tickers"] == list(config.strategy["universe"])
    evidence = report["evidence"]
    row = next(r for r in evidence["ordinary_strategy_candidates"] if r["ticker"] == gauge)
    assert row["sized_shares"] == next(r for r in read(paths, "candidates.json")["rows"]
                                       if r["ticker"] == gauge)["sized_shares"]
    assert "not reviewed minimum TEST_FIRE quantities" in evidence["quantity_note"]
    assert read(paths, "approved_orders.json")["tickets"]  # Ordinary dry-run evidence, not execution.
    after = snapshot_files(tmp_path)
    assert {p for p in after if before.get(p) != after[p]} == {
        paths.state / name for name in (*check.ARTIFACTS, "test_fire_report.json")}
    assert all(after[p] == content for p, content in before.items())


def test_pipeline_cancels_are_never_forwarded(tmp_path, config, monkeypatch, capsys):
    paths = runtime(tmp_path, config, monkeypatch, factory=kill_setup, run="us_open")
    before = snapshot_files(tmp_path)
    code, report = invoke(paths, capsys)
    assert code == 0 and report["eligibility"] == "blocked"
    assert read(paths, "approved_orders.json")["cancel_working_entries"] is True
    assert "sim_trade_" not in json.dumps(report)
    assert all(path.read_bytes() == content for path, content in before.items())


def test_missing_relevant_candidate_data_fails(tmp_path, config, monkeypatch, capsys):
    paths = runtime(tmp_path, config, monkeypatch, catalysts=False)
    force(monkeypatch, {config.strategy["gauge"]: {}})
    code, report = invoke(paths, capsys)
    assert code == 1 and report["status"] == "missing"
    assert any("missing: catalyst score" in reason for reason in report["missing"])


def test_default_clock_is_real_clock_not_quote_time(tmp_path, config, monkeypatch, capsys):
    paths = runtime(tmp_path, config, monkeypatch)
    current = WED_10ET + timedelta(minutes=config.strategy["data"]["max_quote_age_min"] + 1)
    calls = []

    def clock():
        calls.append(current)
        return current

    monkeypatch.setattr(dc, "utc_now", clock)
    code, report = invoke(paths, capsys, now=None)
    assert calls == [current]
    assert code == 1 and report["status"] == "missing"
    assert report["generated_at_sgt"] == dc.ts_sgt(current)
    assert set(config.strategy["universe"]) <= set(report["stale"])


@pytest.mark.parametrize("stamp", [None, "old"])
def test_missing_or_stale_quote_timestamp_fails(tmp_path, config, monkeypatch, capsys, stamp):
    paths = runtime(tmp_path, config, monkeypatch)
    snapshot = next(paths.raw.glob("snapshot_*.json"))
    doc = dc.read_json(snapshot)
    gauge = config.strategy["gauge"]
    quote = next(q for q in doc["data"]["snapshot_list"] if q["code"] == f"US.{gauge}")
    quote["update_time"] = (None if stamp is None else
                           (WED_10ET - timedelta(minutes=config.strategy["data"]["max_quote_age_min"] + 1))
                           .timestamp() * 1000)
    dc.write_json(snapshot, doc)
    before = snapshot.read_bytes()
    code, report = invoke(paths, capsys)
    assert code == 1 and report["status"] == "missing" and gauge in report["stale"]
    assert snapshot.read_bytes() == before


@pytest.mark.parametrize("name", check.ARTIFACTS)
@pytest.mark.parametrize("key,value", [("session_date", "other-session"), ("run", "us_mid"),
                                       ("dry_run", False), ("dry_run", 1), ("ts_sgt", "old")])
def test_mismatched_artifacts_rejected(tmp_path, config, monkeypatch, capsys, name, key, value):
    paths = runtime(tmp_path, config, monkeypatch)
    real = rc.cycle

    def altered(*args, **kwargs):
        code = real(*args, **kwargs)
        doc = read(paths, name)
        doc[key] = value
        dc.write_json(paths.state / name, doc)
        return code

    monkeypatch.setattr(rc, "cycle", altered)
    code, report = invoke(paths, capsys)
    assert code == 1 and report["status"] == "missing" and name in report["stale"]


def test_same_time_leftover_artifacts_are_not_fresh(tmp_path, config, monkeypatch, capsys):
    paths = runtime(tmp_path, config, monkeypatch)
    assert invoke(paths, capsys)[0] == 0
    monkeypatch.setattr(rc, "cycle", lambda *args, **kwargs: 0)
    code, report = invoke(paths, capsys)
    assert code == 1 and set(check.ARTIFACTS) <= set(report["stale"])


@pytest.mark.parametrize("failure", ["absent", "corrupt", "pipeline"])
def test_missing_pipeline_evidence_fails(tmp_path, config, monkeypatch, capsys, failure):
    paths = runtime(tmp_path, config, monkeypatch)
    real = rc.cycle

    def failed(*args, **kwargs):
        real(*args, **kwargs)
        if failure == "absent":
            (paths.state / "approved_orders.json").unlink()
        elif failure == "corrupt":
            (paths.state / "candidates.json").write_text("not-json", encoding="utf-8")
        else:
            return 1
        return 0

    monkeypatch.setattr(rc, "cycle", failed)
    code, report = invoke(paths, capsys)
    assert code == 1 and report["status"] == "missing" and report["missing"]


def set_below_both(paths, config):
    gauge = config.strategy["gauge"]
    params = signal_engine.parse_params(config.strategy, config.risk)
    series = bars(n=params.min_bars, growth=0.997,
                  end=dc.session_date(WED_10ET, config.strategy) - timedelta(days=1))
    rows = [{"date": int(b["date"].replace("-", "")), "name": f"{gauge} Name",
             "time_key": f'{b["date"]} 00:00:00', "open_price": b["open"], "high_price": b["high"],
             "low_price": b["low"], "close_price": b["close"], "volume": b["volume"]} for b in series]
    dc.write_json(paths.raw / "klines" / f"{gauge}.json",
                  {"ret_code": 0, "data": {"kline_list": rows}})


def test_below_both_uses_configured_defensive_path(tmp_path, config, monkeypatch, capsys):
    paths = runtime(tmp_path, config, monkeypatch)
    set_below_both(paths, config)
    code, report = invoke(paths, capsys)
    assert code == 0 and report["status"] == "done"
    assert report["regime"]["state"] == "below_both"
    assert report["candidate_path"] == signal_engine.below_both_rule(config.strategy)[0]


@pytest.mark.parametrize("defensive", [False, True])
@pytest.mark.parametrize("short", [False, True])
def test_relevant_bars_missing_or_short_fails(tmp_path, config, monkeypatch, capsys, defensive, short):
    paths = runtime(tmp_path, config, monkeypatch)
    ticker = config.strategy["gauge"]
    if defensive:
        set_below_both(paths, config)
        ticker = config.strategy["clusters"][signal_engine.below_both_rule(config.strategy)[0]][0]
    path = paths.raw / "klines" / f"{ticker}.json"
    if short:
        doc = dc.read_json(path)
        required = signal_engine.parse_params(config.strategy, config.risk).ma_slow
        doc["data"]["kline_list"] = doc["data"]["kline_list"][:required - 1]
        dc.write_json(path, doc)
    else:
        path.unlink()
    code, report = invoke(paths, capsys)
    assert code == 1 and report["status"] == "missing"
    assert any(ticker in reason for reason in report["missing"])


@pytest.mark.parametrize("issue", ["off_hours", "control", "guard"])
def test_completed_check_can_be_blocked(tmp_path, config, monkeypatch, capsys, issue):
    now = utc(2026, 11, 18, 13, 0) if issue == "off_hours" else WED_10ET
    kwargs = {"total_asset": 97000.0} if issue == "guard" else {}
    paths = runtime(tmp_path, config, monkeypatch, now, **kwargs)
    if issue == "control":
        (paths.state / "CONTROL.md").write_text("HALT\n", encoding="utf-8")
    code, report = invoke(paths, capsys, now)
    assert code == 0 and report["status"] == "done" and report["eligibility"] == "blocked"
    assert report["blockers"]
    if issue == "off_hours":
        assert "instruments.session: outside the regular session" in report["blockers"]
    elif issue == "control":
        assert "control_state: HALT" in report["blockers"]
    else:
        assert any("drawdown_ladder" in rule for rule in report["evidence"]["guard_rules"])


@pytest.mark.parametrize("issue", ["frozen", "closed", "no_market"])
def test_early_exit_cannot_use_old_success(tmp_path, config, monkeypatch, capsys, issue):
    now = utc(2026, 11, 21, 15, 0) if issue == "closed" else WED_10ET
    paths = runtime(tmp_path, config, monkeypatch, now)
    if issue == "frozen":
        (paths.state / "CONTROL.md").write_text("FROZEN\n", encoding="utf-8")
    elif issue == "no_market":
        next(paths.raw.glob("snapshot_*.json")).unlink()
    code, report = invoke(paths, capsys, now)
    assert code == 1 and report["status"] == "missing" and report["missing"]


def test_session_date_binding_is_used(tmp_path, config, monkeypatch, capsys):
    monkeypatch.setenv("FTSD_SESSION_DATE", "2026-11-17")
    paths = runtime(tmp_path, config, monkeypatch)
    code, report = invoke(paths, capsys)
    assert code == 0 and report["session_date"] == "2026-11-17"
    assert read(paths, "candidates.json")["session_date"] == report["session_date"]
    assert paths.raw.name == report["session_date"]
    assert report["eligibility"] == "blocked"  # Bound session is no longer open at real now.


def test_naive_now_is_missing_not_assumed_utc(tmp_path, config, monkeypatch, capsys):
    paths = runtime(tmp_path, config, monkeypatch)
    monkeypatch.setattr(rc, "cycle", lambda *a, **k: pytest.fail("invalid clock must not run"))
    code = check.main(["--now", WED_10ET.replace(tzinfo=None).isoformat()])
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["status"] == "missing"
    assert "timezone offset" in report["missing"][0]
    assert report == read(paths, "test_fire_report.json")


@pytest.mark.parametrize("namespace", ["", "offline-test-fire"])
def test_import_respects_production_and_validation_namespace(namespace):
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "FTSD_VALIDATION": namespace, "PYTHONDONTWRITEBYTECODE": "1"}
    source = ("import sys; sys.path.insert(0, sys.argv[1]); import test_fire_check as t; "
              "import json; print(json.dumps([str(t.dc.STATE_DIR), str(t.dc.DATA_DIR), "
              "str(t.dc.LOGS_DIR), str(t.dc.DASHBOARD_DIR)]))")
    result = subprocess.run([sys.executable, "-B", "-c", source, str(root / "scripts")],
                            env=env, text=True, capture_output=True, check=True)
    runtime_root = root / "data" / "validation" / namespace if namespace else root
    assert json.loads(result.stdout) == [str(runtime_root / name) for name in ("state", "data", "logs", "dashboard")]
