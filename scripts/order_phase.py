"""Relay-built order phase: claims, exact remarks, independent broker confirmation.

Python decides every request; the agent only relays it and saves the raw reply. Nothing the
agent saves is trusted: each send is claimed before the relay (exactly once) and confirmed
against paged broker history plus positions. Partial fills and orders still working are normal
states; only identity, time, duplicate, pagination or position integrity failures raise HALT.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import flatten_ladder
import order_executor
from desk_common import MissingData, read_json, ts_sgt
from order_reports import _number, _order_id, _quantity, normalize_status

PREFIX = "US-TREND"
WORKING = {"WAITING_SUBMIT", "SUBMITTING", "SUBMITTED", "CANCELLING_PART", "CANCELLING_ALL"}
TERMINAL = {"FILLED_ALL", "CANCELLED_ALL", "CANCELLED_PART", "FAILED", "DELETED"}
SKEW = timedelta(seconds=300)
MAX_PAGES = 20
REPLY_KEYS = {"ret_code", "ret_msg", "data", "error"}
PAGE_KEYS = {"ret_code", "ret_msg", "data", "pagination", "error"}
ROW_KEYS = ("order_id", "status", "qty", "cum_qty", "price", "side", "symbol", "text", "order_type",
            "order_trade_time_type", "create_time", "update_time")


def run_key(identity: dict) -> str:
    return f"{identity['session_date']}:{identity['run']}"


def remark(identity: dict, approval_id: str) -> str:
    text = f"{PREFIX} {run_key(identity)} {approval_id}"
    if len(text.encode("utf-8")) > 100:
        raise ValueError("missing: order remark over 100 bytes")
    return text


def approval_code(identity: dict, approval_id: str) -> str:
    return hashlib.sha256(f"{run_key(identity)}|{approval_id}".encode("utf-8")).hexdigest()[:6]


def claims_dir(state: Path, identity: dict) -> Path:
    return Path(state) / "orders" / "claims" / identity["session_date"] / identity["run"]


def claim_path(state: Path, identity: dict, kind: str, key: str) -> Path:
    return claims_dir(state, identity) / f"{kind}-{key}.json"


def read_claims(state: Path, identity: dict) -> dict[tuple[str, str], dict]:
    out = {}
    folder = claims_dir(state, identity)
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.json")):
        doc = read_json(path)
        if not isinstance(doc, dict) or doc.get("kind") not in ("place", "cancel"):
            continue
        key = doc.get("approval_id") if doc["kind"] == "place" else doc.get("order_id")
        if isinstance(key, str) and key:
            out[(doc["kind"], key)] = doc
    return out


def write_claim(path: Path, doc: dict) -> None:
    """Claim before sending: a second process or a replay can never pass this point."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(doc, handle, indent=2, default=str)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def send_request(arguments: dict) -> dict:
    return {"tool": "mcp__moomoo__sim_trade_input_order", "arguments": arguments, "send": True}


