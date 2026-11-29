import copy
import inspect
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import confirmed, position, write_raw, write_skeptic, write_state

import order_executor as oe
import risk_guard as rg
import run_cycle as rc
import trade_journal as tj
from desk_common import session_bounds, session_date
from signal_engine import COMPONENTS

WED_10ET = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def setup(tmp_path, config, now, ledger=None, catalysts=True, quote_stamp=None, broker=None, run="us_open",
          prev_close=100000.0, total_asset=100000.0):
    session = session_date(now, config.strategy)
    paths = rc.Paths(state=tmp_path / "state", logs=tmp_path / "logs", raw=tmp_path / "raw",
                     dashboard=tmp_path / "dash")
    write_raw(paths.raw, config, quote_stamp or now, session)
    write_state(paths.state, ledger=ledger, catalysts_date=session.isoformat() if catalysts else None, config=config)
    if prev_close is not None:
        tj.append_equity({"ts_sgt": now.isoformat(), "session_date": (session - timedelta(days=1)).isoformat(),
                          "run": "us_close", "equity": prev_close, "cash": prev_close, "source": "broker",
                          "peak_equity": prev_close, "dd_pct": 0.0, "risk_multiplier": 1.0,
                          "control_state": "RUN"}, paths.logs)
    if broker != "missing":
        if broker is None:
            broker = {p["ticker"]: p["shares"] for p in (ledger or {}).get("positions", [])}
        acc = config.account_id
        key = f"{session.isoformat()}:{run}"
        fetched = now.astimezone(timezone.utc).isoformat()
        (paths.state / "broker_positions.json").write_text(json.dumps(
            {"acc_id": acc, "positions": broker, "run_key": key, "fetched_at": fetched}))
        (paths.state / "broker_cash.json").write_text(json.dumps(
            {"acc_id": acc, "total_asset": total_asset, "cash": 99000.0, "run_key": key, "fetched_at": fetched}))
    return paths


def go(run, paths, config, now, dry=True):
    lines = []
    code = rc.cycle(run, dry_run=dry, config=config, now=now, tickers=list(config.strategy["universe"]),
                    paths=paths, log=lines.append)
    return code, "\n".join(lines)


def force(monkeypatch, overrides):
    """Make chosen tickers score 5 (optionally overriding other signal fields)."""
    real = rc.score_all

    def fake(bars, tickers, params):
        out = real(bars, tickers, params)
        for t, kw in overrides.items():
            out[t] = {**out[t], "score": 5, "components": {c: 1 for c in COMPONENTS}, **kw}
        return out
    monkeypatch.setattr(rc, "score_all", fake)


def read(paths, name):
    return json.loads((paths.state / name).read_text())


