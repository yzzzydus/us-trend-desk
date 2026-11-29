from __future__ import annotations

import argparse
import hmac
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import automation_run
import broker_snapshot
import flatten_ladder
import local_ops
import market_data
import order_phase
from desk_common import ROOT, STATE_DIR, MissingData, read_json, session_close, utc_now
from fetch_klines import NUM_BARS
from load_config import load_config
from order_completion import ACCOUNT_TITLE
from order_executor import US_ACCOUNT_MARKET


def user_environment(run: str) -> None:
    """Load secrets from the Windows user environment only.

    A validation namespace passed to this CLI is preserved so the lifecycle children stay
    inside it; a production run has neither FTSD_* variable set and clears any inherited one.
    """
    import winreg

    validation = os.environ.get("FTSD_VALIDATION", "")
    occurrence = os.environ.get("FTSD_SESSION_DATE", "") if validation else ""
    for name in ("FTSD_SESSION_DATE", "FTSD_VALIDATION", "QODER_PAT", "SLACK_WEBHOOK_URL"):
        os.environ.pop(name, None)
    if validation:
        os.environ["FTSD_VALIDATION"] = validation
        if occurrence:
            os.environ["FTSD_SESSION_DATE"] = occurrence
    names = ["SLACK_WEBHOOK_URL"]
    if run in ("pre_market", "daily_review"):
        names.append("QODER_PAT")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        for name in names:
            try:
                value, kind = winreg.QueryValueEx(key, name)
            except FileNotFoundError:
                continue
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and value:
                os.environ[name] = value


def command(action: str, identity: dict) -> str:
    return (f".venv/Scripts/python.exe scripts/scheduled_run.py {action} --run {identity['run']} "
            f"--session-date {identity['session_date']}")


def invoke(action: str, identity: dict) -> tuple[int, dict]:
    args = [sys.executable, str(ROOT / "scripts" / "automation_run.py"), action,
            "--run", identity["run"], "--mode", identity["mode"],
            "--session-date", identity["session_date"]]
    validation = os.environ.get("FTSD_VALIDATION")
    if validation:
        args += ["--validation", validation]
    process = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    try:
        doc = json.loads(process.stdout)
    except ValueError:
        return 1, {"status": "missing", "error": "missing: lifecycle JSON output"}
    if not isinstance(doc, dict):
        return 1, {"status": "missing", "error": "missing: lifecycle JSON object"}
    return process.returncode, doc


def account_row(doc: dict, config) -> dict:
    broker_snapshot._success(doc)
    rows = doc.get("data", {}).get("accounts", [])
    matches = [row for row in rows if str(row.get("account_id")) == config.account_id]
    if len(matches) != 1:
        raise MissingData("missing: unique configured competition paper account")
    row = matches[0]
    broker_snapshot.check_account(str(row["account_id"]), config)
    if (row.get("account_title") != ACCOUNT_TITLE or row.get("account_type") != 2
            or row.get("market_id") != US_ACCOUNT_MARKET):
        raise MissingData("missing: confirmed competition paper account identity")
    return row


def request(folder: Path, name: str, tool: str, arguments: dict, now: datetime) -> dict:
    return {"name": name, "tool": f"mcp__moomoo__{tool}", "arguments": arguments,
            "save_to": str(folder / f"{name}-1.json"), "issued_at": now.isoformat(), "attempt": 1}


def queue(plan: dict, phase: str, requests: list[dict], folder: Path) -> dict:
    plan.update(phase=phase, requests=requests)
    automation_run.atomic_json(folder / "capture_plan.json", plan)
    return {**plan["identity"], "status": "capture_required", "requests": requests,
            "next_command": command("advance", plan["identity"]),
            "checker_command": command("check", plan["identity"])}


def broker_requests(plan: dict, folder: Path, now: datetime) -> list[dict]:
    acc = str(plan["account"]["account_id"])
    return [request(folder, "cash", "sim_trade_cash_info", {"acc_id": acc}, now),
            request(folder, "positions", "sim_trade_position_list",
                    {"acc_id": acc, "market": US_ACCOUNT_MARKET}, now)]


TRUNCATED_REPLY_RETRY_SECONDS = 2.0


def read_reply(path: Path):
    """Read a relayed raw reply, tolerating one half-written save.

    The capturing agent writes the reply text next to its target before renaming it into
    place; a reader that races that write sees truncated JSON. One short retry covers the
    race. A reply that is still invalid after the wait fails as before.
    """
    try:
        return read_json(path)
    except json.JSONDecodeError:
        time.sleep(TRUNCATED_REPLY_RETRY_SECONDS)
        return read_json(path)