def plan_actions(identity: dict, artifact: dict, ledger: dict, state: Path, config, now: datetime, *,
                 held: dict | None = None) -> dict:
    """One claimed send per ready ticket. Previously claimed tickets are never re-sent.

    Entries wait for the owner's per-ticket code. An exit needs no code: it may only reduce an
    existing long, never more than the broker-confirmed holding (the excess is clamped and
    reported), and a leg that is wrong-side, not held or non-positive is refused on its own.
    """
    claims = read_claims(state, identity)
    actions, halts, refused, notices = [], [], [], []
    ready = [t for t in artifact.get("tickets", []) if isinstance(t, dict) and t.get("status") == "ready"]
    for ticket in ready:
        aid = ticket.get("approval_id")
        if not isinstance(aid, str) or not aid:
            halts.append("UNRESOLVED: ready ticket without approval id")
            continue
        if ("place", aid) in claims:
            continue
        order = next((o for o in ledger.get("pending_orders", []) if o.get("approval_id") == aid), None)
        if order is None:
            halts.append(f"UNRESOLVED: ticket {aid} is not a recorded pending order")
            continue
        if (order.get("session_date") != identity["session_date"] or order.get("run") != identity["run"]
                or any(order.get(k) != ticket.get(k) for k in ("ticker", "side", "shares", "limit_price"))):
            halts.append(f"UNRESOLVED: ticket {aid} differs from the recorded pending order")
            continue
        is_exit = order.get("intent") == "EXIT"
        shares = int(ticket["shares"])
        sent = shares
        if is_exit and not isinstance(held, dict):
            halts.append("missing: broker-confirmed holding for exit")
            continue
        if is_exit:
            reason, available = exit_problem(ticket, order, ledger, held)
            if reason:
                refused.append({"approval_id": aid, "ticker": ticket.get("ticker"),
                                "side": ticket.get("side"), "shares": shares,
                                "session_date": identity["session_date"], "run": identity["run"],
                                "reason": reason})
                notices.append(f"US Trend Desk EXIT REFUSED {ticket.get('ticker')} "
                               f"{ticket.get('side')} {shares}: {reason} (approval {aid})")
                continue
            if shares > available:
                sent = available
                notices.append(f"US Trend Desk EXIT CLAMP {ticket['ticker']} SELL clamped from "
                               f"{shares} to {sent} (approval {aid})")
        try:
            args = order_executor.order_ticket(
                {"ticker": ticket["ticker"], "side": ticket["side"], "shares": sent,
                 "limit_price": ticket["limit_price"], "approval_id": aid,
                 "test_fire": bool(ticket.get("test_fire"))}, config,
                remark=remark(identity, aid))["args"]
        except (KeyError, TypeError, ValueError) as exc:
            halts.append(f"UNRESOLVED: ticket {aid} cannot be relayed ({exc})")
            continue
        if args["acc_id"] != config.account_id:
            halts.append(f"UNRESOLVED: ticket {aid} targets another account")
            continue
        doc = {"kind": "place", "approval_id": aid, "ticker": ticket["ticker"], "side": ticket["side"],
               "shares": sent, "limit_price": ticket["limit_price"], "intent": order.get("intent"),
               "session_date": identity["session_date"], "run": identity["run"],
               "issued_at": now.isoformat(), "remark": args["text"],
               "request": send_request(args), "test_fire": bool(ticket.get("test_fire"))}
        if sent != shares:
            doc["clamped_from"] = shares
        try:
            write_claim(claim_path(state, identity, "place", aid), doc)
        except FileExistsError:
            continue
        if is_exit:
            notices.append(f"US Trend Desk EXIT SENT {ticket['ticker']} SELL {sent} "
                           f"limit {ticket['limit_price']} (approval {aid})")
        actions.append({"kind": "place", "key": aid, "approval_id": aid, "ticker": ticket["ticker"],
                        "remark": args["text"], "claim": doc, "request": doc["request"],
                        "exit": is_exit})
    return {"actions": actions, "halts": halts, "refused": refused, "notices": notices}


def exit_problem(ticket: dict, order: dict, ledger: dict, held: dict) -> tuple[str | None, int]:
    """(refusal reason, broker-confirmed sellable qty) for an exit ticket; no reason means send."""
    if ticket.get("side") != "SELL":
        return "wrong-side: an exit must sell", 0
    shares = ticket.get("shares")
    if type(shares) is not int or shares <= 0:
        return "non-positive quantity", 0
    positions = [p for p in ledger.get("positions", [])
                 if p.get("trade_id") == order.get("trade_id") and p.get("ticker") == ticket.get("ticker")]
    if len(positions) != 1:
        return f"not held: {len(positions)} matching ledger positions", 0
    available = held.get(ticket["ticker"], 0)
    if type(available) is not int or available <= 0:
        return "not held: broker shows no shares", 0
    return None, min(available, int(positions[0].get("shares") or 0))


