"""Rebuild the open-position block of the ledger from broker positions.

Used by run_cycle.py when the previous memory sync failed and state/ledger.json cannot be
trusted. Broker quantities are the source of truth. Desk-side metadata (entry, stop, ATR,
trade id) is kept only for tickers the broker confirms; anything the broker shows that the
ledger does not know, or the ledger holds but the broker does not, is a mismatch and freezes
the desk. Nothing is invented.
"""

from __future__ import annotations


def rebuild(old: dict, broker_positions: dict) -> tuple[dict, list[str]]:
    problems: list[str] = []
    known: dict[str, dict] = {}
    for position in old.get("positions") or []:
        ticker = position.get("ticker")
        if not isinstance(ticker, str) or not ticker:
            problems.append("ledger position without a ticker")
        elif ticker in known:
            problems.append(f"{ticker}: duplicate ledger position")
        else:
            known[ticker] = position

    broker: dict[str, int] = {}
    for ticker, qty in (broker_positions or {}).items():
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or qty < 0:
            problems.append(f"{ticker}: broker quantity is not a number")
            continue
        if qty > 0:
            broker[str(ticker)] = int(qty)

    problems += [f"{t}: at broker but not in the ledger" for t in sorted(set(broker) - set(known))]
    problems += [f"{t}: in the ledger but not at the broker" for t in sorted(set(known) - set(broker))]
    if problems:
        return old, problems

    positions = []
    for ticker in sorted(known):
        position = dict(known[ticker])
        qty = broker[ticker]
        if qty != position.get("shares"):
            if qty > int(position.get("shares") or 0):
                position["initial_shares"] = max(int(position.get("initial_shares") or 0), qty)
            position["shares"] = qty
            position["shares_rebuilt"] = True
        positions.append(position)
    return {**old, "positions": positions}, []