def consume(plan: dict, folder: Path, config, now: datetime) -> bool:
    pending = []
    delay = 0
    for item in plan["requests"]:
        path = Path(item["save_to"])
        if path.parent.resolve() != folder.resolve():
            raise MissingData("missing: run-local capture path")
        if not path.is_file():
            raise MissingData("missing: relayed order reply was not saved; no resend" if item.get("send")
                              else "missing: raw response object")
        doc = read_reply(path)
        if item.get("send"):
            # An order may already be at the broker: never ask for it again.
            if not isinstance(doc, dict):
                raise MissingData("missing: relayed order reply was not saved; no resend")
            plan.setdefault("responses", {})[item["name"]] = {
                "path": str(path), "issued_at": item["issued_at"]}
            continue
        if not isinstance(doc, dict):
            raise MissingData("missing: raw response object")
        if market_data.classify_mcp_error(doc) != "ok":
            # Only explicit throttling is safe to retry; denials and unknown errors stop.
            retry = market_data.retry_plan(doc, config, item["attempt"])
            denied = any(word in market_data._error_text(doc) for word in ("denied", "unauthorized", "forbidden"))
            if denied or not retry["retry"]:
                raise MissingData("missing: read-only capture failed; no fallback or replay")
            delay = max(delay, retry["delay_seconds"])
            attempt = item["attempt"] + 1
            pending.append({**item, "attempt": attempt, "issued_at": now.isoformat(),
                            "save_to": str(folder / f"{path.stem.rsplit('-', 1)[0]}-{attempt}.json")})
            continue
        plan.setdefault("responses", {})[item["name"]] = {
            "path": str(path), "issued_at": item["issued_at"]}
    if pending:
        time.sleep(delay)
        queue(plan, plan["phase"], pending, folder)
        return False
    return True


def response(plan: dict, name: str) -> dict:
    return read_json(Path(plan["responses"][name]["path"]))


def normalize_broker(plan: dict, now: datetime, config) -> None:
    identity = plan["identity"]
    acc = str(plan["account"]["account_id"])
    capture = {"run_key": f"{identity['session_date']}:{identity['run']}",
               "fetched_at": min(plan["responses"][name]["issued_at"] for name in ("cash", "positions")),
               "account": plan["account"], "cash_query": {"acc_id": acc},
               "positions_query": {"acc_id": acc, "market": US_ACCOUNT_MARKET},
               "cash": response(plan, "cash"), "positions": response(plan, "positions")}
    cash, positions = broker_snapshot.build_capture(capture, identity["run"], now, config)
    automation_run.atomic_json(STATE_DIR / "broker_cash.json", cash)
    automation_run.atomic_json(STATE_DIR / "broker_positions.json", positions)
    automation_run.atomic_json(STATE_DIR / "broker_refresh.json", capture)
    plan["broker_stamp"] = capture["fetched_at"]


def market_requests(plan: dict, folder: Path, now: datetime, config) -> list[dict]:
    day = date.fromisoformat(plan["identity"]["session_date"])
    universe = config.strategy["universe"]
    requests = [request(folder, "snapshot", "quote_market_snapshot",
                        {"code_list": [f"US.{ticker}" for ticker in universe]}, now)]
    for ticker in universe:
        cached = market_data.load_cached_bars(STATE_DIR / "market_data", ticker, day, None)
        raw = Path(plan["raw_dir"]) / "klines" / f"{ticker}.json"
        if cached is None and not raw.is_file():
            requests.append(request(folder, f"bars_{ticker}", "quote_cur_kline",
                                    {"symbol": f"US.{ticker}", "num": NUM_BARS, "autype": 1}, now))
    return requests


def save_market(plan: dict, config) -> Path:
    day = date.fromisoformat(plan["identity"]["session_date"])
    raw = Path(plan["raw_dir"])
    snapshot = response(plan, "snapshot")
    quotes = market_data.parse_snapshot(snapshot, config.strategy["universe"])
    if any(ticker not in quotes for ticker in config.strategy["universe"]):
        raise MissingData("missing: complete configured-universe snapshot")
    stamp = datetime.fromisoformat(plan["responses"]["snapshot"]["issued_at"])
    from datetime import timezone
    name = stamp.astimezone(timezone.utc).strftime("snapshot_%Y%m%dT%H%M%SZ_%f.json")
    captured = raw / name
    automation_run.atomic_json(captured, snapshot)
    if market_data.latest_snapshot(raw) != captured:
        raise MissingData("missing: current capture is not the selected snapshot")
    for ticker in config.strategy["universe"]:
        key = f"bars_{ticker}"
        if key in plan["responses"]:
            doc = response(plan, key)
            market_data.assert_raw_kline_reply(doc)
            bars = market_data.parse_klines(doc, quotes[ticker]["name"])
            if not market_data.completed_bars(bars, day):
                raise MissingData("missing: completed daily bars")
            automation_run.atomic_json(raw / "klines" / f"{ticker}.json", doc)
    market = market_data.ingest(raw, config.strategy["universe"], day, STATE_DIR / "market_data")
    if market["missing"]:
        raise MissingData("missing: complete market inputs")
    return captured


def live_order(identity: dict) -> bool:
    return identity["run"] in automation_run.ORDER_RUNS and identity["mode"] == "live"


