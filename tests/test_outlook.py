from datetime import date, datetime, timezone

import pytest

from conftest import bars
from desk_common import MissingData
import outlook

TODAY = date(2026, 11, 18)


def sector_bars(config, up=8):
    return {ticker: bars(growth=1.01 if i < up else 0.99, end=date(2026, 11, 17))
            for i, ticker in enumerate(config.strategy["outlook"]["sector_etfs"])}


def calendar(events=None, **kw):
    return {"session_date": TODAY.isoformat(), "ret_code": 0, "data": events or [],
            "pagination": {"has_more": False}, **kw}


def event(stars=3, country="United States", day=18):
    return {"event_time": datetime(2026, 11, day, 19, tzinfo=timezone.utc).timestamp(),
            "country": country, "star": stars, "event_text": "Synthetic test event"}


@pytest.mark.parametrize("state,up,label", [("above_both", 8, "Bullish"),
                                          ("below_both", 0, "Bearish"),
                                          ("above_one", 4, "Neutral"),
                                          ("above_both", 0, "Neutral"),
                                          ("below_both", 8, "Neutral")])
def test_outlook_labels(config, state, up, label):
    result = outlook.build(config.strategy, {"state": state, "as_of": "2026-11-17"}, sector_bars(config, up), calendar(), TODAY)
    assert result["label"] == label and result["informational_only"] is True
    assert result["sector_period"] == {"start": "2026-11-10", "end": "2026-11-17"}
    expected = (1.01 ** 7 - 1) * 100
    if up:
        assert result["sector_returns_pct"]["XLK"] == pytest.approx(expected)
    assert "informational only" in outlook.render(result)


@pytest.mark.parametrize("state,up", [("above_both", 8), ("below_both", 0), ("above_one", 4)])
def test_high_impact_event_moves_one_step_to_neutral(config, state, up):
    result = outlook.build(config.strategy, {"state": state, "as_of": "2026-11-17"}, sector_bars(config, up),
                           calendar([event()]), TODAY)
    assert result["label"] == "Neutral" and result["high_impact_event"] is True
    assert result["economic_events"][0]["time_et"] == "2026-11-18T14:00:00-05:00"


@pytest.mark.parametrize("item", [event(stars=2), event(country="Japan"), event(day=19)])
def test_nonqualifying_event_does_not_change_label(config, item):
    result = outlook.build(config.strategy, {"state": "above_both", "as_of": "2026-11-17"}, sector_bars(config), calendar([item]), TODAY)
    assert result["label"] == "Bullish"


@pytest.mark.parametrize("doc", [None, calendar(session_date="2026-11-17"), calendar(ret_code=1),
                                 calendar(pagination={"has_more": True}), calendar(pagination=None),
                                 calendar(data="missing"),
                                 calendar([{"event_time": None}])])
def test_unavailable_calendar_is_missing(config, doc):
    with pytest.raises(MissingData):
        outlook.build(config.strategy, {"state": "above_both", "as_of": "2026-11-17"}, sector_bars(config), doc, TODAY)


def test_stale_spy_regime_is_missing(config):
    with pytest.raises(MissingData, match="SPY regime"):
        outlook.build(config.strategy, {"state": "above_both", "as_of": "2026-11-16"},
                      sector_bars(config), calendar(), TODAY)


def test_missing_or_stale_sector_bar_is_not_substituted(config):
    series = sector_bars(config)
    series["XLK"] = [b for b in series["XLK"] if b["date"] != "2026-11-17"]
    with pytest.raises(MissingData, match="XLK"):
        outlook.build(config.strategy, {"state": "above_both", "as_of": "2026-11-17"}, series, calendar(), TODAY)


def test_missing_calendar_file_reports_missing(tmp_path, config):
    result = outlook.from_market(config.strategy, {"state": "above_both", "as_of": "2026-11-17"}, sector_bars(config), tmp_path, TODAY)
    assert result["label"] == "missing" and "missing" in outlook.render(result)


def test_no_incomplete_session_lookahead(config):
    series = sector_bars(config)
    before = outlook.build(config.strategy, {"state": "above_both", "as_of": "2026-11-17"}, series, calendar(), TODAY)
    for rows in series.values():
        rows.append({"date": TODAY.isoformat(), "close": 1})
    assert outlook.build(config.strategy, {"state": "above_both", "as_of": "2026-11-17"}, series, calendar(), TODAY) == before
