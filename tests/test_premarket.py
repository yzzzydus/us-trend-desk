import copy
import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import premarket  # noqa: E402
import run_lifecycle  # noqa: E402


GOOD = {"score": 1, "label": "hard", "sources": ["https://x"], "as_of": "2026-11-18T21:30:00+08:00",
        "reason": "guidance raise", "next_earnings_sessions": 12}


def test_both_prompts_cap_total_searches_without_reducing_universe(config):
    now = "2026-11-18T21:30:00+08:00"
    tickers = config.strategy["universe"][:config.strategy["catalyst_score"]["top_n"]]
    rows = [{"ticker": t, "technical_score": 4, "last_price": 100.0, "atr": 2.0}
            for t in tickers]
    scout = premarket.scout_prompt("2026-11-18", rows, "calendar note", {}, now)
    skeptic = premarket.skeptic_prompt("2026-11-18", rows, now)
    for prompt in (scout, skeptic):
        assert "at most 4 searches total per call, including calendar checks" in prompt
        assert "Skip a search when the calendar note or a prior result already answers it" in prompt
        assert "one search per ticker" not in prompt
        assert "One web search per candidate" not in prompt
    assert all(f"- {ticker}:" in scout for ticker in tickers)
    assert config.strategy["catalyst_score"]["top_n"] == 6
    example = next(line for line in scout.splitlines() if line.startswith('{"NVDA"'))
    assert isinstance(json.loads(example), dict)


def test_skeptic_receives_reusable_calendar_and_prior_sources():
    rows = [{"ticker": "AAA", "technical_score": 4, "catalyst_score": 1,
             "catalyst_reason": "verified prior result", "sources": ["https://x"]}]
    prompt = premarket.skeptic_prompt("2026-11-18", rows, GOOD["as_of"], "calendar fixture")
    assert "calendar fixture" in prompt and "https://x" in prompt
    assert "verified prior result" in prompt


@pytest.mark.parametrize("live_code, expected_code, status", [
    (0, 0, "no_candidates"),
    (7, 1, "missing"),
])
def test_non_dry_empty_plan_posts_slack(monkeypatch, live_code, expected_code, status):
    from datetime import datetime

    saved, posted, cycles = {}, [], []
    # This existing orchestration test starts after broker admission.
    monkeypatch.setattr(premarket.broker_snapshot, "require_fresh", Mock(return_value=None))
    monkeypatch.setattr(premarket.local_ops, "start_report", lambda *args: {
        "session_date": "2026-11-18", "trading_day": True, "alerts": []})
    monkeypatch.setattr(premarket.local_ops, "run_cycle", lambda run, dry_run, **kwargs:
                        (cycles.append(dry_run) or (0 if dry_run else live_code, "", None)))
    monkeypatch.setattr(premarket, "read_json", lambda *args, **kwargs: {"rows": []})
    monkeypatch.setattr(premarket.local_ops, "write_json_safe", lambda path, doc:
                        saved.update({path.name: dict(doc)}))
    monkeypatch.setattr(premarket.local_ops, "slack", lambda text:
                        (posted.append(text) or {"posted": True, "error": None}))
    monkeypatch.setattr(premarket.seat_call, "run_seat", lambda *args, **kwargs:
                        pytest.fail("no candidates must not spend cloud credits"))
    assert premarket.run(datetime.fromisoformat(GOOD["as_of"]), dry_run=False) == expected_code
    assert cycles == [True, False]
    assert len(posted) == 1 and status in posted[0]
    assert saved["plan.json"]["status"] == status
    assert saved["plan.json"]["slack"]["posted"] is True
    if live_code:
        alert = f"live pre_market failed (exit {live_code}); see logs/runs"
        assert alert in saved["plan.json"]["alerts"]
        assert f"WARN {alert}" in posted[0]


def test_valid_catalyst_is_normalized():
    scores, rejects = premarket.catalyst_scores({"NVDA": GOOD}, ["NVDA"])
    assert rejects == []
    assert scores["NVDA"]["label"] == "HARD"
    assert scores["NVDA"]["next_earnings_sessions"] == 12


