import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import write_raw

import market_data as md
from desk_common import MissingData, session_date

WED_10ET = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_classify_mcp_error():
    assert md.classify_mcp_error({"ret_code": 0, "data": {}}) == "ok"
    assert md.classify_mcp_error({"ret_code": -11, "ret_msg": "too many requests"}) == "rate_limited"
    assert md.classify_mcp_error({"ret_code": 1, "ret_msg": "Too Many Requests"}) == "rate_limited"
    assert md.classify_mcp_error({"ret_code": 1, "error": {"code": "429"}}) == "rate_limited"
    assert md.classify_mcp_error({"ret_code": 1, "ret_msg": "connection throttled"}) == "rate_limited"
    assert md.classify_mcp_error({"ret_code": -1, "ret_msg": "bad symbol"}) == "error"
    assert md.classify_mcp_error({"ret_code": 0}) == "ok"
    assert md.classify_mcp_error({}) == "error"


def test_retry_plan_uses_configured_backoff(config):
    limited = {"ret_code": -11, "ret_msg": "too many requests"}
    assert md.retry_plan(limited, config, 1) == {
        "classification": "rate_limited", "attempt": 1, "max_attempts": 4, "retry": True,
        "delay_seconds": 2, "server_hint_seconds": None}
    assert md.retry_plan(limited, config, 2)["delay_seconds"] == 5
    assert md.retry_plan(limited, config, 3)["delay_seconds"] == 10
    assert md.retry_plan(limited, config, 4)["retry"] is False
    assert md.retry_plan({"ret_code": -1, "ret_msg": "bad symbol"}, config, 1)["retry"] is False


def test_retry_after_hint_is_reported_not_obeyed(config):
    plan = md.retry_plan({"ret_code": -11, "ret_msg": "retry after 30s"}, config, 1)
    assert plan["retry"] is True and plan["delay_seconds"] == 2
    assert plan["server_hint_seconds"] == 30.0


def test_final_failures_counts_only_the_last_attempt():
    records = [
        {"key": "kline:HD", "attempt": 1, "ok": False},
        {"key": "kline:HD", "attempt": 2, "ok": True},
        {"key": "snapshot", "attempt": 1, "ok": False},
    ]
    assert md.final_failures(records) == 1
    assert md.final_failures(records + [{"key": "snapshot", "attempt": 2, "ok": True}]) == 0
    assert md.final_failures([{"key": "kline:GE", "ok": False}]) == 1
    assert md.final_failures([]) == 0


def test_final_errors_main(tmp_path, config, capsys):
    log = tmp_path / "mcp_errors.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in [
        {"key": "kline:HD", "attempt": 1, "ok": False},
        {"key": "kline:HD", "attempt": 2, "ok": True},
        {"key": "kline:GE", "attempt": 1, "ok": False},
    ]) + "\n")
    args = ["--final-errors", "--error-log", str(log), "--now", WED_10ET.isoformat()]
    assert md.main(args) == 0
    assert json.loads(capsys.readouterr().out)["final_failures"] == 1


def test_final_errors_missing_log(tmp_path, config, capsys):
    args = ["--final-errors", "--error-log", str(tmp_path / "nope.jsonl"),
            "--now", WED_10ET.isoformat()]
    assert md.main(args) == 1
    assert "missing" in capsys.readouterr().out


def test_retry_plan_main(tmp_path, config, capsys):
    error = tmp_path / "error.json"
    error.write_text(json.dumps({"ret_code": -11, "ret_msg": "too many requests"}))
    args = ["--retry-plan", "--error-json", str(error), "--attempt", "2", "--now", WED_10ET.isoformat()]
    assert md.main(args) == 0
    assert json.loads(capsys.readouterr().out)["delay_seconds"] == 5


def cached_market(tmp_path, config, now=WED_10ET):
    session = session_date(now, config.strategy)
    raw = tmp_path / "raw"
    write_raw(raw, config, now, session)
    market = md.ingest(raw, list(config.strategy["universe"]), session)
    assert not market["missing"]
    cache = tmp_path / "state" / "market_data"
    md.write_bars_cache(cache, market, session)
    return raw, cache, market, session


def test_bars_cache_roundtrip(tmp_path, config):
    raw, cache, market, session = cached_market(tmp_path, config)
    ticker = config.strategy["universe"][0]
    bars = md.load_cached_bars(cache, ticker, session, market["names"][ticker])
    assert bars == market["bars"][ticker]
    assert md.load_cached_bars(cache, ticker, session + timedelta(days=1), None) is None
    with pytest.raises(MissingData, match="does not match"):
        md.load_cached_bars(cache, ticker, session, "Wrong Name")
    status = md.cache_status(cache, list(config.strategy["universe"]), session)
    assert status["cache_valid_for_session"] is True
    assert status["missing"] == [] and len(status["cached"]) == len(config.strategy["universe"])


