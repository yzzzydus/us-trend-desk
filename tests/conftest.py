import copy
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import load_config as lc  # noqa: E402
from risk_guard import Context  # noqa: E402


@pytest.fixture(scope="session")
def config():
    return lc.load_config()


def confirmed(config, account_id="9999999"):
    strategy = copy.deepcopy(config.strategy)
    strategy["accounts"]["competition_account_id"] = account_id
    return lc.Config(strategy=strategy, risk=config.risk, account_id=account_id)


def quote(price=100.0, mcap=5e11, status="NORMAL", open_price=None, ts_ms=None, name=None):
    return {"last_price": price, "open_price": open_price if open_price is not None else price,
            "prev_close_price": price, "total_market_val": mcap, "volume": 1e6, "sec_status": status,
            "name": name, "update_time_ms": ts_ms}


def fresh_quotes(config, price=100.0):
    return {t: quote(price) for t in config.strategy["universe"]}


def ctx(config, **kw):
    universe = config.strategy["universe"]
    base = dict(run="us_open", session_date=date(2026, 11, 18), account_id=config.account_id,
                quotes=fresh_quotes(config), stale={t: False for t in universe}, cash=100000.0,
                prev_close_equity=100000.0)
    base.update(kw)
    return Context(**base)


def position(ticker, shares=10, entry=100.0, stop=95.0, atr=2.5, entry_date="2026-11-17", **kw):
    p = {"trade_id": f"T-{ticker}", "ticker": ticker, "shares": shares, "initial_shares": shares,
         "entry_price": entry, "entry_date": entry_date, "initial_stop": stop, "stop": stop, "atr": atr,
         "highest_close": entry, "partial_done": False, "entry_fees": 0.99, "exit_fees": 0.0,
         "realized_pnl": 0.0, "market": "US", "initial_risk_usd": (entry - stop) * shares}
    p.update(kw)
    return p


def buy(ticker, shares=50, limit=100.0, stop=95.0, **kw):
    return {"ticker": ticker, "side": "BUY", "intent": "ENTER", "shares": shares, "limit_price": limit,
            "stop": stop, **kw}


def sell(ticker, shares=10, limit=100.0, **kw):
    return {"ticker": ticker, "side": "SELL", "intent": "EXIT", "shares": shares, "limit_price": limit,
            "stop": None, "exit_type": "stop", "trade_id": f"T-{ticker}", **kw}


def bars(n=80, start=100.0, growth=1.003, end=date(2026, 11, 17)):
    out = []
    for i in range(n):
        close = start * growth ** i
        d = end - timedelta(days=n - 1 - i)
        out.append({"date": d.isoformat(), "open": close, "high": close * 1.01, "low": close * 0.99,
                    "close": close, "volume": 1e6})
    return out


def write_raw(raw_dir: Path, config, now: datetime, session: date, n=80, overrides=None):
    """Synthetic MCP output: a snapshot stamped `now` and klines ending the day before `session`."""
    overrides = overrides or {}
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "klines").mkdir(exist_ok=True)
    ts = int(now.timestamp() * 1000)
    items = []
    for t in config.strategy["universe"]:
        series = bars(n, end=session - timedelta(days=1))
        last = series[-1]["close"]
        item = {"code": f"US.{t}", "name": f"{t} Name", "last_price": last, "open_price": last,
                "prev_close_price": last, "total_market_val": 5e11, "volume": 1e6, "sec_status": "NORMAL",
                "update_time": ts}
        item.update(overrides.get(t, {}))
        items.append(item)
        kl = [{"name": f"{t} Name", "date": int(b["date"].replace("-", "")),
               "time_key": f'{b["date"]} 00:00:00', "open_price": b["open"], "high_price": b["high"],
               "low_price": b["low"], "close_price": b["close"], "last_close_price": b["close"],
               "volume": b["volume"], "code": f"US.{t}"} for b in series]
        (raw_dir / "klines" / f"{t}.json").write_text(json.dumps({"ret_code": 0, "data": {"kline_list": kl}}))
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    (raw_dir / f"snapshot_{stamp}.json").write_text(
        json.dumps({"ret_code": 0, "data": {"snapshot_list": items}}))


def write_state(state_dir: Path, ledger=None, control="RUN", catalysts_date=None, config=None):
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "CONTROL.md").write_text(control + "\n")
    (state_dir / "ledger.json").write_text(json.dumps(ledger or {"positions": [], "peak_equity": 100000,
                                                                 "risk_multiplier": 1.0}))
    (state_dir / "runs.json").write_text("[]")
    if catalysts_date and config:
        scores = {t: {"score": 1, "reason": "test", "sources": ["test"], "label": "SOFT",
                      "as_of": "2026-11-17T21:30:00+08:00", "next_earnings_sessions": None}
                  for t in config.strategy["universe"]}
        (state_dir / "catalysts.json").write_text(json.dumps({"session_date": catalysts_date, "scores": scores}))


def write_skeptic(state_dir: Path, session: str, votes: dict) -> None:
    (state_dir / "skeptic.json").write_text(
        json.dumps({"session_date": session, "run": "pre_market", "votes": votes}))
