"""Owner-only resume: diff the ledger against a fresh broker positions reply, RUN only on `resume`.

A HALT stops the desk until a human clears it. Clearing it is a two-step owner action:

  python scripts/resume_gate.py check  --positions <raw sim_trade_position_list reply>
  python scripts/resume_gate.py resume --positions <same reply> --confirm resume

`check` is read-only and always shows every ledger/broker position difference. `resume` refuses
while any difference remains (fix the book first), refuses without the literal token, and only
then writes RUN to state/CONTROL.md. This script never sends orders and never edits the ledger.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import order_phase
from desk_common import STATE_DIR, MissingData, read_json
from load_config import RISK_PATH, STRATEGY_PATH, load_config

CONFIRM_WORD = "resume"


def _ticker(row: dict) -> str:
    code = str(row.get("symbol") or row.get("code") or row.get("stock_code") or "")
    ticker = code.removeprefix("US.")
    if not ticker:
        raise MissingData("missing: position row has no symbol")
    return ticker


def broker_positions(doc: dict, account: str) -> dict[str, float]:
    """Signed broker quantity per ticker; account identity is enforced by parse_positions."""
    doc = order_phase.parse_positions(doc, account)
    out: dict[str, float] = {}
    for row in doc["data"]["positions"]:
        out[_ticker(row)] = out.get(_ticker(row), 0.0) + float(row.get("qty") or 0)
    return {ticker: qty for ticker, qty in out.items() if qty}


def ledger_positions(ledger: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in ledger.get("positions") or []:
        shares = row.get("shares", row.get("qty", 0))
        out[row["ticker"]] = out.get(row["ticker"], 0.0) + float(shares)
    return {ticker: qty for ticker, qty in out.items() if qty}


def differences(ledger: dict, broker: dict[str, float]) -> list[dict]:
    held = ledger_positions(ledger)
    return [{"ticker": ticker, "ledger": held.get(ticker, 0), "broker": broker.get(ticker, 0)}
            for ticker in sorted(set(held) | set(broker))
            if held.get(ticker, 0) != broker.get(ticker, 0)]


def report(state: Path, doc: dict, account: str) -> dict:
    ledger_path = Path(state) / "ledger.json"
    if not ledger_path.is_file():
        raise MissingData("missing: ledger")
    ledger = read_json(ledger_path)
    broker = broker_positions(doc, account)
    control_path = Path(state) / "CONTROL.md"
    control = control_path.read_text(encoding="utf-8").strip() if control_path.is_file() else "missing"
    pending = [{"approval_id": o.get("approval_id"), "filled_qty": o.get("filled_qty"),
                "status": o.get("status")} for o in ledger.get("pending_orders") or []]
    return {"control": control, "differences": differences(ledger, broker),
            "ledger": ledger_positions(ledger), "broker": broker, "pending_orders": pending}


def resume(state: Path, doc: dict, account: str, confirm: str | None) -> tuple[int, dict]:
    summary = report(state, doc, account)
    if confirm != CONFIRM_WORD:
        return 1, {"refused": f"--confirm must be exactly: {CONFIRM_WORD}", **summary}
    if summary["differences"]:
        return 1, {"refused": "book differs from the broker; reconcile before resume", **summary}
    (Path(state) / "CONTROL.md").write_text("RUN\n", encoding="utf-8")
    return 0, {"resumed": True, "previous_control": summary["control"], **summary}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("check", "resume"))
    parser.add_argument("--positions", required=True, help="raw sim_trade_position_list reply file")
    parser.add_argument("--confirm", default=None, help=f"with resume: the literal word {CONFIRM_WORD}")
    parser.add_argument("--json", default=None, help="write the summary here")
    parser.add_argument("--state-dir", default=str(STATE_DIR))
    parser.add_argument("--strategy", default=str(STRATEGY_PATH))
    parser.add_argument("--risk", default=str(RISK_PATH))
    args = parser.parse_args(argv)

    config = load_config(args.strategy, args.risk)
    account = config.strategy["accounts"]["competition_account_id"]
    try:
        doc = read_json(Path(args.positions))
        if args.action == "check":
            code, summary = 0, report(Path(args.state_dir), doc, account)
        else:
            code, summary = resume(Path(args.state_dir), doc, account, args.confirm)
    except MissingData as exc:
        print(f"missing: {exc}")
        return 1
    if args.json:
        Path(args.json).write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
