from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import local_ops
import order_phase
from automation_run import atomic_json, validate_result
from desk_common import MissingData, ts_sgt
from order_executor import (ORDER_TYPE_LIMIT, ORDER_TYPE_MARKET, SIDE, US_ACCOUNT_MARKET, reconcile,
                            trade_time_type)
from order_reports import SIM_STATUS_MAP, _number, _order_id, _quantity, match_reports, normalize_status
from trade_journal import append_decisions, append_fills, read_fills

ACCOUNT_TITLE = "Moomoo x Qoder AI Paper Trading Agent Challenge"
TERMINAL_STATUSES = ("FILLED_ALL", "CANCELLED_ALL", "CANCELLED_PART", "FAILED", "DELETED")
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError, MissingData)


def confirmed_completion(directory: Path) -> bool:
    from run_lifecycle import _read_record
    identity = {"session_date": directory.parent.parent.name, "run": directory.parent.name, "mode": "live"}
    try:
        record = _read_record(directory / "completed.json", identity, "completed")
        evidence = record["evidence"]
        reconciled = evidence["reconciliation"]
        return (all(evidence.get(k) == v and reconciled.get(k) == v for k, v in identity.items())
                and evidence.get("status") == "done" and evidence.get("exit_code") == 0
                and reconciled.get("status") == "reconciled"
                and isinstance(reconciled.get("reports"), dict)
                and isinstance(reconciled.get("broker_statuses"), dict))
    except ERRORS:
        return False


def unfinished(state: Path, current: tuple[str, str, str] | None = None) -> list[str]:
    blocked = []
    for directory in (state / "run_records").glob("*/*/live"):
        if directory.parent.name not in ("us_open", "us_mid", "us_close"):
            continue
        if not any((directory / name).exists() for name in
                   ("started.json", "work_started.json", "result.json", "completion_started.json", "completed.json")):
            continue
        if confirmed_completion(directory):
            continue
        if (current and current[:2] == (directory.parent.parent.name, directory.parent.name)
                and not any((directory / name).exists() for name in
                            ("result.json", "completion_started.json", "completed.json"))):
            try:
                if _read(directory / "work_started.json").get("actual_sgt") == current[2]:
                    continue
            except ERRORS:
                pass
        blocked.append(str(directory.relative_to(state)))
    return sorted(blocked)


def ledger_digest(state: Path) -> str:
    return hashlib.sha256((state / "ledger.json").read_bytes()).hexdigest()


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _stamp(value) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("missing: timezone in broker evidence")
    return stamp


def _micros(raw) -> datetime:
    return datetime.fromtimestamp(float(_number(raw, "broker timestamp") / 1000000), timezone.utc)


def _response(doc: dict, account: str) -> dict:
    if type(doc.get("ret_code")) is not int or doc["ret_code"] != 0 or doc.get("error"):
        raise ValueError("missing: successful simulated broker response")
    data = doc["data"]
    for part in (doc, data):
        for key in ("acc_id", "account_id"):
            if key in part and str(part[key]) != account:
                raise ValueError("refused: conflicting broker account")
    return data


def _row_report(row: dict) -> dict:
    raw = row["status"]
    key = str(raw) if type(raw) is int else raw.strip() if isinstance(raw, str) else None
    if key not in SIM_STATUS_MAP:
        raise ValueError("missing: documented simulated broker status")
    status = normalize_status(raw)
    quantity = _quantity(row["qty"], "qty")
    filled = _quantity(row["cum_qty"], "cum_qty")
    # A partially filled or still-working order is a normal pending state, not corruption.
    valid = (quantity > 0 and (
             (status == "FILLED_ALL" and filled == quantity)
             or (status == "FILLED_PART" and 0 < filled < quantity)
             or (status == "CANCELLED_PART" and 0 < filled < quantity)
             or (status in ("CANCELLED_ALL", "FAILED") and filled == 0)
             or (status in ("WAITING_SUBMIT", "SUBMITTING", "SUBMITTED") and filled == 0)))
    if not valid:
        raise ValueError("UNRESOLVED: nonterminal or contradictory status/cum_qty")
    canonical = {"order_id": row["order_id"], "status": raw, "qty": row["qty"],
                 "cum_qty": row["cum_qty"], "avg_fill_price": row.get("avg_fill_price"),
                 "text": "completion"}
    reports, _ = match_reports([canonical], ["completion"])
    return reports["completion"]