def snapshot_files(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def held_ledger(ticker="XLE", shares=10):
    return {"positions": [position(ticker, shares=shares, entry_date="2026-11-20")], "peak_equity": 100000,
            "risk_multiplier": 1.0}


def kill_setup(tmp_path, config, now, run):
    """A held position, one unfilled pending entry and a broker mark 7% below the peak."""
    session = session_date(now, config.strategy)
    paths = rc.Paths(state=tmp_path / "state", logs=tmp_path / "logs", raw=tmp_path / "raw",
                     dashboard=tmp_path / "dash")
    write_raw(paths.raw, config, now, session)
    ledger = held_ledger()
    ledger["pending_orders"] = [{
        "approval_id": "PEND-NVDA", "ticker": "NVDA", "side": "BUY", "intent": "ENTER", "shares": 10,
        "limit_price": 100.0, "atr": 2.5, "stop_atr_multiple": 2.0, "session_date": "2026-11-17",
        "run": "us_open"}]
    write_state(paths.state, ledger=ledger, catalysts_date=session.isoformat(), config=config)
    (paths.state / "order_reports.json").write_text(json.dumps({"reports": {"PEND-NVDA": {
        "order_id": "sim-pending-nvda", "status": "SUBMITTED", "filled_qty": 0,
        "avg_fill_price": None}}}))
    write_broker(paths, config, now, run)
    return paths


def write_broker(paths, config, now, run, total_asset=93000.0, positions=None):
    key = f"{session_date(now, config.strategy).isoformat()}:{run}"
    fetched = now.astimezone(timezone.utc).isoformat()
    (paths.state / "broker_positions.json").write_text(json.dumps(
        {"acc_id": config.account_id, "positions": {"XLE": 10} if positions is None else positions,
         "run_key": key, "fetched_at": fetched}))
    (paths.state / "broker_cash.json").write_text(json.dumps(
        {"acc_id": config.account_id, "total_asset": total_asset, "cash": 90000.0, "run_key": key,
         "fetched_at": fetched}))


# --- calendar.window ------------------------------------------------------------------------

@pytest.mark.parametrize("now", [utc(2026, 11, 30, 15, 0), utc(2026, 11, 16, 15, 0)])
def test_window_live_outside_does_nothing(tmp_path, config, now):
    paths = setup(tmp_path, config, now)
    before = snapshot_files(tmp_path)
    code, out = go("us_open", paths, config, now, dry=False)
    assert code == 0 and "calendar.window" in out
    assert snapshot_files(tmp_path) == before


@pytest.mark.parametrize("day,run,warn", [(23, "us_open", False), (24, "us_open", True),
                                        (25, "us_open", True), (24, "us_mid", False)])
def test_participation_warning_only_on_configured_runs(tmp_path, config, day, run, warn):
    now = utc(2026, 11, day, 15, 0)
    paths = setup(tmp_path, config, now, run=run)
    tj.append_fills([{"session_date": "2026-11-18", "ticker": "SPY", "side": "BUY",
                      "filled_qty": 1, "trade_id": "TEST-SPY", "test_fire": True}], paths.logs)
    code, out = go(run, paths, config, now)
    assert code == 0 and ("WARN PARTICIPATION" in out) is warn
    data = read(paths, "candidates.json")["participation"]
    assert data["count"] == 0 and data["test_trade_count"] == 1


def test_participation_warning_never_alters_orders(tmp_path, config, monkeypatch):
    now = utc(2026, 11, 24, 15, 0)
    paths = setup(tmp_path, config, now)
    force(monkeypatch, {"XLE": {}})
    write_skeptic(paths.state, "2026-11-24", {"XLE": {"vote": "BUY"}})
    code, out = go("us_open", paths, config, now)
    before = read(paths, "approved_orders.json")
    assert code == 0 and "WARN PARTICIPATION" in out and before["tickets"]
    tj.append_fills([{"session_date": "2026-11-18", "ticker": ticker, "side": "BUY", "filled_qty": 1}
                     for ticker in ("SPY", "XLE", "XLF")], paths.logs)
    code, out = go("us_open", paths, config, now)
    assert code == 0 and "WARN PARTICIPATION" not in out
    assert read(paths, "approved_orders.json") == before


def test_outlook_is_first_line_and_never_alters_verdicts(tmp_path, config, monkeypatch):
    paths = setup(tmp_path, config, WED_10ET, run="pre_market")
    force(monkeypatch, {"XLE": {}})
    calendar = {"session_date": "2026-11-18", "ret_code": 0, "data": [], "pagination": {"has_more": False}}
    (paths.raw / "economic_calendar.json").write_text(json.dumps(calendar))
    code, out = go("pre_market", paths, config, WED_10ET)
    assert code == 0 and out.startswith("Market outlook: Bullish")
    before = read(paths, "approved_orders.json")
    assert before["tickets"] == [] and before["orders_allowed"] is False
    assert read(paths, "candidates.json")["market_outlook"]["label"] == "Bullish"
    calendar["data"] = [{"event_time": utc(2026, 11, 18, 19, 0).timestamp(),
                         "event_text": "Synthetic event", "country": "United States", "star": 3}]
    (paths.raw / "economic_calendar.json").write_text(json.dumps(calendar))
    code, out = go("pre_market", paths, config, WED_10ET)
    assert code == 0 and out.startswith("Market outlook: Neutral")
    assert read(paths, "approved_orders.json") == before
    (paths.raw / "economic_calendar.json").unlink()
    code, out = go("pre_market", paths, config, WED_10ET)
    assert code == 0 and out.startswith("Market outlook: missing")
    assert read(paths, "approved_orders.json") == before


def test_test_fire_exit_ticket_keeps_marker(tmp_path, config):
    now = utc(2026, 11, 27, 15, 0)
    ledger = held_ledger("SPY", shares=1)
    ledger["positions"][0]["test_fire"] = True
    paths = setup(tmp_path, config, now, ledger=ledger)
    code, out = go("us_open", paths, config, now)
    assert code == 0
    tickets = read(paths, "approved_orders.json")["tickets"]
    spy_exit = next(t for t in tickets if t["ticker"] == "SPY")
    assert spy_exit["test_fire"] is True
    assert spy_exit["ticket"]["args"]["text"].startswith("TEST_FIRE ")
    assert spy_exit["shares"] == 1 and spy_exit["side"] == "SELL"


def test_daily_report_contains_participation(tmp_path, config):
    paths = setup(tmp_path, config, WED_10ET, run="daily_review")
    tj.append_fills([{"session_date": "2026-11-18", "ticker": "XLE", "filled_qty": 1}], paths.logs)
    code, out = go("daily_review", paths, config, WED_10ET, dry=False)
    assert code == 0 and "Participation: 1/3" in out
    report = json.loads((paths.dashboard / "data.json").read_text())
    assert report["participation"]["count"] == 1


@pytest.mark.parametrize("day,duplicate", [(26, False), (30, False), (18, True)])
def test_aborted_pre_market_does_not_fetch_outlook(tmp_path, config, monkeypatch, day, duplicate):
    now = utc(2026, 11, day, 15, 0)
    paths = setup(tmp_path, config, now, run="pre_market")
    if duplicate:
        (paths.state / "runs.json").write_text(json.dumps([{"key": f"2026-11-{day}:pre_market"}]))
    monkeypatch.setattr(rc, "ingest", lambda *args: pytest.fail("aborted run must not ingest outlook"))
    code, out = go("pre_market", paths, config, now, dry=False)
    assert code == 0 and not (paths.state / "candidates.json").exists()


def test_window_dry_run_continues(tmp_path, config):
    now = utc(2026, 11, 30, 15, 0)
    paths = setup(tmp_path, config, now)
    code, out = go("us_open", paths, config, now)
    assert code == 0 and "WARN calendar.window" in out
    assert read(paths, "candidates.json")["calendar"]["in_window"] is False


# --- calendar.us_closed and weekends --------------------------------------------------------

@pytest.mark.parametrize("now", [utc(2026, 11, 26, 15, 0), utc(2026, 11, 21, 15, 0)])
def test_market_closed_exits_early(tmp_path, config, now):
    paths = setup(tmp_path, config, now)
    code, out = go("us_open", paths, config, now, dry=False)
    assert code == 0 and "calendar.us_closed" in out
    assert not (paths.state / "candidates.json").exists()
    assert read(paths, "runs.json") == []


# --- calendar.probation ---------------------------------------------------------------------

def test_probation_halves_risk_multiplier(tmp_path, config, monkeypatch):
    probation_day = config.strategy["calendar"]["probation"]["date"]
    assert probation_day == date(2026, 11, 19)
    now = datetime.combine(probation_day, WED_10ET.timetz())
    force(monkeypatch, {"XLE": {}})
    paths = setup(tmp_path, config, now)
    write_skeptic(paths.state, probation_day.isoformat(), {"XLE": {"vote": "BUY"}})
    assert go("us_open", paths, config, now)[0] == 0
    a = read(paths, "candidates.json")["assessment"]
    assert a["risk_multiplier"] == config.strategy["calendar"]["probation"]["risk_multiplier"]
    assert "calendar.probation" in a["rules_fired"]
    row = next(r for r in read(paths, "candidates.json")["rows"] if r["ticker"] == "XLE")
    assert row["sized_shares"] == rg.size_entry(100000.0, row["atr"], a["risk_multiplier"], 1.0,
                                                a["stop_atr_multiple"], config)


@pytest.mark.parametrize("offset", [-2, -1, 1])
def test_no_probation_outside_configured_day(tmp_path, config, offset):
    day = config.strategy["calendar"]["probation"]["date"] + timedelta(days=offset)
    now = datetime.combine(day, WED_10ET.timetz())
    paths = setup(tmp_path, config, now)
    go("us_open", paths, config, now)
    a = read(paths, "candidates.json")["assessment"]
    assert a["risk_multiplier"] == 1.0 and "calendar.probation" not in a["rules_fired"]


# --- calendar.event_blocks ------------------------------------------------------------------

def test_event_block_skips_cluster(tmp_path, config, monkeypatch):
    now = utc(2026, 11, 17, 15, 0)
    force(monkeypatch, {"NVDA": {}, "XLE": {}})
    paths = setup(tmp_path, config, now)
    write_skeptic(paths.state, "2026-11-17", {"XLE": {"vote": "BUY"}})
    go("us_open", paths, config, now)
    rows = {r["ticker"]: r for r in read(paths, "candidates.json")["rows"]}
    assert (rows["NVDA"]["action"], rows["NVDA"]["rule_fired"]) == ("SKIP", "calendar.event_blocks")
    assert rows["XLE"]["action"] == "CANDIDATE"


def test_event_block_only_on_its_date(tmp_path, config, monkeypatch):
    force(monkeypatch, {"NVDA": {}})
    paths = setup(tmp_path, config, WED_10ET)
    write_skeptic(paths.state, "2026-11-18", {"NVDA": {"vote": "BUY"}})
    go("us_open", paths, config, WED_10ET)
    rows = {r["ticker"]: r for r in read(paths, "candidates.json")["rows"]}
    assert rows["NVDA"]["action"] == "CANDIDATE"


# --- calendar.flatten_all -------------------------------------------------------------------

def test_flatten_day_exits_everything_and_blocks_entries(tmp_path, config, monkeypatch):
    now = utc(2026, 11, 27, 15, 0)
    force(monkeypatch, {"NVDA": {}})
    paths = setup(tmp_path, config, now, ledger=held_ledger())
    write_skeptic(paths.state, "2026-11-27", {"NVDA": {"vote": "BUY"}})
    assert go("us_open", paths, config, now)[0] == 0
    cand = read(paths, "candidates.json")
    assert [(e["ticker"], e["exit_type"]) for e in cand["exits"]] == [("XLE", "flatten_all")]
    verdicts = {(v["ticker"], v["side"]): v for v in read(paths, "approved_orders.json")["verdicts"]}
    assert verdicts[("XLE", "SELL")]["decision"] == "APPROVE"
    assert verdicts[("NVDA", "BUY")]["decision"] == "REJECT"
    assert verdicts[("NVDA", "BUY")]["rule"] == "calendar.flatten_all"


# --- calendar.us_half_day and final_day -----------------------------------------------------

def test_half_day_closes_early(config):
    c = confirmed(config)
    day = date(2026, 11, 27)
    _, close = session_bounds(day, c.strategy)
    assert close.strftime("%H:%M") == c.strategy["instruments"]["session_hours"]["half_day_close"]
    order = {"ticker": "XLE", "side": "SELL", "shares": 10, "limit_price": 100.0, "approval_id": "A1",
             "account_id": c.account_id}
    assert oe.check_order(order, c, 100.0, utc(2026, 11, 27, 17, 30), dry_run=False).allowed      # 12:30 ET
    late = oe.check_order(order, c, 100.0, utc(2026, 11, 27, 18, 30), dry_run=False)               # 13:30 ET
    assert not late.allowed and late.reason == "outside the regular session"


def test_half_day_boundary_is_the_configured_close(config):
    c = confirmed(config)
    order = {"ticker": "XLE", "side": "SELL", "shares": 10, "limit_price": 100.0, "approval_id": "A1",
             "account_id": c.account_id}
    assert oe.check_order(order, c, 100.0, utc(2026, 11, 27, 17, 59), dry_run=False).allowed      # 12:59 ET
    assert not oe.check_order(order, c, 100.0, utc(2026, 11, 27, 18, 0), dry_run=False).allowed   # 13:00 ET
    # The 04:30 SGT us_close run lands at 15:30 ET, after the half-day close.
    assert not oe.check_order(order, c, 100.0, utc(2026, 11, 27, 20, 30), dry_run=False).allowed


def test_final_day_flags(config):
    cal = rc.calendar_today(config.strategy, date(2026, 11, 27))
    assert cal["final_day"] and cal["flatten"] and cal["half_day"]
    assert not rc.calendar_today(config.strategy, date(2026, 11, 25))["final_day"]


def test_final_day_no_after_hours_orders(tmp_path, config):
    c = confirmed(config)
    now = utc(2026, 11, 27, 19, 0)                                                                 # 14:00 ET
    paths = setup(tmp_path, c, now, ledger=held_ledger(), broker={"XLE": 10}, run="us_mid")
    assert go("us_mid", paths, c, now, dry=False)[0] == 0
    tickets = read(paths, "approved_orders.json")["tickets"]
    assert [(t["ticker"], t["status"], t["reason"]) for t in tickets] == [
        ("XLE", "refused", "outside the regular session")]
    assert read(paths, "ledger.json")["pending_orders"] == []


# --- duplicate guard keyed by New York session date -----------------------------------------

def test_duplicate_guard_uses_new_york_date(tmp_path, config):
    now = utc(2026, 11, 18, 17, 30)          # 01:30 SGT on 19 Nov = 12:30 ET on 18 Nov
    paths = setup(tmp_path, config, now, run="us_mid")
    assert go("us_mid", paths, config, now, dry=False)[0] == 0
    runs = read(paths, "runs.json")
    assert [r["key"] for r in runs] == ["2026-11-18:us_mid"]
    before = snapshot_files(tmp_path)
    code, out = go("us_mid", paths, config, now, dry=False)
    assert code == 0 and "duplicate: 2026-11-18:us_mid" in out
    assert snapshot_files(tmp_path) == before


def test_duplicate_guard_dry_run_warns_and_writes_nothing_else(tmp_path, config):
    now = utc(2026, 11, 18, 17, 30)
    paths = setup(tmp_path, config, now, run="us_mid")
    go("us_mid", paths, config, now, dry=False)
    code, out = go("us_mid", paths, config, now, dry=True)
    assert code == 0 and "WARN duplicate" in out
    assert len(read(paths, "runs.json")) == 1


# --- store bar cache and final MCP failures -------------------------------------------------

def test_live_run_writes_store_bar_cache_before_frozen(tmp_path, config):
    now = utc(2026, 11, 18, 15, 0)
    paths = setup(tmp_path, config, now, quote_stamp=utc(2026, 11, 18, 14, 0))
    paths = replace(paths, bars_cache=paths.state / "market_data")
    code, out = go("us_open", paths, config, now, dry=False)
    assert code == 3 and "FROZEN" in out
    meta = json.loads((paths.bars_cache / "bars_meta.json").read_text())
    assert meta["session_date"] == "2026-11-18"
    assert (paths.bars_cache / "bars" / "SPY.json").exists()
    assert (paths.state / "CONTROL.md").read_text().strip() == "FROZEN"


def test_later_run_reuses_store_bars_without_klines(tmp_path, config):
    pre_now = utc(2026, 11, 18, 13, 30)
    open_now = utc(2026, 11, 18, 15, 0)
    session = session_date(open_now, config.strategy)
    paths = setup(tmp_path, config, pre_now, run="pre_market")
    paths = replace(paths, bars_cache=paths.state / "market_data")
    assert go("pre_market", paths, config, pre_now, dry=False)[0] == 0
    assert (paths.bars_cache / "bars_meta.json").exists()

    write_raw(paths.raw, config, open_now, session)
    for path in (paths.raw / "klines").glob("*.json"):
        path.unlink()
    write_broker(paths, config, open_now, "us_open", total_asset=100000.0, positions={})
    code, out = go("us_open", paths, config, open_now, dry=False)
    assert code == 0, out
    assert "klines missing" not in out
    assert read(paths, "candidates.json")["missing"] == []


@pytest.mark.parametrize("errors,frozen", [(2, False), (3, True)])
def test_mcp_errors_are_final_failures(tmp_path, config, errors, frozen):
    now = utc(2026, 11, 18, 15, 0)
    paths = setup(tmp_path, config, now)
    paths = replace(paths, bars_cache=paths.state / "market_data")
    lines = []
    code = rc.cycle("us_open", dry_run=False, config=config, now=now,
                    tickers=list(config.strategy["universe"]), paths=paths,
                    mcp_errors=errors, log=lines.append)
    assert code == (3 if frozen else 0), "\n".join(lines)
    assert (paths.state / "CONTROL.md").read_text().strip() == ("FROZEN" if frozen else "RUN")


# --- FROZEN, dry-run isolation --------------------------------------------------------------

def test_stale_quotes_dry_run_would_freeze_without_writing(tmp_path, config):
    paths = setup(tmp_path, config, WED_10ET, quote_stamp=utc(2026, 11, 18, 14, 0))
    before = snapshot_files(tmp_path)
    code, out = go("us_open", paths, config, WED_10ET)
    assert code == 3 and "would FREEZE" in out
    assert snapshot_files(tmp_path) == before
    assert (paths.state / "CONTROL.md").read_text().strip() == "RUN"


def test_stale_quotes_live_freezes(tmp_path, config):
    paths = setup(tmp_path, config, WED_10ET, quote_stamp=utc(2026, 11, 18, 14, 0))
    assert go("us_open", paths, config, WED_10ET, dry=False)[0] == 3
    assert (paths.state / "CONTROL.md").read_text().strip() == "FROZEN"
    assert read(paths, "runs.json") == []


def test_stale_quotes_do_not_freeze_daily_review(tmp_path, config):
    now = utc(2026, 11, 18, 21, 30)
    paths = setup(tmp_path, config, now, quote_stamp=utc(2026, 11, 18, 20, 59), run="daily_review")
    assert go("daily_review", paths, config, now, dry=False)[0] == 0
    assert (paths.dashboard / "index.html").exists()
    assert (paths.state / "CONTROL.md").read_text().strip() == "RUN"


def test_dry_run_writes_only_candidates_and_approved_orders(tmp_path, config, monkeypatch):
    force(monkeypatch, {"NVDA": {}})
    paths = setup(tmp_path, config, WED_10ET)
    before = snapshot_files(tmp_path)
    assert go("us_open", paths, config, WED_10ET)[0] == 0
    after = snapshot_files(tmp_path)
    changed = {p.name for p in after if before.get(p) != after[p]}
    assert changed == {"candidates.json", "approved_orders.json"}
    assert not (paths.state / "run_summary.json").exists()


def test_live_run_writes_compact_summary(tmp_path, config, monkeypatch):
    force(monkeypatch, {"NVDA": {}})
    paths = setup(tmp_path, config, WED_10ET)
    write_skeptic(paths.state, "2026-11-18", {"NVDA": {"vote": "BUY"}})
    code, out = go("us_open", paths, config, WED_10ET, dry=False)
    assert code == 0, out
    summary = read(paths, "run_summary.json")
    assert summary["schema"] == 1 and summary["run"] == "us_open"
    assert summary["status"] == "done" and summary["exit_code"] == 0
    assert summary["control_state"] == "RUN"
    assert summary["counts"]["candidates"] >= 1
    assert any(c["ticker"] == "NVDA" for c in summary["candidates"])
    assert summary["regime"]["state"] in {"above_both", "above_one", "below_both"}
    assert summary["skeptic"]["available"] is True
    assert summary["memory_sync"] is None
    assert (paths.state / "run_summary.json").stat().st_size < 20000


def test_live_frozen_run_writes_summary(tmp_path, config):
    paths = setup(tmp_path, config, WED_10ET, quote_stamp=utc(2026, 11, 18, 14, 0))
    assert go("us_open", paths, config, WED_10ET, dry=False)[0] == 3
    summary = read(paths, "run_summary.json")
    assert summary["status"] == "frozen" and "FROZEN" in summary["warnings"]
    assert summary["counts"] == {}


def sync_ok(state_dir, log=print):
    return {"ok": True, "pushed": [], "skipped": 0}


def test_failed_sync_rebuilds_ledger_from_broker(tmp_path, config, monkeypatch):
    paths = setup(tmp_path, config, WED_10ET, ledger=held_ledger())
    paths = replace(paths, sync=True, memory_root=tmp_path)
    (paths.state / "sync_status.json").write_text(json.dumps({"ok": False}))
    monkeypatch.setattr(rc.sync_memory, "sync_from_env", sync_ok)
    code, out = go("us_open", paths, config, WED_10ET, dry=False)
    assert code == 0, out
    summary = read(paths, "run_summary.json")
    assert "ledger.rebuilt" in summary["warnings"]
    assert summary["memory_sync"]["ok"] is True


def test_failed_sync_with_broker_mismatch_freezes(tmp_path, config, monkeypatch):
    paths = setup(tmp_path, config, WED_10ET, ledger=held_ledger(), broker={"XLE": 10, "NVDA": 3})
    paths = replace(paths, sync=True, memory_root=tmp_path)
    (paths.state / "sync_status.json").write_text(json.dumps({"ok": False}))
    monkeypatch.setattr(rc.sync_memory, "sync_from_env", sync_ok)
    code, out = go("us_open", paths, config, WED_10ET, dry=False)
    assert code == 3
    assert "FROZEN" in out
    summary = read(paths, "run_summary.json")
    assert summary["status"] == "frozen" and "ledger.rebuild_mismatch" in summary["warnings"]
    assert (paths.state / "CONTROL.md").read_text().strip() == "FROZEN"


def test_sync_failure_is_reported_as_missing(tmp_path, config, monkeypatch):
    paths = setup(tmp_path, config, WED_10ET)
    paths = replace(paths, sync=True, memory_root=tmp_path)
    monkeypatch.setattr(rc.sync_memory, "sync_from_env",
                        lambda state_dir, log=print: {"ok": False, "error": "boom"})
    code, out = go("us_open", paths, config, WED_10ET, dry=False)
    assert code == 0, out
    summary = read(paths, "run_summary.json")
    assert "missing: memory sync" in summary["warnings"]
    assert summary["memory_sync"]["ok"] is False
    assert "WARN missing: memory sync" in out


def test_summary_is_absent_on_early_exit(tmp_path, config):
    now = utc(2026, 11, 26, 15, 0)
    paths = setup(tmp_path, config, now)
    assert go("us_open", paths, config, now, dry=False)[0] == 0
    assert not (paths.state / "run_summary.json").exists()


# --- end to end: entries and the account switch ---------------------------------------------

def test_dry_run_entry_ticket(tmp_path, config, monkeypatch):
    force(monkeypatch, {"NVDA": {}})
    paths = setup(tmp_path, config, WED_10ET)
    write_skeptic(paths.state, "2026-11-18", {"NVDA": {"vote": "BUY"}})
    go("us_open", paths, config, WED_10ET)
    tickets = read(paths, "approved_orders.json")["tickets"]
    assert [(t["ticker"], t["side"], t["status"]) for t in tickets] == [("NVDA", "BUY", "dry_run")]
    assert tickets[0]["ticket"]["tool"] == "mcp__moomoo__sim_trade_input_order"


def test_live_entry_refused_while_unconfirmed(tmp_path, config, monkeypatch):
    force(monkeypatch, {"NVDA": {}})
    c = confirmed(config, account_id="unconfirmed")
    paths = setup(tmp_path, c, WED_10ET)
    write_skeptic(paths.state, "2026-11-18", {"NVDA": {"vote": "BUY"}})
    assert go("us_open", paths, c, WED_10ET, dry=False)[0] == 0
    t = read(paths, "approved_orders.json")["tickets"][0]
    assert t["status"] == "refused" and "unconfirmed" in t["reason"] and "ticket" not in t
    rows = tj.read_decisions(paths.logs)
    nvda = [r for r in rows if r["ticker"] == "NVDA"]
    assert nvda[-1]["action"] == "REJECT" and nvda[-1]["rule_fired"].startswith("order_executor:")
    assert read(paths, "ledger.json")["pending_orders"] == []
    assert [r["key"] for r in read(paths, "runs.json")] == ["2026-11-18:us_open"]


def test_confirmed_account_needs_broker_positions(tmp_path, config):
    c = confirmed(config)
    paths = setup(tmp_path, c, WED_10ET, broker="missing")
    code, out = go("us_open", paths, c, WED_10ET, dry=False)
    assert code == 1 and "missing: broker positions" in out


def test_broker_snapshot_must_come_from_the_current_run(tmp_path, config):
    c = confirmed(config)
    paths = setup(tmp_path, c, WED_10ET)
    cash = read(paths, "broker_cash.json")
    cash["run_key"] = "2026-11-18:us_mid"
    (paths.state / "broker_cash.json").write_text(json.dumps(cash))
    code, out = go("us_open", paths, c, WED_10ET)
    assert code == 1 and "refresh it at the start of 2026-11-18:us_open" in out

    cash.pop("fetched_at")
    cash["run_key"] = "2026-11-18:us_open"
    (paths.state / "broker_cash.json").write_text(json.dumps(cash))
    code, out = go("us_open", paths, c, WED_10ET)
    assert code == 1 and "fetched_at" in out


def test_confirmed_account_uses_broker_equity_and_emits_ready_ticket(tmp_path, config, monkeypatch):
    c = confirmed(config)
    force(monkeypatch, {"NVDA": {}})
    paths = setup(tmp_path, c, WED_10ET, broker={})
    write_skeptic(paths.state, "2026-11-18", {"NVDA": {"vote": "BUY"}})
    assert go("us_open", paths, c, WED_10ET, dry=False)[0] == 0
    eq = read(paths, "candidates.json")["equity"]
    assert eq["source"] == "broker" and eq["equity"] == 100000.0 and eq["cash"] == 99000.0
    t = read(paths, "approved_orders.json")["tickets"][0]
    assert t["status"] == "ready" and t["ticket"]["args"]["acc_id"] == c.account_id
    assert t["ticket"]["args"]["text"] == t["approval_id"]
    pending = read(paths, "ledger.json")["pending_orders"]
    assert [p["approval_id"] for p in pending] == [t["approval_id"]]


def test_broker_ledger_mismatch_freezes(tmp_path, config):
    c = confirmed(config)
    paths = setup(tmp_path, c, WED_10ET, broker={"XLE": 5})
    code, out = go("us_open", paths, c, WED_10ET)
    assert code == 3 and "would FREEZE" in out


def test_under_min_notional_is_skip(tmp_path, config, monkeypatch):
    force(monkeypatch, {"NVDA": {"atr": 100.0}})
    paths = setup(tmp_path, config, WED_10ET)
    write_skeptic(paths.state, "2026-11-18", {"NVDA": {"vote": "BUY"}})
    go("us_open", paths, config, WED_10ET)
    row = next(r for r in read(paths, "candidates.json")["rows"] if r["ticker"] == "NVDA")
    assert (row["action"], row["rule_fired"]) == ("SKIP", rc.MIN_NOTIONAL)
    assert row["sized_shares"] * row["limit_price"] < config.risk["limits"]["min_order_notional_usd"]
    assert read(paths, "approved_orders.json")["verdicts"] == []


def test_missing_catalysts_skip_entries(tmp_path, config, monkeypatch):
    force(monkeypatch, {"NVDA": {}})
    paths = setup(tmp_path, config, WED_10ET, catalysts=False)
    go("us_open", paths, config, WED_10ET)
    row = next(r for r in read(paths, "candidates.json")["rows"] if r["ticker"] == "NVDA")
    assert row["rule_fired"] == "missing: catalyst score"


def test_missing_control_file_is_frozen(tmp_path, config):
    paths = setup(tmp_path, config, WED_10ET)
    (paths.state / "CONTROL.md").unlink()
    code, out = go("us_open", paths, config, WED_10ET)
    assert code == 3 and "FROZEN" in out


# --- kill_switches.drawdown consumes cancel_entries -----------------------------------------

def test_kill_flags_pending_entries_for_the_relay_and_sends_exits_in_the_same_run(tmp_path, config):
    now = utc(2026, 11, 18, 15, 0)                       # 10:00 ET, market open
    paths = kill_setup(tmp_path, config, now, "us_open")
    code, out = go("us_open", paths, config, now, dry=False)
    assert code == 0 and "kill_switches.drawdown" in out
    doc = read(paths, "approved_orders.json")
    # The order phase issues the claimed cancel after a fresh broker read; the cycle only flags it.
    assert doc["cancels"] == [] and doc["cancel_working_entries"] is True
    assert [(t["ticker"], t["side"], t["status"]) for t in doc["tickets"]] == [("XLE", "SELL", "ready")]
    assert read(paths, "ledger.json")["flatten_pending"] is True
    assert (paths.state / "CONTROL.md").read_text().strip() == "HALT"


def test_kill_queues_exits_for_the_next_order_run_when_the_market_is_closed(tmp_path, config):
    early = utc(2026, 11, 18, 13, 30)                    # 08:30 ET, before the open
    paths = kill_setup(tmp_path, config, early, "pre_market")
    assert go("pre_market", paths, config, early, dry=False)[0] == 0
    assert read(paths, "approved_orders.json")["tickets"] == []
    assert read(paths, "ledger.json")["flatten_pending"] is True
    assert (paths.state / "CONTROL.md").read_text().strip() == "HALT"

    open_now = utc(2026, 11, 18, 15, 0)
    write_raw(paths.raw, config, open_now, session_date(open_now, config.strategy))
    write_broker(paths, config, open_now, "us_open")
    assert go("us_open", paths, config, open_now, dry=False)[0] == 0
    doc = read(paths, "approved_orders.json")
    assert [(t["ticker"], t["side"], t["status"]) for t in doc["tickets"]] == [("XLE", "SELL", "ready")]


def test_a_working_exit_is_not_duplicated_and_waits_for_the_order_phase(tmp_path, config):
    now = utc(2026, 11, 18, 15, 0)
    paths = kill_setup(tmp_path, config, now, "us_open")
    assert go("us_open", paths, config, now, dry=False)[0] == 0
    sell_id = read(paths, "approved_orders.json")["tickets"][0]["approval_id"]
    reports = read(paths, "order_reports.json")
    reports["reports"][sell_id] = {"order_id": "sim-exit", "status": "SUBMITTED", "filled_qty": 0,
                                   "avg_fill_price": None}
    (paths.state / "order_reports.json").write_text(json.dumps(reports))

    mid = utc(2026, 11, 18, 17, 30)                      # 12:30 ET
    write_raw(paths.raw, config, mid, session_date(mid, config.strategy))
    write_broker(paths, config, mid, "us_mid")
    assert go("us_mid", paths, config, mid, dry=False)[0] == 0
    doc = read(paths, "approved_orders.json")
    assert doc["cancels"] == [] and doc["tickets"] == []
    assert read(paths, "ledger.json")["flatten_pending"] is True


# --- day P&L baseline ----------------------------------------------------------------------

def test_first_session_day_pnl_uses_the_opening_broker_mark(tmp_path, config):
    early = utc(2026, 11, 18, 13, 30)                    # 08:30 ET, pre-market
    paths = setup(tmp_path, config, early, prev_close=None, total_asset=101000.0, run="pre_market")
    code, out = go("pre_market", paths, config, early, dry=False)
    assert code == 0 and "day 0.000%" in out
    assert read(paths, "ledger.json")["session_open"] == {"2026-11-18": 101000.0}

    later = utc(2026, 11, 18, 15, 0)                     # 10:00 ET
    write_raw(paths.raw, config, later, session_date(later, config.strategy))
    write_broker(paths, config, later, "us_open", total_asset=99000.0, positions={})
    code, out = go("us_open", paths, config, later, dry=False)
    assert code == 0 and "day -1.980%" in out
    assert "drawdown_ladder[0]" in out


def test_normal_session_day_pnl_uses_the_previous_close(tmp_path, config):
    paths = setup(tmp_path, config, WED_10ET, prev_close=100000.0, total_asset=99000.0)
    code, out = go("us_open", paths, config, WED_10ET)
    assert code == 0 and "day -1.000%" in out
    assert "drawdown_ladder[0]" not in out


def test_us_close_writes_the_closing_equity(tmp_path, config):
    now = utc(2026, 11, 18, 20, 30)                      # 16:30 ET
    paths = setup(tmp_path, config, now, run="us_close")
    assert go("us_close", paths, config, now, dry=False)[0] == 0
    rows = [r for r in tj.read_equity(paths.logs) if r["session_date"] == "2026-11-18"]
    assert rows and rows[-1]["run"] == "us_close"
    assert float(rows[-1]["equity"]) == 100000.0


def test_us_close_logs_equity_even_when_frozen(tmp_path, config):
    now = utc(2026, 11, 18, 20, 30)
    paths = setup(tmp_path, config, now, run="us_close")
    (paths.state / "CONTROL.md").write_text("FROZEN\n")
    assert go("us_close", paths, config, now, dry=False)[0] == 3
    rows = [r for r in tj.read_equity(paths.logs) if r["session_date"] == "2026-11-18"]
    assert rows and rows[-1]["run"] == "us_close" and rows[-1]["control_state"] == "FROZEN"


# --- catalyst labels and the skeptic gate ---------------------------------------------------

def test_us_open_without_skeptic_file_takes_no_entries(tmp_path, config, monkeypatch):
    force(monkeypatch, {"XLE": {}})
    paths = setup(tmp_path, config, WED_10ET)
    code, out = go("us_open", paths, config, WED_10ET)
    assert code == 0 and "WARN skeptic" in out
    doc = read(paths, "candidates.json")
    assert doc["skeptic"] == {"available": False, "votes": 0}
    row = next(r for r in doc["rows"] if r["ticker"] == "XLE")
    assert (row["action"], row["rule_fired"]) == ("SKIP", "skeptic.missing")
    assert not [v for v in read(paths, "approved_orders.json")["verdicts"] if v["side"] == "BUY"]


@pytest.mark.parametrize("payload", ["{not json",
                                     '{"session_date": "2026-11-17", "votes": {}}'])
def test_us_open_blocks_entries_on_unreadable_or_stale_skeptic(tmp_path, config, monkeypatch, payload):
    force(monkeypatch, {"XLE": {}})
    paths = setup(tmp_path, config, WED_10ET)
    (paths.state / "skeptic.json").write_text(payload)
    assert go("us_open", paths, config, WED_10ET)[0] == 0
    doc = read(paths, "candidates.json")
    assert doc["skeptic"] == {"available": False, "votes": 0}
    row = next(r for r in doc["rows"] if r["ticker"] == "XLE")
    assert (row["action"], row["rule_fired"]) == ("SKIP", "skeptic.missing")


def test_us_open_unreviewed_candidate_is_wait(tmp_path, config, monkeypatch):
    force(monkeypatch, {"XLE": {}})
    paths = setup(tmp_path, config, WED_10ET)
    write_skeptic(paths.state, "2026-11-18", {"QQQ": {"vote": "BUY"}})
    assert go("us_open", paths, config, WED_10ET)[0] == 0
    row = next(r for r in read(paths, "candidates.json")["rows"] if r["ticker"] == "XLE")
    assert (row["action"], row["rule_fired"]) == ("SKIP", "skeptic.no_vote")


def test_skeptic_buy_cannot_change_share_count(tmp_path, config, monkeypatch):
    force(monkeypatch, {"XLE": {}})

    def entry_run(name, vote):
        paths = setup(tmp_path / name, config, WED_10ET)
        write_skeptic(paths.state, "2026-11-18", {"XLE": {"vote": "BUY", **vote}})
        assert go("us_open", paths, config, WED_10ET, dry=False)[0] == 0
        verdict = next(v for v in read(paths, "approved_orders.json")["verdicts"]
                       if v["ticker"] == "XLE" and v["side"] == "BUY")
        row = next(r for r in read(paths, "candidates.json")["rows"] if r["ticker"] == "XLE")
        return paths, verdict, row

    plain_paths, plain, row = entry_run("plain", {})
    _, rogue, _ = entry_run("rogue", {"shares": 1, "sized_shares": 999999, "reason": "clean"})
    doc = read(plain_paths, "candidates.json")
    expected = rg.size_entry(doc["equity"]["equity"], row["atr"], doc["assessment"]["risk_multiplier"],
                             row["regime_multiplier"], doc["assessment"]["stop_atr_multiple"], config)
    assert row["sized_shares"] == expected
    assert rogue["requested_shares"] == plain["requested_shares"] == expected
    assert rogue["shares"] == plain["shares"]
    rec = next(r for r in tj.read_decisions(plain_paths.logs) if r["ticker"] == "XLE")
    assert rec["action"] in ("ENTER", "RESIZE")
    assert (rec["skeptic_vote"], rec["shares"]) == ("BUY", plain["shares"])


def test_skeptic_wait_blocks_and_is_logged(tmp_path, config, monkeypatch):
    force(monkeypatch, {"XLE": {}})
    paths = setup(tmp_path, config, WED_10ET)
    write_skeptic(paths.state, "2026-11-18",
                  {"XLE": {"vote": "WAIT", "reason": "already priced in"}})
    assert go("us_open", paths, config, WED_10ET, dry=False)[0] == 0
    row = next(r for r in read(paths, "candidates.json")["rows"] if r["ticker"] == "XLE")
    assert (row["action"], row["rule_fired"]) == ("SKIP", "skeptic.vote")
    rec = next(r for r in tj.read_decisions(paths.logs) if r["ticker"] == "XLE")
    assert rec["action"] == "SKIP"
    assert (rec["skeptic_vote"], rec["skeptic_reason"]) == ("WAIT", "already priced in")


def test_pre_market_screen_does_not_need_skeptic_votes(tmp_path, config, monkeypatch):
    force(monkeypatch, {"XLE": {}})
    paths = setup(tmp_path, config, WED_10ET, run="pre_market")
    assert go("pre_market", paths, config, WED_10ET)[0] == 0
    doc = read(paths, "candidates.json")
    assert doc["skeptic"] is None
    row = next(r for r in doc["rows"] if r["ticker"] == "XLE")
    assert (row["action"], row["skeptic_vote"]) == ("CANDIDATE", None)


def test_run_cycle_has_no_replay_bypass_path():
    assert "replay_bypass" not in inspect.signature(rc.cycle).parameters
    with pytest.raises(SystemExit):
        rc.main(["--run", "us_open", "--replay-bypass"])


RUN_CLOCKS = [
    ("pre_market", WED_10ET),
    ("us_open", utc(2026, 11, 18, 15, 0)),
    ("us_mid", utc(2026, 11, 18, 17, 30)),
    ("us_close", utc(2026, 11, 18, 20, 30)),
    ("daily_review", utc(2026, 11, 19, 1, 0)),
]


@pytest.mark.parametrize("run,now", RUN_CLOCKS)
def test_no_run_scores_the_unfinished_session_bar(tmp_path, monkeypatch, config, run, now):
    session = session_date(now, config.strategy)
    assert session.isoformat() == "2026-11-18"
    paths = setup(tmp_path, config, now, run=run)
    for path in (paths.raw / "klines").glob("*.json"):
        doc = json.loads(path.read_text())
        rows = doc["data"]["kline_list"]
        rows.append({**rows[-1], "date": int(session.strftime("%Y%m%d")),
                     "open_price": 1.0, "high_price": 1.0, "low_price": 1.0, "close_price": 1.0})
        path.write_text(json.dumps(doc))
    seen = {}
    real = rc.score_all

    def spy(bars, tickers, params):
        seen["bars"] = copy.deepcopy(bars)
        return real(bars, tickers, params)

    monkeypatch.setattr(rc, "score_all", spy)
    code, out = go(run, paths, config, now)
    assert code == 0, out
    assert seen["bars"]
    for ticker, series in seen["bars"].items():
        assert max(bar["date"] for bar in series) == "2026-11-17", ticker


def test_a_live_run_stores_only_settled_bars(tmp_path, config):
    session = date(2026, 11, 18)
    paths = setup(tmp_path, config, WED_10ET, run="pre_market")
    paths = replace(paths, bars_cache=tmp_path / "store", cache=tmp_path / "cache")
    for path in (paths.raw / "klines").glob("*.json"):
        doc = json.loads(path.read_text())
        rows = doc["data"]["kline_list"]
        rows.append({**rows[-1], "date": int(session.strftime("%Y%m%d")),
                     "open_price": 1.0, "high_price": 1.0, "low_price": 1.0, "close_price": 1.0})
        path.write_text(json.dumps(doc))
    code, out = go("pre_market", paths, config, WED_10ET, dry=False)
    assert code == 0, out
    stored = sorted((paths.bars_cache / "bars").glob("*.json"))
    assert len(stored) == len(config.strategy["universe"])
    for path in stored:
        doc = json.loads(path.read_text())
        assert doc["session_date"] == session.isoformat()
        assert max(bar["date"] for bar in doc["bars"]) == "2026-11-17"