def execute(identity: dict, raw: Path, snapshot: Path, config, *, finish: bool = True) -> tuple[int, dict]:
    if market_data.latest_snapshot(raw) != snapshot:
        raise MissingData("missing: selected snapshot changed after capture")
    broker_snapshot.require_fresh(STATE_DIR, identity["run"], utc_now(), config, identity["mode"])
    relay = live_order(identity)
    if relay:
        os.environ["FTSD_RELAY_ORDERS"] = "1"
    try:
        code, result = invoke("execute", identity)
    finally:
        if relay:
            os.environ.pop("FTSD_RELAY_ORDERS", None)
    out = {**identity, "status": result.get("status", "missing"), "execute_exit_code": code,
           "result": result, "checker_command": command("check", identity)}
    if code == 0 and finish:
        finish_code, finish_out = invoke("finish", identity)
        out.update(finish_exit_code=finish_code, finish=finish_out)
        code = finish_code
    out["exit_code"] = code
    return code, out


def _state_doc(name: str) -> dict:
    doc = read_json(STATE_DIR / name)
    if not isinstance(doc, dict):
        raise MissingData(f"missing: {name} after execute")
    return doc


def send_phase(plan: dict, folder: Path, now: datetime, actions: list[dict], phase: str) -> dict:
    requests = []
    for action in actions:
        name = ("send-" if action["kind"] == "place" else "cancel-") + action["key"]
        requests.append({"name": name, "tool": action["request"]["tool"],
                         "arguments": action["request"]["arguments"],
                         "save_to": str(folder / f"{name}-1.json"), "issued_at": now.isoformat(),
                         "attempt": 1, "send": True, "order_kind": action["kind"]})
    return queue(plan, phase, requests, folder)


def record_send_replies(identity: dict, plan: dict) -> None:
    op = plan["order_phase"]
    for action in op.get("actions", []):
        name = ("send-" if action["kind"] == "place" else "cancel-") + action["key"]
        if name not in plan.get("responses", {}):
            continue
        doc = read_reply(Path(plan["responses"][name]["path"]))
        ok, order_id, _error = order_phase.reply_state(doc)
        action["reply"] = {"ok": ok, "order_id": order_id}
        if action["kind"] == "place" and order_id:
            path = order_phase.claim_path(STATE_DIR, identity, "place", action["approval_id"])
            claim = read_json(path)
            if isinstance(claim, dict):
                claim["reply_order_id"] = order_id
                automation_run.atomic_json(path, claim)


def history_request(folder: Path, now: datetime, page: int, next_key: str, account: str) -> dict:
    return request(folder, f"order_history_{page}", "sim_trade_history_order_list",
                   {"acc_id": account, "market": US_ACCOUNT_MARKET, "next_key": next_key,
                    "page_size": 100}, now)


def positions_request(folder: Path, now: datetime, account: str) -> dict:
    return request(folder, "order_positions", "sim_trade_position_list",
                   {"acc_id": account, "market": US_ACCOUNT_MARKET}, now)


def halt_now(identity: dict, folder: Path, reason: str) -> None:
    automation_run.atomic_json(folder / "order_phase.json",
                               {**identity, "status": "UNRESOLVED", "reason": reason})
    order_phase.post_line_once(STATE_DIR, f"US Trend Desk HALT {identity['run']} "
                                          f"{identity['session_date']}: {reason}")
    from order_completion import unresolved
    unresolved(folder, STATE_DIR, identity, reason)
    raise MissingData(reason)


def broker_holdings(plan: dict) -> dict | None:
    """Broker-confirmed long quantities from this run's own captured positions reply."""
    source = (plan.get("responses") or {}).get("positions")
    if not isinstance(source, dict) or not Path(str(source.get("path"))).is_file():
        return None
    try:
        return broker_snapshot.normalize_positions(read_json(Path(source["path"])))
    except MissingData:
        return None


def approval_required(identity: dict, plan: dict, folder: Path, tickets: list[dict]) -> tuple[int, dict]:
    automation_run.atomic_json(folder / "supervised.json",
                               {**identity, "tickets": tickets, "decisions": {}})
    plan.update(phase="approval", requests=[])
    automation_run.atomic_json(folder / "capture_plan.json", plan)
    return 0, {**identity, "status": "approval_required", "tickets": tickets,
               "next_command": command("advance", identity),
               "checker_command": command("check", identity)}