def _ticker(row: dict) -> str:
    symbol = row["symbol"]
    if not isinstance(symbol, str) or not symbol or ("." in symbol and not symbol.startswith("US.")):
        raise ValueError("missing: US broker symbol")
    return symbol.removeprefix("US.")


def _zero_action_confirmation(bundle: dict, artifact: dict, ledger: dict, identity: dict) -> bool:
    """A recovered run that submitted nothing may finish on its own capture, however old:
    the broker state it reports cannot have been changed by this run."""
    return (bundle.get("zero_action_confirmation") is True
            and artifact.get("tickets") == [] and artifact.get("cancels") == []
            and not any(o.get("session_date") == identity["session_date"]
                        and o.get("run") == identity["run"]
                        for o in ledger.get("pending_orders", [])))


def _refusals(record_dir: Path) -> dict[str, str]:
    """Exit legs the relay refused before any send, keyed by approval id, with the reason."""
    try:
        doc = _read(record_dir / "order_phase.json")
    except (OSError, ValueError):
        return {}
    out = {}
    for item in (doc.get("refused") or []) if isinstance(doc, dict) else []:
        if isinstance(item, dict) and isinstance(item.get("approval_id"), str):
            out[item["approval_id"]] = str(item.get("reason") or "refused")
    return out


def _clamped_exit(claim: dict, order: dict, row: dict) -> bool:
    """The one tolerated qty divergence: a SELL exit sent below its sealed size.

    Only the exact clamped send qualifies: same ticker and price (checked by the caller),
    claim.shares equal to the broker qty, clamp recorded from the sealed size.
    """
    try:
        clamped = claim.get("shares")
        return (claim.get("kind") == "place" and claim.get("approval_id") == order["approval_id"]
                and claim.get("session_date") == order.get("session_date")
                and claim.get("run") == order.get("run")
                and claim.get("side") == "SELL" and order.get("side") == "SELL"
                and order.get("intent") == "EXIT" and claim.get("ticker") == order["ticker"]
                and claim.get("clamped_from") == order["shares"]
                and type(clamped) is int and 0 < clamped < order["shares"]
                and _quantity(row["qty"], "qty") == clamped
                and row.get("side") == SIDE["SELL"] and _ticker(row) == order["ticker"])
    except (KeyError, TypeError, ValueError):
        return False