def test_zero_score_needs_no_label_or_source():
    scores, rejects = premarket.catalyst_scores({"SPY": {"score": 0, "reason": "nothing"}}, ["SPY"])
    assert rejects == [] and scores["SPY"]["label"] is None and scores["SPY"]["sources"] == []


def test_nonzero_without_source_is_rejected():
    bad = {k: v for k, v in GOOD.items() if k != "sources"}
    scores, rejects = premarket.catalyst_scores({"NVDA": bad}, ["NVDA"])
    assert scores == {} and rejects[0]["ticker"] == "NVDA"


def test_bad_score_and_missing_entry_are_rejected():
    scores, rejects = premarket.catalyst_scores({"NVDA": {**GOOD, "score": 3}, "AMD": "nope"}, ["NVDA", "AMD"])
    assert scores == {} and {r["ticker"] for r in rejects} == {"NVDA", "AMD"}


def test_event_flag_maps_to_earnings_sessions():
    entry = {k: v for k, v in GOOD.items() if k != "next_earnings_sessions"}
    scores, _ = premarket.catalyst_scores({**{"NVDA": {**entry, "event_within_3_sessions": True}}}, ["NVDA"])
    assert scores["NVDA"]["next_earnings_sessions"] == 0
    scores, _ = premarket.catalyst_scores({**{"NVDA": {**entry, "event_within_3_sessions": False}}}, ["NVDA"])
    assert scores["NVDA"]["next_earnings_sessions"] is None


def test_clean_votes_keeps_only_valid_votes():
    votes = premarket.clean_votes({"NVDA": {"vote": "buy", "reason": "ok", "sources": ["u"]},
                                   "AMD": {"vote": "MAYBE"}}, ["NVDA", "AMD"],
                                  "2026-11-18T21:40:00+08:00")
    assert votes == {"NVDA": {"vote": "BUY", "reason": "ok", "sources": ["u"],
                              "reviewed_at": "2026-11-18T21:40:00+08:00"}}


def test_slack_text_carries_status_and_alerts():
    text = premarket.slack_text({"session_date": "2026-11-18", "status": "planned",
                                 "candidates": [{"ticker": "NVDA", "technical_score": 5,
                                                 "catalyst_score": 1, "catalyst_label": "HARD",
                                                 "skeptic_vote": "BUY"}],
                                 "cloud": {"scout": {"credits": 3.2}, "skeptic": {"credits": 1.1}},
                                 "cloud_total_credits": 4.3, "alerts": ["late start"]})
    assert "pre_market 2026-11-18" in text and "NVDA" in text
    assert "total 4.3" in text and "WARN late start" in text