def plan_flatten_legs(identity: dict, holdings: dict, ledger: dict, quotes: dict, state: Path,
                      config, now: datetime, *, attempt: int, kind: str,
                      settings: dict) -> dict:
    """One claimed retry order per remaining holding: a deeper limit, or the market remainder."""
    actions, halts, legs, notices = [], [], [], []
    if kind not in ("limit", "market"):
        return {"actions": [], "halts": [f"refused: unknown flatten leg kind {kind!r}"], "legs": []}
    for ticker in sorted(holdings):
        qty = int(holdings[ticker])
        positions = [p for p in ledger.get("positions", []) if p.get("ticker") == ticker]
        if len(positions) != 1:
            halts.append(f"UNRESOLVED: {ticker} broker holding has {len(positions)} ledger positions")
            continue
        if qty <= 0:
            halts.append(f"UNRESOLVED: {ticker} non-positive flatten quantity")
            continue
        pos = positions[0]
        if int(pos.get("shares") or 0) <= 0:
            halts.append(f"UNRESOLVED: {ticker} ledger position is not a long")
            continue
        qty = min(qty, int(pos["shares"]))
        aid = f"{identity['session_date']}-{identity['run']}-{ticker}-flatten-a{attempt}"
        if claim_path(state, identity, "place", aid).exists():
            continue
        last = (quotes.get(ticker) or {}).get("last_price")
        if not isinstance(last, (int, float)) or last <= 0:
            halts.append(f"missing: quote for {ticker}")
            continue
        limit_price = flatten_ladder.leg_limit(last, config, settings, attempt) if kind == "limit" else None
        order = {"ticker": ticker, "side": "SELL", "shares": qty, "limit_price": limit_price,
                 "approval_id": aid, "order_type": kind, "test_fire": bool(pos.get("test_fire"))}
        verdict = order_executor.check_order({**order, "account_id": config.account_id}, config, last, now,
                                             dry_run=False, allow_market=True)
        if not verdict.allowed:
            halts.append(f"UNRESOLVED: flatten {ticker} refused: {verdict.reason}")
            continue
        try:
            args = order_executor.order_ticket(order, config, remark=remark(identity, aid))["args"]
        except (KeyError, TypeError, ValueError) as exc:
            halts.append(f"UNRESOLVED: flatten {ticker} cannot be relayed ({exc})")
            continue
        if args["acc_id"] != config.account_id:
            halts.append(f"UNRESOLVED: flatten {ticker} targets another account")
            continue
        doc = {"kind": "place", "approval_id": aid, "ticker": ticker, "side": "SELL", "shares": qty,
               "limit_price": limit_price, "order_type": kind,
               "session_date": identity["session_date"], "run": identity["run"],
               "issued_at": now.isoformat(), "remark": args["text"],
               "request": send_request(args), "test_fire": order["test_fire"],
               "trade_id": pos["trade_id"], "flatten_attempt": attempt}
        try:
            write_claim(claim_path(state, identity, "place", aid), doc)
        except FileExistsError:
            continue
        legs.append({"approval_id": aid, "trade_id": pos["trade_id"], "ticker": ticker, "side": "SELL",
                     "shares": qty, "order_type": kind, "limit_price": limit_price,
                     "issued_at": now.isoformat(), "remark": args["text"], "attempt": attempt})
        notices.append(f"US Trend Desk EXIT SENT {ticker} SELL {qty} {kind} (approval {aid})")
        actions.append({"kind": "place", "key": aid, "approval_id": aid, "ticker": ticker,
                        "remark": args["text"], "claim": doc, "request": doc["request"],
                        "exit": True})
    return {"actions": actions, "halts": halts, "legs": legs, "notices": notices}


def cancel_action(identity: dict, state: Path, order_id: str, target: dict, reason: str,
                  now: datetime, config) -> dict | None:
    key = str(order_id)
    if claim_path(state, identity, "cancel", key).exists():
        return None
    args = order_executor.cancel_ticket(key, config)["args"]
    doc = {"kind": "cancel", "order_id": key, "approval_id": target.get("approval_id"),
           "ticker": target.get("ticker"), "reason": reason, "session_date": identity["session_date"],
           "run": identity["run"], "issued_at": now.isoformat(),
           "request": {"tool": "mcp__moomoo__sim_trade_cancel_order", "arguments": args, "send": True}}
    try:
        write_claim(claim_path(state, identity, "cancel", key), doc)
    except FileExistsError:
        return None
    return {"kind": "cancel", "key": key, "approval_id": target.get("approval_id"),
            "order_id": key, "ticker": target.get("ticker"), "reason": reason,
            "claim": doc, "request": doc["request"]}


def assert_raw_reply(doc, allowed: set[str] = REPLY_KEYS) -> None:
    """Reject alias keys or wrapper fields that a real Moomoo reply never carries."""
    if not isinstance(doc, dict):
        raise MissingData("missing: raw broker reply object")
    if any(key not in allowed for key in doc):
        raise MissingData("missing: raw broker reply was rewritten")
    if type(doc.get("ret_code")) is not int:
        raise MissingData("missing: raw broker reply lacks ret_code")