def plan(record_dir: Path, state: Path, logs: Path, identity: dict, config, now: datetime) -> dict:
    evidence = _read(record_dir / "result.json")
    if (any(evidence.get(k) != v for k, v in identity.items()) or evidence.get("status") != "done"
            or evidence.get("exit_code") != 0):
        raise ValueError("missing: successful matching execution result")
    day = date.fromisoformat(identity["session_date"])
    artifact = validate_result(identity["run"], "live", day, evidence["executed_at"], evidence["output"],
                               state, artifact=evidence["order_artifact"])
    if ledger_digest(state) != evidence["ledger_sha256"]:
        raise ValueError("UNRESOLVED: ledger changed since execute")
    if artifact.get("orders_allowed") is not True:
        raise ValueError("refused: not an order run")
    if ([t for t in artifact["tickets"] if t.get("status") == "ready"] != evidence["output"]["tickets"]
            or artifact["cancels"] != evidence["output"]["cancels"]):
        raise ValueError("UNRESOLVED: executable actions differ from saved intent")
    bundle = _read(record_dir / "broker_evidence.json")
    if any(bundle.get(k) != v for k, v in identity.items()):
        raise ValueError("missing: run-bound broker evidence")
    account = config.account_id
    selected = bundle["account"]
    if (not config.account_confirmed or bundle.get("acc_id") != account
            or bundle.get("market") != US_ACCOUNT_MARKET or selected.get("account_id") != account
            or selected.get("account_title") != ACCOUNT_TITLE or selected.get("account_type") != 2
            or selected.get("market_id") != US_ACCOUNT_MARKET):
        raise ValueError("refused: confirmed competition paper account required")
    if bundle.get("orders_query") != {"acc_id": account, "market": US_ACCOUNT_MARKET}:
        raise ValueError("missing: unfiltered first-page paper history query")
    fetched = _stamp(bundle["fetched_at"])
    if not _stamp(evidence["finished_at"]) <= fetched <= now:
        raise ValueError("missing: post-execution broker observation")
    stale = (now - fetched).total_seconds() > config.strategy["data"]["max_quote_age_min"] * 60
    pages = bundle.get("order_pages")
    if pages is None:
        pages = [bundle["orders"]]
    if not isinstance(pages, list) or not pages:
        raise ValueError("missing: paper order history pages")
    rows = []
    for index, doc in enumerate(pages):
        if not isinstance(doc, dict):
            raise ValueError("missing: paper order history page object")
        data = _response(doc, account)
        pagination = order_phase.page_pagination(doc)
        if not isinstance(pagination, dict) or type(pagination.get("has_more")) is not bool:
            raise ValueError("missing: paper order history pagination")
        if index < len(pages) - 1 and pagination["has_more"] is not True:
            raise ValueError("missing: paper order history pagination chain")
        if index == len(pages) - 1 and pagination["has_more"] is not False:
            raise ValueError("missing: complete paper order history; pagination is not complete")
        page_rows = data.get("orders")
        if not isinstance(page_rows, list):
            raise ValueError("missing: paper order history rows")
        rows.extend(page_rows)
    by_id, reports_by_id = {}, {}
    for row in rows:
        if not isinstance(row, dict) or any(key not in row for key in
                                            ("order_id", "status", "qty", "cum_qty", "price", "side",
                                             "symbol", "text", "order_type", "order_trade_time_type",
                                             "create_time", "update_time")):
            raise ValueError("missing: incomplete paper order row")
        oid = _order_id(row["order_id"])
        if (oid in by_id or row.get("market") != 2 or type(row.get("side")) is not int
                or row["side"] not in (1, 2)
                or any(str(row[k]) != account for k in ("acc_id", "account_id") if k in row)):
            raise ValueError("UNRESOLVED: duplicate order, wrong account or non-US broker row")
        by_id[oid], reports_by_id[oid] = row, _row_report(row)

    ledger = _read(state / "ledger.json")
    pending = ledger["pending_orders"]
    tickets = artifact["tickets"]
    if stale and not _zero_action_confirmation(bundle, artifact, ledger, identity):
        raise ValueError("missing: fresh broker evidence")
    if any(t.get("status") not in ("ready", "refused") for t in tickets):
        raise ValueError("UNRESOLVED: invalid live ticket state")
    ready = [t for t in tickets if t["status"] == "ready"]
    refusals = _refusals(record_dir)
    pending_by_id = {p["approval_id"]: p for p in pending}
    ready_ids = {t["approval_id"] for t in ready}
    if (len(pending_by_id) != len(pending) or len(ready_ids) != len(ready)
            or not ready_ids <= set(pending_by_id)):
        raise ValueError("UNRESOLVED: pending orders differ from run intent")
    reports, used, sold_by_trade, submissions = {}, set(), {}, []
    clamped_sent = {}
    prior_oids, prior_by_oid, ready_oids = set(), {}, set()
    time_type = trade_time_type(config.strategy)
    limit_after = _stamp(bundle["fetched_at"]) + timedelta(seconds=300)
    leg_orders, leg_oids = [], set()
    leg_path = record_dir / "flatten_legs.json"
    if leg_path.exists():
        leg_doc = _read(leg_path)
        if (not isinstance(leg_doc, dict) or leg_doc.get("session_date") != identity["session_date"]
                or leg_doc.get("run") != identity["run"]
                or not isinstance(leg_doc.get("legs"), list)):
            raise ValueError("UNRESOLVED: flatten legs from another run")
        for leg in leg_doc["legs"]:
            aid = leg.get("approval_id") if isinstance(leg, dict) else None
            if not isinstance(aid, str) or not aid:
                raise ValueError("UNRESOLVED: flatten leg without approval id")
            claim = _read(order_phase.claim_path(state, identity, "place", aid))
            args = (claim.get("request") or {}).get("arguments") or {}
            order_type = ORDER_TYPE_MARKET if leg.get("order_type") == "market" else ORDER_TYPE_LIMIT
            if (claim.get("kind") != "place" or claim.get("approval_id") != aid
                    or claim.get("session_date") != identity["session_date"]
                    or claim.get("run") != identity["run"] or claim.get("ticker") != leg.get("ticker")
                    or claim.get("side") != "SELL" or claim.get("shares") != leg.get("shares")
                    or claim.get("remark") != leg.get("remark")
                    or claim.get("limit_price") != leg.get("limit_price")
                    or args.get("acc_id") != account or args.get("symbol") != "US." + leg["ticker"]
                    or args.get("order_side") != SIDE["SELL"] or args.get("order_type") != order_type
                    or _quantity(args.get("qty"), "ticket qty") != leg["shares"]):
                raise ValueError(f"UNRESOLVED: flatten leg {aid} differs from its claim")
            matches = [row for row in rows
                       if row.get("text") in {leg.get("remark"), "TEST_FIRE " + str(leg.get("remark"))}]
            if len(matches) != 1:
                raise ValueError(f"UNRESOLVED: missing or ambiguous broker order for flatten leg {aid}")
            row = matches[0]
            oid = _order_id(row["order_id"])
            created, updated = _micros(row["create_time"]), _micros(row["update_time"])
            if (oid in used or _ticker(row) != leg["ticker"] or row["side"] != SIDE["SELL"]
                    or _quantity(row["qty"], "qty") != leg["shares"]
                    or row["order_type"] != order_type or row["order_trade_time_type"] != time_type
                    or created < _stamp(leg["issued_at"]) - timedelta(seconds=300)
                    or not created <= updated <= fetched
                    or (order_type == ORDER_TYPE_LIMIT
                        and _number(row["price"], "price") != _number(args["price"], "limit"))):
                raise ValueError(f"UNRESOLVED: broker order for flatten leg {aid} differs from intent")
            held = [p for p in ledger["positions"] if p["trade_id"] == leg.get("trade_id")]
            if len(held) != 1:
                raise ValueError(f"UNRESOLVED: flatten leg {aid} has no single ledger position")
            used.add(oid)
            leg_oids.add(oid)
            reports[aid] = reports_by_id[oid]
            leg_orders.append({"approval_id": aid, "ticker": leg["ticker"], "side": "SELL",
                               "intent": "EXIT", "shares": leg["shares"],
                               "limit_price": leg.get("limit_price"), "trade_id": leg["trade_id"],
                               "exit_type": "flatten_all", "session_date": identity["session_date"],
                               "run": identity["run"], "test_fire": False})
    leg_ids = {o["approval_id"] for o in leg_orders}
    if leg_ids & set(pending_by_id):
        raise ValueError("UNRESOLVED: flatten leg duplicated in pending orders")
    for order in pending:
        if order["approval_id"] in ready_ids or order["approval_id"] in leg_ids:
            continue
        if order["approval_id"] in refusals:
            continue
        if order.get("refused"):
            # A leg refused by an earlier run was never sent; re-check, then drop the marker.
            aid = order["approval_id"]
            texts = order_phase.texts_for(aid, order, identity)
            refused_identity = {"session_date": order.get("session_date"), "run": order.get("run")}
            if (order_phase.claim_path(state, refused_identity, "place", aid).exists()
                    or any(row.get("text") in texts for row in rows)):
                raise ValueError(f"UNRESOLVED: refused order {aid} reached the broker")
            continue
        if order.get("session_date") == identity["session_date"] and order.get("run") == identity["run"]:
            raise ValueError("UNRESOLVED: pending orders differ from run intent")
        aid = order["approval_id"]
        texts = order_phase.texts_for(aid, order, identity)
        matches = [row for row in rows if row.get("text") in texts]
        if len(matches) != 1:
            raise ValueError(f"UNRESOLVED: missing or ambiguous prior order {aid}")
        row = matches[0]
        oid = _order_id(row["order_id"])
        unfolded = reports_by_id[oid]["filled_qty"] - int(order.get("filled_qty") or 0)
        if (oid in used or unfolded < 0
                or _ticker(row) != order["ticker"] or row["side"] != SIDE[order["side"]]
                or _quantity(row["qty"], "qty") != order["shares"]
                or _number(row["price"], "price") != _number(order["limit_price"], "limit")
                or row["order_type"] != ORDER_TYPE_LIMIT
                or row["order_trade_time_type"] != time_type
                or _micros(row["create_time"]) > limit_after
                or _micros(row["update_time"]) > limit_after):
            raise ValueError(f"UNRESOLVED: prior working order {aid} differs from intent")
        if order["side"] == "SELL":
            positions = [p for p in ledger["positions"] if p["trade_id"] == order["trade_id"]]
            sold_by_trade[order["trade_id"]] = sold_by_trade.get(order["trade_id"], 0) + unfolded
            if len(positions) != 1 or sold_by_trade[order["trade_id"]] > positions[0]["shares"]:
                raise ValueError("UNRESOLVED: sell fill exceeds the known position")
        used.add(oid)
        prior_oids.add(oid)
        prior_by_oid[oid] = order
        reports[aid] = reports_by_id[oid]
    for ticket in ready:
        aid = ticket["approval_id"]
        order = pending_by_id[aid]
        if aid in refusals:
            texts = order_phase.texts_for(aid, order, identity)
            if (order_phase.claim_path(state, identity, "place", aid).exists()
                    or any(row.get("text") in texts for row in rows)):
                raise ValueError(f"UNRESOLVED: refused exit {aid} has a claim or a broker order")
            continue
        args = ticket["ticket"]["args"]
        if (args["acc_id"] != account or args["market"] != US_ACCOUNT_MARKET
                or order["session_date"] != identity["session_date"] or order["run"] != identity["run"]
                or any(ticket[k] != order[k] for k in ("ticker", "side", "shares", "limit_price"))
                or args["symbol"] != "US." + order["ticker"] or args["order_side"] != SIDE[order["side"]]
                or _quantity(args["qty"], "ticket qty") != order["shares"]
                or _number(args["price"], "ticket price") != _number(order["limit_price"], "limit")
                or args["text"] != ("TEST_FIRE " if order.get("test_fire") else "") + aid):
            raise ValueError("UNRESOLVED: ticket identity mismatch")
        relay_text = order_phase.remark(identity, aid)
        texts = {args["text"], ("TEST_FIRE " + relay_text) if order.get("test_fire") else relay_text}
        matches = [row for row in rows if row.get("text") in texts]
        if len(matches) != 1:
            raise ValueError(f"UNRESOLVED: missing or ambiguous broker order for {aid}")
        row = matches[0]
        oid = _order_id(row["order_id"])
        created = datetime.fromtimestamp(float(_number(row["create_time"], "create_time") / 1000000), timezone.utc)
        updated = datetime.fromtimestamp(float(_number(row["update_time"], "update_time") / 1000000), timezone.utc)
        sent = _quantity(row["qty"], "qty")
        clamped = False
        if sent != order["shares"]:
            claim_file = order_phase.claim_path(state, identity, "place", aid)
            claim = _read(claim_file) if claim_file.exists() else {}
            clamped = _clamped_exit(claim, order, row)
            if clamped:
                clamped_sent[aid] = sent
        if (oid in used or not _stamp(evidence["executed_at"]) <= created <= updated <= fetched
                or _ticker(row) != order["ticker"] or row["side"] != SIDE[order["side"]]
                or (sent != order["shares"] and not clamped)
                or _number(row["price"], "price") != _number(args["price"], "limit")
                or row["order_type"] != args["order_type"]
                or row["order_trade_time_type"] != args["order_trade_time_type"]):
            raise ValueError("UNRESOLVED: broker order differs from intent")
        if order["side"] == "SELL":
            positions = [p for p in ledger["positions"] if p["trade_id"] == order["trade_id"]]
            sold_by_trade[order["trade_id"]] = sold_by_trade.get(order["trade_id"], 0) + reports_by_id[oid]["filled_qty"]
            if len(positions) != 1 or sold_by_trade[order["trade_id"]] > positions[0]["shares"]:
                raise ValueError("UNRESOLVED: sell fill exceeds the known position")
        used.add(oid)
        ready_oids.add(oid)
        reports[aid] = reports_by_id[oid]
        submissions.append({"ticker": order["ticker"], "side": order["side"],
                            "shares": sent,
                            "order_type": "limit" if args["order_type"] == ORDER_TYPE_LIMIT
                            else str(args["order_type"]),
                            "price": _number(args["price"], "limit"), "order_id": oid,
                            "status": reports_by_id[oid]["status"]})

    journal = read_fills(logs)
    for oid, row in by_id.items():
        known = [f for f in journal if str(f["order_id"]) == oid]
        filled = reports_by_id[oid]["filled_qty"]
        if oid in ready_oids or oid in leg_oids:
            if known:
                raise ValueError("UNRESOLVED: new fill already appears in journal")
            continue
        if oid in prior_oids:
            folded = sum(_quantity(f["filled_qty"], "journal qty") for f in known)
            order = prior_by_oid[oid]
            if (folded != int(order.get("filled_qty") or 0) or folded > filled
                    or any(f["ticker"] != _ticker(row) or SIDE[f["side"]] != row["side"] for f in known)):
                raise ValueError("UNRESOLVED: unaccounted or changed historical fill")
            continue
        if known or filled:
            total = sum(_quantity(f["filled_qty"], "journal qty") for f in known)
            changed = (total != filled or any(f["ticker"] != _ticker(row) or SIDE[f["side"]] != row["side"]
                                              for f in known)
                       or (len(known) == 1 and _number(known[0]["fill_price"], "journal price")
                           != _number(row["avg_fill_price"], "fill price")))
            if changed:
                raise ValueError("UNRESOLVED: unaccounted or changed historical fill")
        elif reports_by_id[oid]["status"] not in TERMINAL_STATUSES:
            raise ValueError("UNRESOLVED: unaccounted working order in broker history")
    for cancel in artifact["cancels"]:
        args = cancel["args"]
        if args["acc_id"] != account or args["market"] != US_ACCOUNT_MARKET or str(args["order_id"]) not in by_id:
            raise ValueError("UNRESOLVED: cancel target missing from broker history")
        if reports_by_id[str(args["order_id"])]["status"] not in TERMINAL_STATUSES:
            raise ValueError("UNRESOLVED: cancel target is not reconciled terminal")
    reconcile_pending = []
    for order in pending:
        if order["approval_id"] in refusals or order.get("refused"):
            continue
        if order["approval_id"] in clamped_sent:
            order = {**order, "shares": clamped_sent[order["approval_id"]]}
        reconcile_pending.append(order)
    result = reconcile({**ledger, "pending_orders": reconcile_pending + leg_orders}, reports, config, day)
    if result["errors"]:
        raise ValueError("UNRESOLVED: reconciliation failed")
    pending_out = []
    for order in result["ledger"]["pending_orders"]:
        if order.get("refused"):
            pending_out.append(order)
            continue
        report = reports[order["approval_id"]]
        status = normalize_status(report["status"])
        if status in ("FILLED_ALL", "CANCELLED_ALL", "CANCELLED_PART", "FAILED", "DELETED"):
            raise ValueError("UNRESOLVED: terminal order left pending")
        pending_out.append({"approval_id": order["approval_id"], "order_id": report["order_id"],
                            "status": status, "filled_qty": report["filled_qty"],
                            "shares": order["shares"]})
    kept = []
    for aid, reason in refusals.items():
        order = pending_by_id.get(aid)
        if order is not None:
            # Kept, flagged: the next run re-checks this leg instead of silently dropping it.
            flag = {"approval_id": aid, "refused": reason, "ticker": order.get("ticker"),
                    "side": order.get("side"), "shares": order.get("shares"),
                    "limit_price": order.get("limit_price"),
                    "session_date": order.get("session_date"), "run": order.get("run")}
            kept.append(flag)
            pending_out.append(flag)
    result["ledger"]["pending_orders"] = result["ledger"]["pending_orders"] + kept
    actual = {}
    position_rows = _response(bundle["positions"], account)["positions"]
    if not isinstance(position_rows, list):
        raise ValueError("missing: broker positions list")
    for row in position_rows:
        ticker, qty = _ticker(row), _quantity(row["qty"], "position qty")
        if (row.get("market") != US_ACCOUNT_MARKET or ticker in actual
                or any(str(row[k]) != account for k in ("acc_id", "account_id") if k in row)):
            raise ValueError("UNRESOLVED: invalid broker position")
        actual[ticker] = qty
    expected = {}
    for position in result["ledger"]["positions"]:
        ticker = position["ticker"]
        expected[ticker] = expected.get(ticker, 0) + position["shares"]
    if {t: q for t, q in actual.items() if q} != expected:
        raise ValueError("UNRESOLVED: broker positions do not match reconciled fills")
    return {"ledger": result["ledger"], "fills": result["fills"], "reports": reports,
            "broker_statuses": reports_by_id, "fetched_at": bundle["fetched_at"],
            "submissions": submissions, "pending": pending_out, "relay": bundle.get("relay") is True}


