"""Final-flatten retry ladder: timing, holdings and limit-price helpers (no broker access).

The configured flatten run retries a working or partial exit with a deeper claimed limit about
every `check_after_seconds`, then sends one claimed market order for the exact remainder at
`market_minutes_before_close`. Nothing here sends, claims or posts; scheduled_run owns that.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import order_reports
from desk_common import MissingData


def holdings(positions_doc: dict, account: str) -> dict[str, int]:
    """Non-zero broker holdings by ticker from one saved position_list reply."""
    data = (positions_doc or {}).get("data") or {}
    rows = data.get("positions")
    if not isinstance(rows, list):
        raise MissingData("missing: broker positions list")
    totals: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise MissingData("missing: invalid broker position row")
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not symbol.startswith("US."):
            raise MissingData("missing: US broker position symbol")
        for key in ("acc_id", "account_id"):
            if key in row and str(row[key]) != account:
                raise MissingData("refused: position row from another account")
        qty = order_reports._quantity(row.get("qty"), "position qty")
        ticker = symbol.removeprefix("US.")
        totals[ticker] = totals.get(ticker, 0) + qty
    return {ticker: qty for ticker, qty in totals.items() if qty}


def next_leg(now: datetime, close: datetime, settings: dict, attempt: int) -> dict | None:
    """Limit or market, plus when to wait for it. None once the session has closed."""
    if now >= close:
        return None
    market_at = close - timedelta(minutes=int(settings["market_minutes_before_close"]))
    wait = timedelta(seconds=int(settings["check_after_seconds"]))
    if now >= market_at or int(attempt) >= int(settings["max_attempts"]):
        return {"kind": "market", "retry_after": None if now >= market_at else market_at}
    if now + wait > market_at:
        return {"kind": "market", "retry_after": market_at}
    return {"kind": "limit", "retry_after": now + wait}


def leg_limit(last: float, config, settings: dict, attempt: int) -> float:
    """Marketable limit for one retry, deeper each attempt and inside the deviation guard."""
    base = float(config.strategy["entry"]["order"]["offset_pct"])
    offset = base + float(settings["aggress_step_pct"]) * max(int(attempt) - 1, 0)
    cap = float(config.risk["limits"]["max_price_deviation_pct"]) * 0.9
    return round(float(last) * (1 - min(offset, cap) / 100), 2)