def test_ingest_prefers_cache_when_klines_are_gone(tmp_path, config):
    raw, cache, market, session = cached_market(tmp_path, config)
    for path in (raw / "klines").glob("*.json"):
        path.unlink()
    again = md.ingest(raw, list(config.strategy["universe"]), session, bars_cache_dir=cache)
    assert again["missing"] == []
    assert sorted(again["cached"]) == sorted(config.strategy["universe"])
    assert again["bars"] == market["bars"]


def test_stale_cache_falls_back_to_raw_and_then_missing(tmp_path, config):
    raw, cache, market, session = cached_market(tmp_path, config)
    for path in (raw / "klines").glob("*.json"):
        path.unlink()
    later = session + timedelta(days=1)
    missing = md.ingest(raw, list(config.strategy["universe"]), later, bars_cache_dir=cache)
    assert all("klines missing" in m for m in missing["missing"])
    write_raw(raw, config, WED_10ET, session)  # restore raw klines
    # A full raw set still wins over a stale cache.
    restored = md.ingest(raw, list(config.strategy["universe"]), later, bars_cache_dir=cache)
    assert restored["cached"] == []
    assert restored["bars"] == market["bars"]


def test_corrupt_cache_falls_back_to_raw_then_reports_missing(tmp_path, config):
    raw, cache, market, session = cached_market(tmp_path, config)
    ticker = config.strategy["universe"][0]
    md.bars_cache_file(cache, ticker).write_text("{", encoding="utf-8")
    fallback = md.ingest(raw, list(config.strategy["universe"]), session, bars_cache_dir=cache)
    assert fallback["missing"] == [] and ticker not in fallback["cached"]
    (raw / "klines" / f"{ticker}.json").unlink()
    missing = md.ingest(raw, list(config.strategy["universe"]), session, bars_cache_dir=cache)
    assert any(m.startswith(f"{ticker}: klines missing (bars cache") for m in missing["missing"])


def test_cache_status_main(tmp_path, config, capsys):
    _, cache, _, session = cached_market(tmp_path, config)
    args = ["--cache-status", "--bars-cache-dir", str(cache), "--now", WED_10ET.isoformat()]
    assert md.main(args) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["session_date"] == session.isoformat()
    assert status["cache_valid_for_session"] is True
    assert status["missing"] == []


def append_session_bar(raw, session):
    """Simulate the broker replying with the current, still-forming session bar."""
    for path in sorted((raw / "klines").glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        rows = doc["data"]["kline_list"]
        rows.append({**rows[-1], "date": int(session.strftime("%Y%m%d")),
                     "time_key": f"{session.isoformat()} 00:00:00",
                     "open_price": 1.0, "high_price": 1.0, "low_price": 1.0, "close_price": 1.0})
        path.write_text(json.dumps(doc), encoding="utf-8")


def test_ingest_drops_the_unfinished_session_bar_until_it_settles(tmp_path, config):
    session = session_date(WED_10ET, config.strategy)
    raw = tmp_path / "raw"
    write_raw(raw, config, WED_10ET, session)
    append_session_bar(raw, session)
    market = md.ingest(raw, list(config.strategy["universe"]), session)
    assert not market["missing"]
    for series in market["bars"].values():
        assert max(bar["date"] for bar in series) == "2026-11-17"
    settled = md.ingest(raw, list(config.strategy["universe"]), session + timedelta(days=1))
    for series in settled["bars"].values():
        assert series[-1]["date"] == session.isoformat()


def test_write_bars_cache_refuses_an_unfinished_bar(tmp_path, config):
    raw, cache, market, session = cached_market(tmp_path, config)
    ticker = config.strategy["universe"][0]
    market["bars"][ticker].append({**market["bars"][ticker][-1], "date": session.isoformat()})
    with pytest.raises(MissingData, match="not settled"):
        md.write_bars_cache(cache, market, session)
    kept = md.load_cached_bars(cache, ticker, session, market["names"][ticker])
    assert kept[-1]["date"] == "2026-11-17"


def test_write_bars_cache_refuses_unsorted_or_duplicated_dates(tmp_path, config):
    _, cache, market, session = cached_market(tmp_path, config)
    ticker = config.strategy["universe"][0]
    series = market["bars"][ticker]
    series.append(dict(series[-1]))
    with pytest.raises(MissingData, match="strictly increasing"):
        md.write_bars_cache(cache, market, session)


def test_write_cache_refuses_an_unfinished_bar(tmp_path, config):
    session = session_date(WED_10ET, config.strategy)
    raw = tmp_path / "raw"
    write_raw(raw, config, WED_10ET, session)
    market = md.ingest(raw, list(config.strategy["universe"]), session)
    ticker = config.strategy["universe"][0]
    market["bars"][ticker][-1] = {**market["bars"][ticker][-1], "date": session.isoformat()}
    with pytest.raises(MissingData, match="not settled"):
        md.write_cache(market, tmp_path / "cache", today=session)
    assert not (tmp_path / "cache" / "quotes.json").exists()