def test_cloud_rehearsal_calls_seats_without_the_live_cycle(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    rows = [{"ticker": "AAA", "technical_score": 5, "last_price": 10.0, "atr": 0.5,
             "rule_fired": "missing: catalyst score"},
            {"ticker": "BBB", "technical_score": 4, "last_price": 20.0, "atr": 1.0,
             "rule_fired": "missing: catalyst score"},
            {"ticker": "CCC", "technical_score": 1, "last_price": 30.0, "atr": 1.0,
             "rule_fired": "missing: catalyst score"}]
    candidates = {"rows": rows + [{"ticker": "DDD", "technical_score": 5, "rule_fired": "other"}]}
    calls, saved = [], {}

    # This existing orchestration test starts after broker admission.
    monkeypatch.setattr(premarket.broker_snapshot, "require_fresh", Mock(return_value=None))
    monkeypatch.setattr(premarket.local_ops, "start_report", lambda run, now, config: {
        "run": run, "session_date": "2026-11-18", "trading_day": True, "alerts": []})
    monkeypatch.setattr(premarket.local_ops, "run_cycle",
                        lambda run, dry_run, now=None, session_day=None: (calls.append(dry_run) or (0, "", None)))
    monkeypatch.setattr(premarket.local_ops, "write_json_safe", lambda path, doc: saved.setdefault(path.name, doc))
    monkeypatch.setattr(premarket.local_ops, "slack", lambda text: pytest.fail("no Slack in a rehearsal"))
    monkeypatch.setattr(premarket, "read_json",
                        lambda path, default=None: candidates if path.name == "candidates.json" else default)

    def seat(seat_name, prompt, **kwargs):
        doc = {"AAA": {**GOOD}, "BBB": {**GOOD}} if seat_name == "scout" else {
            "AAA": {"vote": "BUY", "reason": "clean", "sources": ["https://y"]}}
        return {"text": json.dumps(doc), "credits": 1.5, "session_id": "sess", "status": "idle",
                "alert": False}

    monkeypatch.setattr(premarket.seat_call, "run_seat", seat)
    code = premarket.run(datetime(2026, 11, 18, 14, 20, tzinfo=ZoneInfo("Asia/Singapore")),
                         dry_run=True, cloud=True)

    assert code == 0
    assert calls == [True]
    plan = saved["plan.json"]
    assert plan["status"] == "dry_run_cloud" and plan["cloud_total_credits"] == 3.0
    assert [c["ticker"] for c in plan["candidates"]] == ["AAA", "BBB"]
    assert plan["candidates"][0]["skeptic_vote"] == "BUY"
    assert set(saved["skeptic.json"]["votes"]) == {"AAA"}
    assert saved["catalysts.json"]["scores"]["AAA"]["score"] == 1


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("failure", ["seat_error", "invalid_reply"])
def test_skeptic_failure_persists_missing_and_evidence(monkeypatch, tmp_path, config, dry_run, failure):
    from datetime import datetime

    ticker = config.strategy["universe"][0]
    row = {"ticker": ticker, "technical_score": config.strategy["entry"]["min_technical_score"],
           "rule_fired": "missing: catalyst score", "action": "CANDIDATE",
           "catalyst_score": GOOD["score"], "catalyst_label": "HARD"}
    cycles, seats, posted = [], [], []
    scout = {"text": json.dumps({ticker: GOOD}), "session_id": "scout-fixture", "credits": 1.5,
             "status": "idle", "alert": False}
    skeptic = {"text": "not JSON", "session_id": "skeptic-fixture", "credits": 2.0,
               "status": "idle", "alert": False}
    monkeypatch.setattr(premarket, "STATE_DIR", tmp_path)
    # This existing orchestration test starts after broker admission.
    monkeypatch.setattr(premarket.broker_snapshot, "require_fresh", Mock(return_value=None))
    monkeypatch.setattr(premarket.local_ops, "start_report", lambda *args: {
        "session_date": "2026-11-18", "trading_day": True, "alerts": []})
    monkeypatch.setattr(premarket.local_ops, "run_cycle", lambda run, dry_run, **kwargs:
                        (cycles.append(dry_run) or (0, "", None)))
    monkeypatch.setattr(premarket, "read_json", lambda path, default=None:
                        {"rows": [row]} if path.name == "candidates.json" else default)
    monkeypatch.setattr(premarket.local_ops, "slack", lambda text:
                        (posted.append(text) or {"posted": True, "error": None}))
    # Existing votes must not remain usable when this skeptic call fails.
    (tmp_path / "skeptic.json").write_text(json.dumps({"votes": {ticker: {"vote": "BUY"}}}))

    def seat(name, *args, **kwargs):
        seats.append(name)
        if name == "scout":
            return scout
        assert name == "skeptic"
        if failure == "seat_error":
            raise premarket.seat_call.SeatError("skeptic unavailable")
        return skeptic

    monkeypatch.setattr(premarket.seat_call, "run_seat", seat)
    code = premarket.run(datetime.fromisoformat(GOOD["as_of"]), dry_run=dry_run, cloud=dry_run)

    assert code == 1
    assert cycles == ([True] if dry_run else [True, False])
    assert seats == ["scout", "skeptic"]  # No retries after either seat started.
    plan = json.loads((tmp_path / "plan.json").read_text())
    assert plan["status"] == "missing"
    assert any(alert.startswith("skeptic:") for alert in plan["alerts"])
    keys = ("session_id", "credits", "status", "alert")
    assert plan["cloud"]["scout"] == {k: scout[k] for k in keys}
    assert plan["candidates"][0]["catalyst_score"] == GOOD["score"]
    assert plan["candidates"][0]["skeptic_vote"] is None
    catalysts = json.loads((tmp_path / "catalysts.json").read_text())
    assert catalysts["scores"][ticker] == {**GOOD, "label": "HARD"}
    assert json.loads((tmp_path / "skeptic.json").read_text())["votes"] == {}
    if failure == "invalid_reply":
        assert plan["cloud"]["skeptic"] == {k: skeptic[k] for k in keys}
        assert plan["cloud_total_credits"] == round(scout["credits"] + skeptic["credits"], 4)
    else:
        assert plan["cloud"]["skeptic"] == {}
        assert plan["cloud_total_credits"] is None
    if dry_run:
        assert posted == []
    else:
        assert len(posted) == 1 and "missing" in posted[0] and "WARN skeptic:" in posted[0]
        assert plan["slack"]["posted"] is True


@pytest.fixture
def preflight(tmp_path, monkeypatch, config):
    """Real broker preflight and disk writes; all process/network boundaries are inert."""
    config = copy.deepcopy(config)
    now = datetime.fromisoformat(GOOD["as_of"])
    observed = now - timedelta(seconds=1)
    equity = config.strategy["accounts"]["starting_equity_usd"]
    capture = {
        "run_key": "2026-11-18:pre_market", "fetched_at": observed.isoformat(),
        "account": {"account_id": config.account_id,
                    "account_title": "Moomoo x Qoder AI Paper Trading Agent Challenge",
                    "account_type": 2, "market_id": 100},
        "cash_query": {"acc_id": config.account_id},
        "positions_query": {"acc_id": config.account_id, "market": 100},
        "cash": {"ret_code": 0, "data": {"balance": str(equity), "total_asset": str(equity)}},
        "positions": {"ret_code": 0, "data": {"positions": []}},
    }
    stamp = observed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    common = {"acc_id": config.account_id, "run_key": capture["run_key"], "fetched_at": stamp}
    pair = ({**common, "total_asset": float(equity), "cash": float(equity)},
            {**common, "positions": {}})
    for name, doc in zip(("broker_cash.json", "broker_positions.json", "broker_refresh.json"),
                         (*pair, capture)):
        (tmp_path / name).write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.delenv("FTSD_SESSION_DATE", raising=False)
    monkeypatch.setattr(premarket, "ROOT", tmp_path)
    monkeypatch.setattr(premarket, "STATE_DIR", tmp_path)
    monkeypatch.setattr(premarket, "SCOUT_OUT", tmp_path / "cloud" / "scout.json")
    monkeypatch.setattr(premarket, "SKEPTIC_OUT", tmp_path / "cloud" / "skeptic.json")
    monkeypatch.setattr(premarket, "load_config", lambda: config)
    monkeypatch.setattr(premarket.local_ops, "start_report", Mock(return_value={
        "session_date": "2026-11-18", "trading_day": True, "alerts": []}))
    cycle = Mock(side_effect=AssertionError("broker failure must not start a cycle"))
    seat = Mock(side_effect=AssertionError("broker failure must not call cloud seats"))
    slack = Mock(return_value={"posted": True, "error": None})
    monkeypatch.setattr(premarket.local_ops, "run_cycle", cycle)
    monkeypatch.setattr(premarket.seat_call, "run_seat", seat)
    monkeypatch.setattr(premarket.local_ops, "slack", slack)
    return SimpleNamespace(state=tmp_path, now=now, observed=observed, config=config,
                           capture=capture, pair=pair, cycle=cycle, seat=seat, slack=slack)


PREFLIGHT_FAILURES = [
    ("missing-capture", "broker_refresh.json"),
    ("invalid-json", "broker refresh required before validation"),
    ("wrong-run", "missing capture"),
    ("wrong-account", "not the competition account"),
    ("wrong-query", "query arguments"),
    ("failed-query", "query failed"),
    ("false-empty", "missing explicit position list"),
    ("missing-time", "missing observation time"),
    ("naive-time", "needs a timezone"),
    ("future", "stale or future"),
    ("stale", "stale or future"),
    ("missing-cash", "broker_cash.json"),
    ("missing-positions", "broker_positions.json"),
    ("stale-cash", "broker_cash.json does not match current capture"),
    ("stale-positions", "broker_positions.json does not match current capture"),
    ("before-admission", "predates this run's admission"),
]


@pytest.mark.parametrize("dry_run,cloud", [(False, False), (True, False), (True, True)],
                         ids=["live-mode-offline", "dry-run", "cloud-rehearsal-offline"])
@pytest.mark.parametrize("fault,error", PREFLIGHT_FAILURES, ids=[row[0] for row in PREFLIGHT_FAILURES])
def test_real_preflight_failure_saves_missing_and_exits_before_cycle_or_cloud(preflight, capsys, dry_run, cloud, fault, error):
    state, capture = preflight.state, preflight.capture
    refresh = state / "broker_refresh.json"
    mode = "dry" if dry_run else "live"
    admission = preflight.now if fault == "before-admission" else preflight.observed
    record = run_lifecycle.begin(state / "run_records", "pre_market", preflight.now.date(), mode, admission)
    assert record["status"] == "admitted"
    if fault == "missing-capture":
        refresh.unlink()
    elif fault == "invalid-json":
        refresh.write_text("{", encoding="utf-8")
    elif fault in ("missing-cash", "missing-positions"):
        (state / ("broker_cash.json" if fault == "missing-cash" else "broker_positions.json")).unlink()
    elif fault in ("stale-cash", "stale-positions"):
        index = 0 if fault == "stale-cash" else 1
        preflight.pair[index]["run_key"] = "2026-11-17:pre_market"
        name = "broker_cash.json" if index == 0 else "broker_positions.json"
        (state / name).write_text(json.dumps(preflight.pair[index]), encoding="utf-8")
    else:
        if fault == "wrong-run":
            capture["run_key"] = "2026-11-18:us_open"
        elif fault == "wrong-account":
            capture["account"]["account_id"] = "wrong-account"
        elif fault == "wrong-query":
            capture["positions_query"].pop("market")
        elif fault == "failed-query":
            capture["positions"]["ret_code"] = -1
        elif fault == "false-empty":
            capture["positions"]["data"] = {}
        elif fault == "missing-time":
            capture.pop("fetched_at")
        elif fault == "naive-time":
            capture["fetched_at"] = preflight.observed.replace(tzinfo=None).isoformat()
        elif fault == "future":
            capture["fetched_at"] = (preflight.now + timedelta(seconds=1)).isoformat()
        elif fault == "stale":
            capture["fetched_at"] = (preflight.now - timedelta(
                minutes=preflight.config.strategy["data"]["max_quote_age_min"], seconds=1)).isoformat()
        refresh.write_text(json.dumps(capture), encoding="utf-8")
    before = {path: path.read_bytes() for path in state.rglob("*") if path.is_file()}
    argv = ["--now", preflight.now.isoformat()]
    if dry_run:
        argv.append("--dry-run")
    if cloud:
        argv.append("--cloud")

    assert premarket.main(argv) == 1

    preflight.cycle.assert_not_called()
    preflight.seat.assert_not_called()
    plan = json.loads((state / "plan.json").read_text(encoding="utf-8"))
    printed = json.loads(capsys.readouterr().out)
    assert plan["status"] == printed["status"] == "missing"
    assert any(alert.startswith("missing:") and error in alert for alert in plan["alerts"])
    assert printed["alerts"] == plan["alerts"]
    assert plan["candidates"] == []
    assert plan["cloud"] == {"scout": {}, "skeptic": {}}
    assert plan["cloud_total_credits"] is None
    assert {path: path.read_bytes() for path in state.rglob("*")
            if path.is_file() and path.name != "plan.json"} == before
    if dry_run:
        preflight.slack.assert_not_called()
    else:
        preflight.slack.assert_called_once()
        assert error in preflight.slack.call_args.args[0]


@pytest.mark.parametrize("dry_run", [False, True], ids=["live-mode-offline", "dry-run"])
def test_real_preflight_accepts_fresh_pair_before_preview(preflight, dry_run, capsys):
    mode = "dry" if dry_run else "live"
    record = run_lifecycle.begin(preflight.state / "run_records", "pre_market", preflight.now.date(), mode,
                                 preflight.observed)
    assert record["status"] == "admitted"
    preflight.cycle.side_effect = None
    preflight.cycle.return_value = (0, "offline preview", None)
    argv = ["--now", preflight.now.isoformat()] + (["--dry-run"] if dry_run else [])

    assert premarket.main(argv) == 0

    expected_calls = [True] if dry_run else [True, False]
    assert [call.kwargs["dry_run"] for call in preflight.cycle.call_args_list] == expected_calls
    for call in preflight.cycle.call_args_list:
        assert call.args == ("pre_market",)
        assert call.kwargs["now"] == preflight.now
        assert call.kwargs["session_day"] == "2026-11-18"
    preflight.seat.assert_not_called()
    plan = json.loads((preflight.state / "plan.json").read_text(encoding="utf-8"))
    assert plan["status"] == ("dry_run" if dry_run else "no_candidates")
    assert json.loads(capsys.readouterr().out)["status"] == plan["status"]


def execute_mocked_research(monkeypatch, state, now, config, day):
    import automation_run
    import desk_common

    events = []
    ticker = config.strategy["gauge"]
    row = {"ticker": ticker, "technical_score": config.strategy["entry"]["min_technical_score"],
           "rule_fired": "missing: catalyst score", "action": "CANDIDATE", "catalyst_score": 0}
    check = premarket.broker_snapshot.require_fresh

    def freshness(*args):
        events.append("snapshot_check")
        return check(*args)

    def cycle(*args, **kwargs):
        events.append("mock_market_cycle")
        premarket.local_ops.write_json_safe(state / "candidates.json", {"rows": [row]})
        return 0, "mocked market screen; not market evidence", None

    def seat(name, *args, **kwargs):
        events.append(f"mock_{name}")
        assert name in ("scout", "skeptic")
        doc = {ticker: {"score": 0, "reason": "mocked rehearsal"}} if name == "scout" else {
            ticker: {"vote": "WAIT", "reason": "mocked rehearsal", "sources": []}}
        return {"text": json.dumps(doc), "session_id": f"mock-{name}", "credits": 0,
                "status": "idle", "alert": False}

    def worker(command, **kwargs):
        assert Path(command[1]).name == "premarket.py"
        output = io.StringIO()
        with redirect_stdout(output):
            code = premarket.main(command[2:])
        return subprocess.CompletedProcess(command, code, output.getvalue(), "")

    monkeypatch.setenv("FTSD_SESSION_DATE", day)
    monkeypatch.setattr(desk_common, "STATE_DIR", state)
    monkeypatch.setattr(desk_common, "RUNTIME_ROOT", state)
    monkeypatch.setattr(desk_common, "LOGS_DIR", state / "logs")
    monkeypatch.setattr(desk_common, "DATA_DIR", state / "data")
    monkeypatch.setattr(desk_common, "VALIDATION", "snapshot-rehearsal")
    monkeypatch.setattr(desk_common, "utc_now", lambda: now)
    monkeypatch.setattr(premarket, "STATE_DIR", state)
    monkeypatch.setattr(premarket, "SCOUT_OUT", state / "cloud" / "scout.json")
    monkeypatch.setattr(premarket, "SKEPTIC_OUT", state / "cloud" / "skeptic.json")
    monkeypatch.setattr(premarket.local_ops, "start_report", Mock(return_value={
        "run": "pre_market", "session_date": day, "trading_day": True, "alerts": []}))
    monkeypatch.setattr(premarket.broker_snapshot, "require_fresh", freshness)
    monkeypatch.setattr(premarket.local_ops, "run_cycle", cycle)
    monkeypatch.setattr(premarket.seat_call, "run_seat", seat)
    monkeypatch.setattr(premarket.local_ops, "slack", Mock(return_value={"posted": False, "mocked": True}))
    monkeypatch.setattr(automation_run.subprocess, "run", worker)
    output = io.StringIO()
    with redirect_stdout(output):
        code = automation_run.main(["execute", "--run", "pre_market", "--mode", "live",
                                    "--session-date", day])
    return code, json.loads(output.getvalue()), events


@pytest.mark.parametrize("fault", ["fresh", "stale", "before-admission"])
def test_capture_to_worker_result_and_one_failure_alert(preflight, monkeypatch, fault):
    import automation_run

    state, capture, now = preflight.state, preflight.capture, preflight.now
    day = capture["run_key"].split(":")[0]
    identity = {"run": "pre_market", "mode": "live", "session_date": day}
    admitted = now if fault == "before-admission" else preflight.observed
    assert run_lifecycle.begin(state / "run_records", "pre_market", now.date(), "live", admitted)[
        "status"] == "admitted"
    raw = state / "capture.json"
    raw.write_text(json.dumps(capture), encoding="utf-8")
    monkeypatch.setattr(premarket.broker_snapshot, "STATE_DIR", state)
    assert premarket.broker_snapshot.main([
        "--run", "pre_market", "--capture", str(raw), "--now", now.isoformat()]) == 0
    original_capture = raw.read_bytes()
    if fault == "stale":
        altered = copy.deepcopy(capture)
        altered["fetched_at"] = (now - timedelta(
            minutes=preflight.config.strategy["data"]["max_quote_age_min"], seconds=1)).isoformat()
        (state / "broker_refresh.json").write_text(json.dumps(altered), encoding="utf-8")

    code, result, events = execute_mocked_research(monkeypatch, state, now, preflight.config, day)
    record_dir = state / "run_records" / day / "pre_market" / "live"
    saved = json.loads((record_dir / "result.json").read_text(encoding="utf-8"))
    assert raw.read_bytes() == original_capture
    assert saved["exit_code"] == code
    if fault == "fresh":
        assert code == 0 and saved["status"] == result["status"] == "done"
        assert events == ["snapshot_check", "mock_market_cycle", "mock_scout",
                          "mock_market_cycle", "mock_skeptic"]
        run_lifecycle.complete(state / "run_records", "pre_market", now.date(), "live", now, saved)
    else:
        assert code == 1 and saved["status"] == "failed"
        assert events == ["snapshot_check"]
        expected = "stale or future" if fault == "stale" else "predates this run's admission"
        assert expected in saved["error"]
        assert not (record_dir / "completed.json").exists()

    post = Mock(return_value={"posted": True, "error": None})
    monkeypatch.setattr(premarket.local_ops, "slack", post)
    checked = automation_run.check_result(record_dir, identity, "US Trend Desk [TEST]")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in state.rglob("*") if p.is_file()}
    repeated = automation_run.check_result(record_dir, identity, "US Trend Desk [TEST]")
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in state.rglob("*") if p.is_file()}
    if fault == "fresh":
        assert checked["status"] == repeated["status"] == "succeeded"
        post.assert_not_called()
    else:
        assert checked["status"] == "failed" and checked["slack"]["posted"] is True
        assert repeated["alert"] == "already_attempted"
        post.assert_called_once()
        text = post.call_args.args[0]
        assert "\n" not in text and f"key={day}:pre_market:live" in text and saved["error"] in text
        assert json.loads((record_dir / "result.json").read_text(encoding="utf-8")) == saved