def orders_phase(identity: dict, plan: dict, folder: Path, config, now: datetime) -> tuple[int, dict]:
    artifact = _state_doc("approved_orders.json")
    ledger = _state_doc("ledger.json")
    if artifact.get("orders_allowed") is not True:
        raise MissingData("refused: not an order run")
    planned = order_phase.plan_actions(identity, artifact, ledger, STATE_DIR, config, now,
                                       held=broker_holdings(plan))
    op = plan.setdefault("order_phase", {})
    op["refused"] = planned["refused"]
    for line in planned["notices"]:
        order_phase.post_line_once(STATE_DIR, line)
    op["cancel_working_entries"] = artifact.get("cancel_working_entries") is True
    settings = local_ops.flatten_settings()
    if artifact.get("flatten") is True and settings["run"] == identity["run"]:
        plan["flatten"] = {"active": True, "attempt": 1, "cancel_rounds": 0, "mode": None,
                           "settings": settings,
                           "close": session_close(date.fromisoformat(identity["session_date"]),
                                                  config.strategy).isoformat()}
    if planned["halts"]:
        halt_now(identity, folder, "; ".join(planned["halts"]))
    actions = planned["actions"]
    exits = [a for a in actions if a.get("exit")]
    entries = [a for a in actions if not a.get("exit")]
    if plan.get("supervised") and entries:
        # Exits never wait for a code; only entries pause, after any exit sends are queued.
        tickets = [{"approval_id": a["approval_id"], "ticker": a["ticker"],
                    "code": order_phase.approval_code(identity, a["approval_id"])}
                   for a in entries]
        op["awaiting"] = entries
        if exits:
            op["actions"] = exits
            automation_run.atomic_json(folder / "supervised.json",
                                       {**identity, "tickets": tickets, "decisions": {}})
            return 0, send_phase(plan, folder, now, exits, "orders")
        return approval_required(identity, plan, folder, tickets)
    if actions:
        op["actions"] = actions
        return 0, send_phase(plan, folder, now, actions, "orders")
    return start_confirm(identity, plan, folder, now, final=False)


def _integrity(identity: dict, folder: Path, fn, *args):
    """Broker integrity failures HALT; plain missing reads just stop the run."""
    try:
        return fn(*args)
    except MissingData as exc:
        if str(exc).startswith(("refused:", "UNRESOLVED:")):
            halt_now(identity, folder, str(exc))
        raise


def start_confirm(identity: dict, plan: dict, folder: Path, now: datetime, *, final: bool) -> tuple[int, dict]:
    op = plan.setdefault("order_phase", {})
    op.update(stage="history", pages=[], page_count=0, next_key="0", final=final)
    account = str(plan["account"]["account_id"])
    item = history_request(folder, now, 1, "0", account)
    op.setdefault("request_names", []).append(item["name"])
    return 0, queue(plan, "confirm", [item], folder)


def confirm_step(identity: dict, plan: dict, folder: Path, config, now: datetime) -> tuple[int, dict]:
    op = plan["order_phase"]
    account = str(plan["account"]["account_id"])
    if op.get("stage") == "history":
        number = op["page_count"] + 1
        doc = response(plan, f"order_history_{number}")
        page = _integrity(identity, folder, order_phase.parse_page, doc, account)
        op["pages"].append(doc)
        op["page_count"] = number
        if page["has_more"]:
            next_key = page["next_key"]
            if next_key in (None, "", "0") or number >= order_phase.MAX_PAGES:
                halt_now(identity, folder, "UNRESOLVED: paper order history pagination is incomplete")
            op["next_key"] = str(next_key)
            item = history_request(folder, now, number + 1, str(next_key), account)
            op["request_names"].append(item["name"])
            return 0, queue(plan, "confirm", [item], folder)
        op["stage"] = "positions"
        if plan.get("reuse_run_positions"):
            source = (plan.get("responses") or {}).get("positions")
            if not isinstance(source, dict) or not Path(str(source.get("path"))).is_file():
                raise MissingData("missing: run positions reply for reuse")
            # The zero-action recovery reuses the run's own positions capture; re-reading
            # the broker now would be a new call after the run failed.
            plan["responses"]["order_positions"] = {"path": source["path"],
                                                    "issued_at": now.isoformat()}
            op["positions_reused_from"] = source["path"]
        else:
            item = positions_request(folder, now, account)
            op["request_names"].append(item["name"])
            return 0, queue(plan, "confirm", [item], folder)

    positions_doc = response(plan, "order_positions")
    _integrity(identity, folder, order_phase.parse_positions, positions_doc, account)
    ledger = _state_doc("ledger.json")
    claims = order_phase.read_claims(STATE_DIR, identity)
    rows = [row for page in op["pages"] for row in page["data"]["orders"]]
    stamps = [plan["responses"][name]["issued_at"] for name in op["request_names"]
              if name in plan.get("responses", {})]
    fetched = min(stamps)
    classification = order_phase.match_and_classify(
        identity, ledger, claims, rows, account, datetime.fromisoformat(fetched),
        cancel_working_entries=bool(op.get("cancel_working_entries")))
    evidence = order_phase.evidence(identity, plan["account"], account, op["pages"],
                                    positions_doc, fetched)
    evidence["relay"] = True
    if plan.get("capture_recovery"):
        evidence["zero_action_confirmation"] = True
    automation_run.atomic_json(folder / "broker_evidence.json", evidence)
    summary = {**identity, "status": "confirmed" if not classification["halts"] else "UNRESOLVED",
               "pending": classification["pending"], "cancels": classification["cancels"],
               "orders": list(classification["outcomes"].values()), "refused": op.get("refused", []),
               "halts": classification["halts"], "fetched_at": fetched}
    automation_run.atomic_json(folder / "order_phase.json", summary)
    order_phase.post_once(STATE_DIR, classification)
    if classification["halts"]:
        halt_now(identity, folder, "; ".join(classification["halts"]))
    flatten = plan.get("flatten") or {}
    cancels = list(classification["cancels"])
    if flatten.get("active"):
        # A flatten retry re-prices the remainder, so every working sell is cancelled first.
        for item in classification["pending"]:
            if (item.get("side") == "SELL" and int(item.get("remaining") or 0) > 0
                    and item.get("cancel") is None):
                cancels.append({"approval_id": item.get("approval_id"), "order_id": item["order_id"],
                                "ticker": item.get("ticker"), "remaining": item["remaining"],
                                "reason": "flatten"})
    if cancels and (flatten.get("active") or not op.get("final")):
        actions = []
        for cancel in cancels:
            action = order_phase.cancel_action(identity, STATE_DIR, cancel["order_id"], cancel,
                                               cancel["reason"], now, config)
            if action is not None:
                actions.append(action)
        op["actions"] = op.get("actions", []) + actions
        op["final"] = True
        if actions:
            return 0, send_phase(plan, folder, now, actions, "cancels")
    if flatten.get("active"):
        if any(item.get("cancel") == "working" for item in classification["pending"]):
            flatten["cancel_rounds"] = int(flatten.get("cancel_rounds") or 0) + 1
            if flatten["cancel_rounds"] > 3:
                halt_now(identity, folder, "UNRESOLVED: a flatten cancel did not settle")
            flatten["mode"] = "confirm"
            return wait_step(identity, plan, folder, now,
                             seconds=flatten["settings"]["check_after_seconds"])
        return flatten_step(identity, plan, folder, config, now, positions_doc)
    return finish_live(identity, plan, folder)