def reply_state(doc: dict) -> tuple[bool, str | None, str | None]:
    """(success, order_id, error text) from a saved send reply; never proof of anything."""
    assert_raw_reply(doc)
    data = doc.get("data")
    if isinstance(data, dict) and any(key not in {"order_id"} for key in data):
        raise MissingData("missing: raw broker reply was rewritten")
    order_id = None
    if isinstance(data, dict):
        raw = data.get("order_id")
        if isinstance(raw, str) and raw.strip():
            order_id = raw.strip()
        elif type(raw) is int and raw > 0:
            order_id = str(raw)
    error = doc.get("ret_msg") if doc.get("ret_code") != 0 else None
    return doc.get("ret_code") == 0 and not doc.get("error"), order_id, error


def page_pagination(doc: dict) -> dict:
    """Pagination is top-level in the tool's reply; `data.pagination` is the one tolerated
    variant (a saved reply that nested it). Exactly one location, nothing else moved."""
    data = doc.get("data")
    if not isinstance(data, dict):
        raise MissingData("missing: paper order history page without orders")
    top, nested = doc.get("pagination"), data.get("pagination")
    if (top is None) == (nested is None):
        raise MissingData("missing: paper order history pagination")
    if nested is not None and any(key not in {"orders", "pagination"} for key in data):
        raise MissingData("missing: paper order history page envelope was rewritten")
    return top if nested is None else nested


def parse_page(doc: dict, account: str) -> dict:
    assert_raw_reply(doc, PAGE_KEYS)
    if doc["ret_code"] != 0 or doc.get("error"):
        raise MissingData("missing: paper order history page failed")
    data = doc.get("data")
    pagination = page_pagination(doc)
    if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
        raise MissingData("missing: paper order history page without orders")
    if not isinstance(pagination, dict) or type(pagination.get("has_more")) is not bool:
        raise MissingData("missing: paper order history pagination")
    if any(key not in {"has_more", "next_key"} for key in pagination):
        raise MissingData("missing: paper order history pagination was rewritten")
    for part in (doc, data):
        for key in ("acc_id", "account_id"):
            if key in part and str(part[key]) != account:
                raise MissingData("refused: conflicting broker account in order history")
    rows = data["orders"]
    for row in rows:
        if not isinstance(row, dict) or any(key not in row for key in ROW_KEYS):
            raise MissingData("missing: incomplete paper order row")
        if row.get("market") is not None and row["market"] != 2:
            raise MissingData("UNRESOLVED: non-US order row")
        for key in ("acc_id", "account_id"):
            if key in row and str(row[key]) != account:
                raise MissingData("refused: order row from another account")
    return {"rows": rows, "has_more": pagination["has_more"], "next_key": pagination.get("next_key")}


def parse_positions(doc: dict, account: str) -> dict:
    assert_raw_reply(doc)
    if doc["ret_code"] != 0 or doc.get("error"):
        raise MissingData("missing: paper positions query failed")
    data = doc.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("positions"), list):
        raise MissingData("missing: paper positions list")
    for row in data["positions"]:
        if not isinstance(row, dict):
            raise MissingData("missing: invalid paper position row")
        for key in ("acc_id", "account_id"):
            if key in row and str(row[key]) != account:
                raise MissingData("refused: position row from another account")
    return doc


def _micros(raw) -> datetime:
    return datetime.fromtimestamp(float(_number(raw, "broker timestamp") / 1000000), timezone.utc)


def _row_identity(row: dict, claim: dict, fetched: datetime) -> str:
    """An empty string when the row matches the intent, else the failure field."""
    try:
        _order_id(row.get("order_id"))
    except ValueError:
        return "order id"
    args = claim["request"]["arguments"]
    if row.get("symbol") != "US." + claim["ticker"]:
        return "symbol"
    if row.get("side") != order_executor.SIDE[claim["side"]]:
        return "side"
    if _quantity(row.get("qty"), "qty") != claim["shares"]:
        return "quantity"
    if row.get("order_type") != args["order_type"]:
        return "order type"
    if row.get("order_trade_time_type") != order_executor.INTRADAY_ONLY:
        return "trade time type"
    if args["order_type"] == order_executor.ORDER_TYPE_LIMIT:
        if _number(row.get("price"), "price") != _number(claim["limit_price"], "limit"):
            return "price"
    issued = datetime.fromisoformat(claim["issued_at"])
    if issued.tzinfo is None:
        return "claim time"
    created, updated = _micros(row.get("create_time")), _micros(row.get("update_time"))
    if (created < issued - SKEW or created > fetched or updated < created or updated > fetched + SKEW):
        return "create/update time"
    return ""


