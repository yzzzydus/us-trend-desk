"""Informational market outlook; never an input to trading decisions."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from pathlib import Path

from desk_common import MissingData, is_trading_day, market_tz, read_json


def build(strategy: dict, spy_regime: dict, bars: dict, calendar: dict, today: date) -> dict:
    settings = strategy["outlook"]
    votes = {"above_both": 1, "above_one": 0, "below_both": -1}
    state = spy_regime.get("state")
    if state not in votes:
        raise MissingData("SPY regime for outlook")
    days = []
    day = today - timedelta(days=1)
    while len(days) <= settings["lookback_sessions"]:
        if is_trading_day(day, strategy):
            days.append(day.isoformat())
        day -= timedelta(days=1)
    if spy_regime.get("as_of") != days[0]:
        raise MissingData("latest completed SPY regime for outlook")
    returns = {}
    for ticker in settings["sector_etfs"]:
        closes = {b["date"]: b["close"] for b in bars.get(ticker, [])}
        values = [closes.get(d) for d in days]
        if any(not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0 for v in values):
            raise MissingData(f"completed one-week sector bars for {ticker}")
        returns[ticker] = (values[0] / values[-1] - 1) * 100
    if (not isinstance(calendar, dict) or calendar.get("session_date") != today.isoformat()
            or calendar.get("ret_code") != 0 or not isinstance(calendar.get("data"), list)
            or not isinstance(calendar.get("pagination"), dict)
            or calendar["pagination"].get("has_more") is not False):
        raise MissingData("current, fully paginated economic calendar for outlook")
    events = []
    for event in calendar["data"]:
        if not isinstance(event, dict) or not isinstance(event.get("event_time"), (int, float)):
            raise MissingData("economic calendar event time")
        if (not isinstance(event.get("country"), str) or not isinstance(event.get("star"), int)
                or not isinstance(event.get("event_text"), str)):
            raise MissingData("economic calendar event fields")
        try:
            at = datetime.fromtimestamp(event["event_time"], market_tz(strategy))
        except (ValueError, OverflowError, OSError) as exc:
            raise MissingData("economic calendar event time") from exc
        if at.date() == today and event["country"] == settings["event_country"]:
            events.append({"event": event["event_text"], "time_et": at.isoformat(), "star": event["star"]})
    breadth = sum(value > 0 for value in returns.values()) / len(returns) * 100
    sector_vote = (1 if breadth >= settings["breadth_bull_pct"]
                   else -1 if breadth <= settings["breadth_bear_pct"] else 0)
    score = votes[state] + sector_vote
    direction = 1 if score > 0 else -1 if score < 0 else 0
    high_impact = any(e["star"] >= settings["event_min_star"] for e in events)
    if high_impact:
        direction = 0
    return {"label": {1: "Bullish", -1: "Bearish", 0: "Neutral"}[direction],
            "session_date": today.isoformat(), "informational_only": True,
            "spy_regime": state, "sector_returns_pct": returns, "sector_breadth_pct": breadth,
            "sector_period": {"start": days[-1], "end": days[0]},
            "economic_events": events, "high_impact_event": high_impact,
            "sources": ["moomoo quote_history_kline", "moomoo quote_economic_calendar_hot"]}


def from_market(strategy: dict, spy_regime: dict, bars: dict, raw_dir: Path, today: date) -> dict:
    try:
        calendar = read_json(raw_dir / "economic_calendar.json")
        return build(strategy, spy_regime, bars, calendar, today)
    except (MissingData, ValueError, OSError) as exc:
        return {"label": "missing", "reason": str(exc), "session_date": today.isoformat(),
                "informational_only": True}


def render(report: dict) -> str:
    if report["label"] == "missing":
        return f"Market outlook: missing ({report['reason']}); informational only"
    sectors = ", ".join(f"{ticker} {value:+.2f}%" for ticker, value in report["sector_returns_pct"].items())
    events = "; ".join(f"{e['event']} {e['time_et']} ({e['star']} stars)" for e in report["economic_events"]) or "none in hot calendar"
    return (f"Market outlook: {report['label']} | SPY {report['spy_regime']} | one-week sectors: {sectors}"
            f" | economic calendar: {events} | informational only")