def _pause(seconds: float) -> None:
    """Hold the relay between flatten attempts; the next request is queued only on return."""
    time.sleep(max(0.0, min(float(seconds), 600.0)))


def wait_step(identity: dict, plan: dict, folder: Path, now: datetime, *, seconds: float) -> tuple[int, dict]:
    plan["flatten"]["retry_after"] = (now + timedelta(seconds=max(0.0, float(seconds)))).isoformat()
    out = queue(plan, "flatten_wait", [], folder)
    out["status"] = "wait"
    out["retry_after"] = plan["flatten"]["retry_after"]
    return 0, out


def flatten_incomplete(identity: dict, plan: dict, folder: Path, holdings: dict) -> tuple[int, dict]:
    listed = ", ".join(f"{ticker} {qty}" for ticker, qty in sorted(holdings.items()))
    order_phase.post_line_once(STATE_DIR, f"US Trend Desk FLAT {identity['session_date']} "
                                          f"final positions: {listed}")
    plan["flatten"].update(active=False, result="not_flat")
    return halt_now(identity, folder, "UNRESOLVED: flatten incomplete at the session close")


def flatten_step(identity: dict, plan: dict, folder: Path, config, now: datetime,
                 positions_doc: dict) -> tuple[int, dict]:
    """After every confirmation: flat, retry with a claimed leg, or wait, until the close."""
    flatten = plan["flatten"]
    flatten["cancel_rounds"] = 0
    holdings = flatten_ladder.holdings(positions_doc, config.account_id)
    if not holdings:
        order_phase.post_line_once(STATE_DIR, f"US Trend Desk FLAT {identity['session_date']} "
                                              "final positions: none")
        flatten.update(active=False, result="flat")
        return finish_live(identity, plan, folder)
    flatten["holdings"] = dict(holdings)
    step = flatten_ladder.next_leg(now, datetime.fromisoformat(flatten["close"]),
                                   flatten["settings"], flatten["attempt"])
    if step is None:
        return flatten_incomplete(identity, plan, folder, holdings)
    flatten["mode"] = step["kind"]
    if step["retry_after"] is None and step["kind"] == "market" and flatten.get("market_sent"):
        # Another market attempt only after a pause, never in a tight loop.
        step["retry_after"] = min(
            now + timedelta(seconds=int(flatten["settings"]["check_after_seconds"])),
            datetime.fromisoformat(flatten["close"]))
    if step["retry_after"] is not None:
        return wait_step(identity, plan, folder, now,
                         seconds=(step["retry_after"] - now).total_seconds())
    return quote_step(identity, plan, folder, now, config)


def quote_step(identity: dict, plan: dict, folder: Path, now: datetime, config) -> tuple[int, dict]:
    flatten = plan["flatten"]
    flatten["attempt"] = int(flatten["attempt"]) + 1
    tickers = sorted(flatten["holdings"])
    if flatten.get("mode") == "market":
        flatten["market_sent"] = True
    item = request(folder, f"flatten_quote_{flatten['attempt']}", "quote_market_snapshot",
                   {"code_list": [f"US.{ticker}" for ticker in tickers]}, now)
    return 0, queue(plan, "flatten_quote", [item], folder)