def classify_row(row: dict) -> dict:
    try:
        status = normalize_status(row.get("status"))
    except ValueError as exc:
        raise MissingData("missing: documented simulated broker status") from exc
    qty = _quantity(row.get("qty"), "qty")
    filled = _quantity(row.get("cum_qty"), "cum_qty")
    if qty <= 0 or filled > qty:
        raise MissingData("UNRESOLVED: invalid order quantity")
    contradiction = ((status == "FILLED_ALL" and filled != qty)
                     or (status in ("FILLED_PART", "CANCELLED_PART") and not 0 < filled < qty)
                     or (status in ("CANCELLED_ALL", "FAILED", "DELETED") and filled != 0)
                     or (status in WORKING and filled == qty))
    if contradiction:
        raise MissingData("UNRESOLVED: nonterminal or contradictory status/cum_qty")
    price = None
    if filled:
        price = float(_number(row.get("avg_fill_price"), "avg_fill_price"))
        if price <= 0:
            raise MissingData("missing: invalid avg_fill_price")
    return {"status": status, "qty": qty, "filled": filled, "remaining": qty - filled,
            "avg_fill_price": price, "terminal": status in TERMINAL, "working": status in WORKING}


def texts_for(approval_id: str, order: dict | None, identity: dict) -> set[str]:
    """Exact remark for the order's own run plus the legacy forms earlier builders wrote."""
    texts = {approval_id, "TEST_FIRE " + approval_id}
    runs = [(identity["session_date"], identity["run"])]
    if order and order.get("session_date") and order.get("run"):
        runs.append((order["session_date"], order["run"]))
    for session, run in runs:
        exact = remark({"session_date": session, "run": run}, approval_id)
        texts.update({exact, "TEST_FIRE " + exact})
    return texts


def match_and_classify(identity: dict, ledger: dict, claims: dict, rows: list[dict],
                       account: str, fetched: datetime, *, cancel_working_entries: bool = False) -> dict:
    """Match claimed sends to broker rows and decide cancels; never guesses."""
    halts: list[str] = []
    seen: dict[str, dict] = {}
    by_text: dict[str, list[dict]] = {}
    for row in rows:
        for key in ("acc_id", "account_id"):
            if key in row and str(row[key]) != account:
                halts.append("refused: order row from another account")
        oid = _order_id(row.get("order_id"))
        if oid in seen:
            halts.append("UNRESOLVED: duplicate order id in broker history")
            continue
        seen[oid] = row
        by_text.setdefault(row.get("text"), []).append(row)

    place_claims = {k[1]: v for k, v in claims.items() if k[0] == "place"}
    cancel_claims = {k[1]: v for k, v in claims.items() if k[0] == "cancel"}
    pending_orders = {o.get("approval_id"): o for o in ledger.get("pending_orders", [])
                      if isinstance(o, dict) and o.get("approval_id")}
    ours = {aid: texts_for(aid, pending_orders.get(aid), identity)
            for aid in set(place_claims) | set(pending_orders)}
    known_texts = {text for texts in ours.values() for text in texts}
    current_prefix = PREFIX + " " + run_key(identity) + " "
    for text, matches in by_text.items():
        if text in known_texts and len(matches) > 1:
            halts.append("UNRESOLVED: ambiguous approval match in broker history")
        if isinstance(text, str) and text.startswith(current_prefix) and text not in known_texts:
            halts.append("UNRESOLVED: broker order carries this run's remark but no claim")

    outcomes: dict[str, dict] = {}
    pending, cancels = [], []
    for aid, texts in ours.items():
        matches = [row for text in texts for row in by_text.get(text, [])]
        if len(matches) > 1:
            continue
        if not matches:
            if aid in place_claims:
                halts.append(f"UNRESOLVED: claimed order {aid} has no broker row; no resend")
            elif (pending_orders.get(aid) or {}).get("session_date") != identity["session_date"]:
                halts.append(f"UNRESOLVED: working order {aid} vanished from broker history")
            continue
        row = matches[0]
        claim = place_claims.get(aid)
        if claim is not None:
            problem = _row_identity(row, claim, fetched)
            if problem:
                halts.append(f"UNRESOLVED: broker order for {aid} differs from intent ({problem})")
                continue
            expected = claim.get("reply_order_id") or ""
            if expected and expected != str(row["order_id"]):
                halts.append(f"UNRESOLVED: send reply order id differs from broker for {aid}")
                continue
        try:
            detail = classify_row(row)
        except MissingData as exc:
            halts.append(f"{exc} for {aid}")
            continue
        order = pending_orders.get(aid)
        detail.update(approval_id=aid, order_id=str(row["order_id"]),
                      ticker=claim["ticker"] if claim else (order or {}).get("ticker"),
                      side=claim["side"] if claim else (order or {}).get("side"), text=row.get("text"))
        outcomes[aid] = detail
        if detail["terminal"] or detail["remaining"] <= 0:
            continue
        if order is None and claim is None:
            halts.append(f"UNRESOLVED: working order {aid} is not a recorded pending order")
            continue
        prior_session = bool(order) and order.get("session_date") != identity["session_date"]
        side = claim["side"] if claim else (order or {}).get("side")
        if str(row["order_id"]) in cancel_claims:
            pending.append({**detail, "cancel": "working"})
        elif prior_session or detail["filled"] > 0:
            cancels.append({"approval_id": aid, "order_id": str(row["order_id"]),
                            "ticker": detail["ticker"], "remaining": detail["remaining"],
                            "reason": "stale" if prior_session else "partial"})
        elif cancel_working_entries and side == "BUY":
            cancels.append({"approval_id": aid, "order_id": str(row["order_id"]),
                            "ticker": detail["ticker"], "remaining": detail["remaining"],
                            "reason": "kill"})
        else:
            pending.append({**detail, "cancel": None})

    for oid, claim in cancel_claims.items():
        row = seen.get(oid)
        if row is None:
            halts.append(f"UNRESOLVED: cancel target {oid} missing from broker history")
            continue
        try:
            detail = classify_row(row)
        except MissingData as exc:
            halts.append(f"{exc} for cancel target {oid}")
            continue
        if not detail["terminal"]:
            pending.append({"approval_id": claim.get("approval_id"), "order_id": oid,
                            "ticker": claim.get("ticker"), "status": detail["status"],
                            "filled": detail["filled"], "qty": detail["qty"],
                            "remaining": detail["remaining"], "avg_fill_price": detail["avg_fill_price"],
                            "terminal": False, "working": True, "cancel": "working"})

    return {"halts": halts, "pending": pending, "cancels": cancels, "outcomes": outcomes,
            "row_count": len(rows)}