def order_lines(result: dict) -> list[str]:
    """One line per accepted order, one per fill and one per still-working order."""
    lines = [f"US Trend Desk ORDER {s['ticker']} {s['side']} {s['shares']} {s['order_type']} "
             f"@ {s['price']} id {s['order_id']} status {s['status']}"
             for s in result.get("submissions") or []]
    for fill in result.get("fills") or []:
        report = (result.get("reports") or {}).get(fill.get("approval_id")) or {}
        lines.append(f"US Trend Desk FILL {fill['ticker']} {fill['side']} {fill['filled_qty']} "
                     f"@ {fill['fill_price']} id {fill['order_id']} "
                     f"status {report.get('status') or 'missing'}")
    for order in result.get("pending") or []:
        if order.get("refused"):
            continue
        lines.append(f"US Trend Desk WORKING {order['approval_id']} filled {order['filled_qty']}/"
                     f"{order['shares']} id {order['order_id']} status {order['status']}")
    return lines


def post_order_lines(lines: list[str]) -> list[dict]:
    """Best effort: a Slack failure is logged and never blocks or retries an order."""
    posted = []
    for line in lines:
        try:
            posted.append({"text": line, **local_ops.slack(line)})
        except Exception as exc:  # noqa: BLE001 - messaging must never affect order flow
            posted.append({"text": line, "posted": False, "error": type(exc).__name__})
    return posted