def append_flatten_legs(identity: dict, folder: Path, legs: list[dict]) -> None:
    path = folder / "flatten_legs.json"
    prior = read_json(path, default={}) if path.exists() else None
    doc = prior if isinstance(prior, dict) else {"session_date": identity["session_date"],
                                                 "run": identity["run"], "legs": []}
    doc["legs"] = list(doc.get("legs") or []) + legs
    automation_run.atomic_json(path, doc)


def flatten_place(identity: dict, plan: dict, folder: Path, config, now: datetime) -> tuple[int, dict]:
    flatten = plan["flatten"]
    doc = response(plan, f"flatten_quote_{flatten['attempt']}")
    tickers = sorted(flatten["holdings"])
    quotes = market_data.parse_snapshot(doc, tickers)
    absent = [t for t in tickers if not isinstance((quotes.get(t) or {}).get("last_price"), (int, float))]
    if absent:
        raise MissingData("missing: flatten quote for " + ", ".join(absent))
    ledger = _state_doc("ledger.json")
    planned = order_phase.plan_flatten_legs(identity, flatten["holdings"], ledger, quotes, STATE_DIR,
                                            config, now, attempt=flatten["attempt"],
                                            kind=flatten["mode"], settings=flatten["settings"])
    if planned["halts"]:
        halt_now(identity, folder, "; ".join(planned["halts"]))
    if not planned["actions"]:
        halt_now(identity, folder, "UNRESOLVED: no flatten leg could be planned")
    append_flatten_legs(identity, folder, planned["legs"])
    for line in planned.get("notices", []):
        order_phase.post_line_once(STATE_DIR, line)
    op = plan.setdefault("order_phase", {})
    op["actions"] = op.get("actions", []) + planned["actions"]
    return 0, send_phase(plan, folder, now, planned["actions"], "orders")


def flatten_wait_step(identity: dict, plan: dict, folder: Path, config, now: datetime) -> tuple[int, dict]:
    flatten = plan["flatten"]
    target = datetime.fromisoformat(flatten["retry_after"])
    if now < target:
        _pause((target - now).total_seconds())
        now = utc_now()
    if now < target:
        return wait_step(identity, plan, folder, now, seconds=(target - now).total_seconds())
    if now >= datetime.fromisoformat(flatten["close"]):
        return flatten_incomplete(identity, plan, folder, flatten.get("holdings") or {})
    if flatten.get("mode") in ("limit", "market"):
        return quote_step(identity, plan, folder, now, config)
    return start_confirm(identity, plan, folder, now, final=True)


def finish_live(identity: dict, plan: dict, folder: Path) -> tuple[int, dict]:
    plan["phase"] = "finished"
    automation_run.atomic_json(folder / "capture_plan.json", plan)
    code, result = invoke("finish", identity)
    out = {**identity, "status": result.get("status", "missing"), "finish": result,
           "finish_exit_code": code, "exit_code": code, "checker_command": command("check", identity)}
    return code, out


def _decisions(folder: Path) -> dict:
    out = {}
    for path in sorted(folder.glob("decision-*.json")):
        doc = read_json(path)
        if isinstance(doc, dict) and isinstance(doc.get("approval_id"), str):
            out[doc["approval_id"]] = doc["decision"]
    return out