def evidence(identity: dict, account_row: dict, account: str, pages: list[dict], positions: dict,
             fetched_at: str) -> dict:
    return {**identity, "acc_id": account, "market": order_executor.US_ACCOUNT_MARKET,
            "account": account_row, "fetched_at": fetched_at,
            "orders_query": {"acc_id": account, "market": order_executor.US_ACCOUNT_MARKET},
            "order_pages": list(pages), "positions": positions}


def order_lines(classification: dict) -> list[str]:
    lines = []
    for detail in classification["outcomes"].values():
        lines.append(f"US Trend Desk ORDER {detail['ticker']} {detail['side']} {detail['qty']} "
                     f"id {detail['order_id']} status {detail['status']}")
        if detail["filled"]:
            lines.append(f"US Trend Desk FILL {detail['ticker']} {detail['side']} {detail['filled']} "
                         f"@ {detail['avg_fill_price']} id {detail['order_id']} status {detail['status']}")
    for item in classification["pending"]:
        lines.append(f"US Trend Desk WORKING {item['ticker']} {item['approval_id']} "
                     f"filled {item['filled']}/{item['qty']} id {item['order_id']} status {item['status']}")
    return lines


def post_line_once(state: Path, line: str, post=None) -> dict | None:
    """Write the marker before posting; a crash cannot turn into a duplicate message."""
    import local_ops
    post = post or local_ops.slack
    folder = Path(state) / "orders" / "slack_sent"
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(line.encode("utf-8")).hexdigest()[:24]
    marker = folder / f"{key}.json"
    try:
        handle = marker.open("x", encoding="utf-8")
    except FileExistsError:
        return None
    with handle:
        handle.write(ts_sgt(datetime.now(timezone.utc)) + "\n")
    try:
        result = post(line)
    except Exception as exc:  # noqa: BLE001 - messaging never blocks the order path
        result = {"posted": False, "error": type(exc).__name__}
    return {"text": line, **(result if isinstance(result, dict) else {"posted": bool(result)})}


def post_once(state: Path, classification: dict, post=None) -> list[dict]:
    """Post each event once; the marker is written before the message is sent."""
    posted = []
    for line in order_lines(classification):
        result = post_line_once(state, line, post)
        if result is not None:
            posted.append(result)
    return posted
