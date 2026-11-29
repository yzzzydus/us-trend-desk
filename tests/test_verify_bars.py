"""verify-bars contracts: plan read-only requests, compare saved bars, rebuild only mismatches."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

import market_data
import verify_bars
from desk_common import MissingData

DAY = date(2026, 11, 20)


def series(n=6, end=DAY, start=300.0):
    out = []
    for i in range(n):
        close = start + i
        out.append({"date": (end - timedelta(days=n - 1 - i)).isoformat(), "open": close - 0.5,
                    "high": close + 1.0, "low": close - 1.0, "close": close, "volume": 1000 + i})
    return out


def mcp_doc(ticker, bars, *, code=None):
    rows = [{"name": f"{ticker} Name", "code": code or f"US.{ticker}",
             "date": int(bar["date"].replace("-", "")),
             "open_price": bar["open"], "high_price": bar["high"], "low_price": bar["low"],
             "close_price": bar["close"], "volume": bar["volume"]} for bar in bars]
    return {"ret_code": 0, "ret_msg": "success", "data": {"kline_list": rows}}


def put(path: Path, doc) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture
def roots(tmp_path):
    raw = tmp_path / "raw"
    replies = tmp_path / "replies"
    for ticker in ("AAA", "BBB"):
        put(raw / "klines" / f"{ticker}.json", mcp_doc(ticker, series()))
        put(replies / f"{ticker}.json", mcp_doc(ticker, series()))
    return raw, replies


def test_plan_requests_covers_every_ticker_with_one_read_only_call():
    plan = verify_bars.plan_requests(["AAA", "BBB"], "2026-11-20", "2026-11-10", Path("replies"))
    assert [r["tool"] for r in plan["requests"]] == [verify_bars.TOOL] * 2
    first = plan["requests"][0]
    assert first["arguments"] == {"symbol": "US.AAA", "start": "2026-11-10", "end": "2026-11-20",
                                  "ktype": 2, "autype": 1, "num": verify_bars.NUM_BARS}
    assert first["save_to"] == str(Path("replies") / "AAA.json")


def test_plan_can_scope_tickers_and_request_a_longer_window(tmp_path, capsys):
    requests_file = tmp_path / "requests.json"
    code = verify_bars.main(["plan", "--date", "2026-11-20", "--start", "2026-04-07",
                             "--replies", str(tmp_path / "replies"), "--tickers", "MSFT,XOM",
                             "--num", "250", "--requests", str(requests_file)])
    assert code == 0
    plan = json.loads(requests_file.read_text(encoding="utf-8"))
    assert [r["ticker"] for r in plan["requests"]] == ["MSFT", "XOM"]
    assert {r["arguments"]["num"] for r in plan["requests"]} == {250}
    assert {r["arguments"]["symbol"] for r in plan["requests"]} == {"US.MSFT", "US.XOM"}


def test_identical_replies_match_every_ticker(roots):
    raw, replies = roots
    summary = verify_bars.check(DAY.isoformat(), ["AAA", "BBB"], raw, replies)
    assert summary["matched"] == ["AAA", "BBB"]
    assert summary["mismatched"] == summary["missing_saved"] == summary["missing_reply"] == []
    assert summary["uncovered"] == {}


def test_a_changed_bar_is_reported_with_its_date_and_field(roots):
    raw, replies = roots
    changed = series()
    changed[3]["close"] += 0.25
    put(replies / "BBB.json", mcp_doc("BBB", changed))
    summary = verify_bars.check(DAY.isoformat(), ["AAA", "BBB"], raw, replies)
    assert summary["matched"] == ["AAA"]
    problems = summary["mismatched"][0]["problems"]
    assert summary["mismatched"][0]["ticker"] == "BBB"
    assert problems == [{"date": changed[3]["date"], "field": "close",
                         "saved": series()[3]["close"], "reply": changed[3]["close"]}]


def test_a_short_reply_leaves_older_dates_uncovered_and_full_mode_fails(roots):
    raw, replies = roots
    put(replies / "AAA.json", mcp_doc("AAA", series()[-2:]))
    partial = verify_bars.check(DAY.isoformat(), ["AAA"], raw, replies)
    assert partial["matched"] == ["AAA"]
    assert partial["uncovered"]["AAA"] == {"count": 4, "earliest": series()[0]["date"],
                                           "latest": series()[3]["date"]}
    strict = verify_bars.check(DAY.isoformat(), ["AAA"], raw, replies, full=True)
    assert strict["mismatched"][0]["ticker"] == "AAA"
    assert {p["field"] for p in strict["mismatched"][0]["problems"]} == {"uncovered"}


def test_a_reply_for_another_symbol_is_a_mismatch(roots):
    raw, replies = roots
    put(replies / "AAA.json", mcp_doc("AAA", series(), code="US.ZZZ"))
    summary = verify_bars.check(DAY.isoformat(), ["AAA"], raw, replies)
    assert summary["mismatched"][0]["problems"] == [
        {"date": None, "field": "symbol", "saved": "US.AAA", "reply": ["US.ZZZ"]}]


def test_rows_without_a_symbol_field_are_not_flagged(roots):
    raw, replies = roots
    doc = mcp_doc("AAA", series())
    for row in doc["data"]["kline_list"]:
        row.pop("code")
    put(replies / "AAA.json", doc)
    summary = verify_bars.check(DAY.isoformat(), ["AAA"], raw, replies)
    assert summary["matched"] == ["AAA"] and summary["mismatched"] == []


def test_start_bounds_the_uncovered_window(roots):
    raw, replies = roots
    put(replies / "AAA.json", mcp_doc("AAA", series()[-2:]))
    inside = verify_bars.check(DAY.isoformat(), ["AAA"], raw, replies, start=series()[4]["date"])
    assert inside["matched"] == ["AAA"] and inside["uncovered"] == {}
    whole = verify_bars.check(DAY.isoformat(), ["AAA"], raw, replies, start=series()[0]["date"])
    assert whole["uncovered"]["AAA"] == {"count": 4, "earliest": series()[0]["date"],
                                         "latest": series()[3]["date"]}


def test_missing_saved_or_reply_is_reported_never_invented(roots):
    raw, replies = roots
    (raw / "klines" / "AAA.json").unlink()
    (replies / "BBB.json").unlink()
    summary = verify_bars.check(DAY.isoformat(), ["AAA", "BBB"], raw, replies)
    assert summary["missing_saved"] == ["AAA"] and summary["missing_reply"] == ["BBB"]
    assert summary["matched"] == [] and summary["mismatched"] == []


def test_a_non_numeric_bar_is_refused(roots):
    raw, replies = roots
    doc = mcp_doc("AAA", series())
    doc["data"]["kline_list"][0]["close_price"] = "missing"
    put(replies / "AAA.json", doc)
    with pytest.raises(MissingData, match="non-numeric"):
        verify_bars.check(DAY.isoformat(), ["AAA"], raw, replies)


def test_rebuild_patches_only_mismatched_tickers_and_covered_dates(roots):
    raw, replies = roots
    changed = series()
    changed[-1]["volume"] += 1
    put(replies / "BBB.json", mcp_doc("BBB", changed))
    rebuilt, refused = verify_bars.rebuild(raw, ["BBB"], replies)
    assert rebuilt == ["BBB"] and refused == []
    saved = market_data.parse_klines(json.loads((raw / "klines" / "BBB.json").read_text()), None)
    assert saved[-1]["volume"] == changed[-1]["volume"]
    untouched = market_data.parse_klines(json.loads((raw / "klines" / "AAA.json").read_text()), None)
    assert untouched[-1]["volume"] == series()[-1]["volume"]


def test_rebuild_keeps_older_saved_rows_outside_the_reply_window(roots):
    raw, replies = roots
    put(replies / "BBB.json", mcp_doc("BBB", series()[-2:]))
    rebuilt, refused = verify_bars.rebuild(raw, ["BBB"], replies)
    assert rebuilt == ["BBB"] and refused == []
    saved = market_data.parse_klines(json.loads((raw / "klines" / "BBB.json").read_text()), None)
    assert [b["date"] for b in saved] == [b["date"] for b in series()]


def test_rebuild_refuses_a_reply_that_covers_no_saved_date(roots):
    raw, replies = roots
    put(replies / "BBB.json", mcp_doc("BBB", series(end=DAY - timedelta(days=40))))
    before = (raw / "klines" / "BBB.json").read_text(encoding="utf-8")
    rebuilt, refused = verify_bars.rebuild(raw, ["BBB"], replies)
    assert rebuilt == [] and refused == ["BBB"]
    assert (raw / "klines" / "BBB.json").read_text(encoding="utf-8") == before