def approval_step(identity: dict, plan: dict, folder: Path, config, now: datetime,
                  approve: str | None, deny: str | None, code: str | None) -> tuple[int, dict]:
    doc = read_json(folder / "supervised.json")
    if not isinstance(doc, dict) or not isinstance(doc.get("tickets"), list):
        raise MissingData("missing: supervised approval list")
    tickets = {t["approval_id"]: t for t in doc["tickets"] if isinstance(t, dict)}
    choice = approve or deny
    if choice:
        if choice not in tickets:
            raise MissingData("refused: approval id is not in this paused run")
        if approve:
            expected = order_phase.approval_code(identity, approve)
            if not code or not hmac.compare_digest(str(code), expected):
                raise MissingData("refused: wrong approval code for this ticket")
        path = folder / f"decision-{choice}.json"
        try:
            with path.open("x", encoding="utf-8") as stream:
                json.dump({"approval_id": choice, "decision": "approve" if approve else "deny",
                           "decided_at": now.isoformat()}, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            raise MissingData("refused: this ticket was already decided") from None
    decisions = _decisions(folder)
    undecided = [aid for aid in tickets if aid not in decisions]
    if undecided:
        plan.update(phase="approval", requests=[])
        automation_run.atomic_json(folder / "capture_plan.json", plan)
        return 0, {**identity, "status": "approval_required",
                   "tickets": [tickets[aid] for aid in undecided],
                   "next_command": command("advance", identity),
                   "checker_command": command("check", identity)}
    denied = sorted(aid for aid, decision in decisions.items() if decision == "deny")
    if denied:
        ledger = _state_doc("ledger.json")
        ledger["pending_orders"] = [o for o in ledger.get("pending_orders", [])
                                    if o.get("approval_id") not in denied]
        automation_run.atomic_json(STATE_DIR / "ledger.json", ledger)
    op = plan["order_phase"]
    awaiting = op.get("awaiting") if op.get("awaiting") is not None else op.get("actions", [])
    approved = [a for a in awaiting
                if a["kind"] != "place" or decisions.get(a["approval_id"]) == "approve"]
    op["denied"] = denied
    op["actions"] = op.get("actions", []) + approved
    op.pop("awaiting", None)
    if approved:
        return 0, send_phase(plan, folder, now, approved, "orders")
    return start_confirm(identity, plan, folder, now, final=False)


def _truncated_failure(failure: dict) -> bool:
    if failure.get("error_kind") == "truncated-reply":
        return True
    text = str(failure.get("error") or "")
    if "Expecting" in text and ("char" in text or "column" in text):
        return True
    # A saved read-only reply that failed the envelope checks is the same zero-action case:
    # no order can exist, and the same raw bytes are all the replay reads.
    return text.startswith(("missing: raw broker reply", "missing: paper order history",
                            "missing: incomplete paper order row",
                            "refused: conflicting broker account in order history"))


def recover_truncated_capture(identity: dict, plan: dict, folder: Path, config, now: datetime) -> None:
    """Resume a zero-action run whose only failure was reading a half-written raw reply.

    The broker writes nothing for this run (no ticket, no cancel, no claim), so replaying
    the read-only confirmation cannot duplicate an order. Anything else stays a hard stop.
    """
    failure = read_json(folder / "capture_failed.json")
    if not isinstance(failure, dict) or not _truncated_failure(failure):
        raise MissingData("refused: capture already failed; no replay")
    if (plan.get("order_phase") or {}).get("actions"):
        raise MissingData("refused: capture failed after order actions; no replay")
    claims = order_phase.claims_dir(STATE_DIR, identity)
    if claims.is_dir() and any(claims.glob("*.json")):
        raise MissingData("refused: capture failed with order claims; no replay")
    artifact = _state_doc("approved_orders.json")
    if artifact.get("tickets") or artifact.get("cancels"):
        raise MissingData("refused: capture failed on a run with orders; no replay")
    requests = plan.get("requests") or []
    if any(item.get("send") for item in requests):
        raise MissingData("refused: capture failed with a pending send; no replay")
    for item in requests:
        doc = read_reply(Path(item["save_to"]))
        if not isinstance(doc, dict) or market_data.classify_mcp_error(doc) != "ok":
            raise MissingData("refused: raw reply is not a successful read; no replay")
    marker = folder / "capture_failed.recovered.json"
    index = 1
    while marker.exists():
        index += 1
        marker = folder / f"capture_failed.recovered-{index}.json"
    os.replace(folder / "capture_failed.json", marker)
    entry = {"at": now.isoformat(), "error": failure.get("error"), "marker": marker.name}
    plan.setdefault("capture_recoveries", []).append(entry)
    plan["capture_recovery"] = entry
    plan["reuse_run_positions"] = True
    automation_run.atomic_json(folder / "capture_plan.json", plan)


def advance(identity: dict, folder: Path, config, now: datetime, args=None) -> tuple[int, dict]:
    plan = read_json(folder / "capture_plan.json")
    if plan.get("identity") != identity:
        raise MissingData("missing: matching capture plan")
    if (folder / "completed.json").exists():
        raise MissingData("refused: work already attempted; no replay")
    if (folder / "capture_failed.json").exists():
        recover_truncated_capture(identity, plan, folder, config, now)
    phase = plan.get("phase")
    if (folder / "work_started.json").exists() and phase in (None, "executing"):
        raise MissingData("refused: work already attempted; no replay")
    if not consume(plan, folder, config, now):
        return 0, queue(plan, plan["phase"], plan["requests"], folder)
    phase = plan["phase"]
    if phase == "account":
        plan["account"] = account_row(response(plan, "account"), config)
        return 0, queue(plan, "broker", broker_requests(plan, folder, now), folder)
    if phase in ("broker", "refresh"):
        normalize_broker(plan, utc_now(), config)
        if phase == "broker":
            return 0, queue(plan, "market", market_requests(plan, folder, utc_now(), config), folder)
    elif phase == "market":
        plan["snapshot_path"] = str(save_market(plan, config))
        now = utc_now()
        try:
            broker_snapshot._fresh_stamp(plan["broker_stamp"], now, config)
        except MissingData:
            for name in ("cash", "positions"):
                plan["responses"].pop(name, None)
            # New filenames prevent a response from the earlier pair being reused.
            requests = broker_requests(plan, folder, now)
            for item in requests:
                item["save_to"] = str(folder / f"refresh-{item['name']}-1.json")
            return 0, queue(plan, "refresh", requests, folder)
    elif phase in ("orders", "cancels"):
        record_send_replies(identity, plan)
        awaiting = plan["order_phase"].get("awaiting") or []
        if phase == "orders" and awaiting:
            # Any exits in this run were queued before the pause; only entries wait for a code.
            tickets = [{"approval_id": a["approval_id"], "ticker": a["ticker"],
                        "code": order_phase.approval_code(identity, a["approval_id"])}
                       for a in awaiting]
            return approval_required(identity, plan, folder, tickets)
        return start_confirm(identity, plan, folder, utc_now(), final=phase == "cancels")
    elif phase == "approval":
        return approval_step(identity, plan, folder, config, utc_now(),
                             getattr(args, "approve", None), getattr(args, "deny", None),
                             getattr(args, "code", None))
    elif phase == "confirm":
        return confirm_step(identity, plan, folder, config, utc_now())
    elif phase == "flatten_wait":
        return flatten_wait_step(identity, plan, folder, config, utc_now())
    elif phase == "flatten_quote":
        return flatten_place(identity, plan, folder, config, utc_now())
    else:
        raise MissingData("missing: recognized capture phase")
    plan["phase"] = "executing"
    automation_run.atomic_json(folder / "capture_plan.json", plan)
    code, out = execute(identity, Path(plan["raw_dir"]), Path(plan["snapshot_path"]), config,
                        finish=not live_order(identity))
    if code != 0 or not live_order(identity):
        return code, out
    return orders_phase(identity, plan, folder, config, utc_now())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "advance", "check"))
    parser.add_argument("--run", required=True, choices=local_ops.RUN_ORDER)
    parser.add_argument("--session-date", type=date.fromisoformat)
    parser.add_argument("--supervised", action="store_true", help="pause for per-ticket owner approval")
    parser.add_argument("--approve", default=None, help="approval id to approve while paused")
    parser.add_argument("--deny", default=None, help="approval id to deny while paused")
    parser.add_argument("--code", default=None, help="per-ticket approval code shown at the pause")
    args = parser.parse_args(argv)
    if args.action != "start" and args.session_date is None:
        parser.error("advance/check require the returned --session-date")
    if args.action == "start" and args.session_date is not None:
        parser.error("scheduled start uses the actual occurrence, not an override")
    if args.approve and args.deny:
        parser.error("--approve and --deny are exclusive")
    if args.action == "start" and (args.approve or args.deny):
        parser.error("--approve/--deny belong to advance")
    if args.action == "check" and (args.approve or args.deny or args.supervised):
        parser.error("--supervised/--approve/--deny belong to start/advance")
    identity = None
    try:
        user_environment(args.run)
        config = load_config()
        schedule = local_ops.load_schedule()
        now = utc_now()
        day = args.session_date or local_ops.session_day_for(args.run, now, schedule)
        mode = local_ops.mode_for(args.run, day, schedule)
        identity = {"run": args.run, "session_date": day.isoformat(), "mode": mode}
        if args.run in automation_run.ORDER_RUNS and mode == "live" and not config.account_confirmed:
            raise MissingData("refused: accounts.competition_account_id is unconfirmed")
        os.environ["FTSD_SESSION_DATE"] = day.isoformat()
        folder = STATE_DIR / "run_records" / day.isoformat() / args.run / mode
        if args.action == "check":
            code, out = invoke("check-result", identity)
        elif args.action == "start":
            if not local_ops.is_trading_day(day, config.strategy):
                code, out = 0, {**identity, "status": "unscheduled", "exit_code": 0}
            else:
                code, out = invoke("begin", identity)
                if code == 0 and out.get("status") == "admitted":
                    if (STATE_DIR / "CONTROL.md").read_text(encoding="utf-8").strip() != "RUN":
                        raise MissingData("missing: RUN control state; capture stopped")
                    plan = {"identity": identity, "raw_dir": out["raw_dir"],
                            "supervised": bool(args.supervised)}
                    out = queue(plan, "account", [request(folder, "account", "sim_trade_account_list", {}, now)], folder)
        else:
            code, out = advance(identity, folder, config, now, args)
    except (OSError, ValueError, KeyError, TypeError, MissingData) as exc:
        code, out = 1, {"status": "missing", "exit_code": 1,
                        "error": automation_run.safe_error(str(exc))}
        if isinstance(exc, json.JSONDecodeError):
            out["error_kind"] = "truncated-reply"
        if identity:
            out.update(identity, checker_command=command("check", identity))
            folder = STATE_DIR / "run_records" / identity["session_date"] / args.run / identity["mode"]
            if args.action != "check" and (folder / "started.json").exists():
                try:
                    with (folder / "capture_failed.json").open("x", encoding="utf-8") as stream:
                        json.dump(out, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                except FileExistsError:
                    pass
                except OSError:
                    out["marker_error"] = "missing: durable capture failure marker"
                # The checker reads result.json; without it the real error is hidden.
                if not (folder / "result.json").exists() and not (folder / "completed.json").exists():
                    automation_run.atomic_json(folder / "result.json", {**out, "status": "failed"})
    if identity and out.get("status") != "unscheduled":
        out.setdefault("checker_command", command("check", identity))
    out["exit_code"] = code
    print(json.dumps(out, indent=2, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
