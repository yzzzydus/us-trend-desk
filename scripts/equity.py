"""Account equity: ledger-based while the account id is "unconfirmed", broker-based once confirmed."""

from __future__ import annotations

from desk_common import MissingData
from load_config import Config


def ledger_cash(ledger: dict, config: Config) -> float:
    start = config.strategy["accounts"]["starting_equity_usd"]
    cost = sum(p["entry_price"] * p["shares"] for p in ledger.get("positions", []))
    return start + ledger.get("realized_pnl", 0.0) - ledger.get("fees_paid", 0.0) - cost


def ledger_equity(ledger: dict, quotes: dict, config: Config) -> float:
    value = 0.0
    for p in ledger.get("positions", []):
        last = (quotes.get(p["ticker"]) or {}).get("last_price")
        if not isinstance(last, (int, float)):
            raise MissingData(f"quote for open position {p['ticker']}")
        value += last * p["shares"]
    return ledger_cash(ledger, config) + value


def account_equity(config: Config, ledger: dict, quotes: dict, broker_cash: dict | None) -> dict:
    """Returns {equity, cash, source, ledger_equity, diff}. Confirmed accounts need broker figures."""
    led_eq = ledger_equity(ledger, quotes, config)
    led_cash = ledger_cash(ledger, config)
    if not config.account_confirmed:
        return {"equity": led_eq, "cash": led_cash, "source": "ledger", "ledger_equity": led_eq, "diff": None}
    if not broker_cash or str(broker_cash.get("acc_id")) != config.account_id:
        raise MissingData("broker cash info for the competition account")
    total, cash = broker_cash.get("total_asset"), broker_cash.get("cash")
    if not isinstance(total, (int, float)) or not isinstance(cash, (int, float)):
        raise MissingData("broker total_asset or cash")
    return {"equity": float(total), "cash": float(cash), "source": "broker", "ledger_equity": led_eq,
            "diff": float(total) - led_eq}