def unresolved(record_dir: Path, state: Path, identity: dict, reason: str) -> dict:
    result = {**identity, "status": "UNRESOLVED", "reason": reason, "tickets": [], "cancels": []}
    atomic_json(record_dir / "reconciliation.json", result)
    control = state / "CONTROL.md"
    if control.exists() and control.read_text(encoding="utf-8").strip().upper() == "RUN":
        control.write_text("HALT\n", encoding="utf-8")
    return result


def complete(record_dir: Path, state: Path, logs: Path, identity: dict, config, now: datetime) -> dict:
    try:
        with (record_dir / "completion_started.json").open("x", encoding="utf-8") as stream:
            json.dump({**identity, "status": "UNRESOLVED", "started_at": ts_sgt(now)}, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        return {**identity, "status": "UNRESOLVED", "reason": "completion already attempted; no replay",
                "tickets": [], "cancels": []}
    try:
        result = plan(record_dir, state, logs, identity, config, now)
        slack_posts = [] if result.get("relay") else post_order_lines(order_lines(result))
        fills = [{**f, "ts_sgt": ts_sgt(now)} for f in result["fills"]]
        atomic_json(record_dir / "reconciliation.json", {**identity, "status": "verified", **result})
        atomic_json(state / "ledger.json", result["ledger"])
        append_fills(fills, logs)
        append_decisions([{"ts_sgt": ts_sgt(now), "run": identity["run"], "ticker": f["ticker"],
                           "action": "ENTER" if f["side"] == "BUY" else "EXIT", "shares": f["filled_qty"],
                           "price": f["fill_price"], "fees_usd": f["fee_usd"], "rule_fired": "broker_completion",
                           "approval_id": f["approval_id"], "order_id": f["order_id"],
                           "filled_qty": f["filled_qty"], "fill_price": f["fill_price"], "trade_id": f["trade_id"]}
                          for f in fills], logs, session=date.fromisoformat(identity["session_date"]))
        outcome = {**identity, "status": "reconciled", "reports": result["reports"],
                   "broker_statuses": result["broker_statuses"], "fetched_at": result["fetched_at"],
                   "pending": result.get("pending") or [],
                   "tickets": [], "cancels": [], "slack": slack_posts}
        atomic_json(record_dir / "reconciliation.json", outcome)
        return outcome
    except ERRORS as exc:
        return unresolved(record_dir, state, identity, str(exc))
