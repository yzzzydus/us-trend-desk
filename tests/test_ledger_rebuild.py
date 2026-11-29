import copy

from conftest import position
from ledger_rebuild import rebuild


def ledger(*positions):
    return {"positions": list(positions), "peak_equity": 100000, "risk_multiplier": 1.0,
            "pending_orders": [{"approval_id": "P"}]}


def test_matching_positions_are_kept_with_metadata():
    old = ledger(position("NVDA", shares=10))
    out, problems = rebuild(copy.deepcopy(old), {"NVDA": 10})
    assert problems == []
    assert out["positions"][0]["stop"] == old["positions"][0]["stop"]
    assert out["positions"][0]["trade_id"] == "T-NVDA"
    assert out["pending_orders"] == old["pending_orders"]


def test_quantity_difference_is_rebuilt_from_the_broker():
    out, problems = rebuild(ledger(position("NVDA", shares=10)), {"NVDA": 7})
    assert problems == []
    assert out["positions"][0]["shares"] == 7
    assert out["positions"][0]["shares_rebuilt"] is True
    assert out["positions"][0]["initial_shares"] == 10


def test_a_bigger_broker_quantity_raises_initial_shares():
    out, problems = rebuild(ledger(position("NVDA", shares=10)), {"NVDA": 14})
    assert problems == []
    assert out["positions"][0]["initial_shares"] == 14


def test_unknown_broker_position_freezes():
    out, problems = rebuild(ledger(), {"NVDA": 5})
    assert out["positions"] == []
    assert problems == ["NVDA: at broker but not in the ledger"]


def test_ledger_position_missing_at_broker_freezes():
    _, problems = rebuild(ledger(position("XLE", shares=4)), {})
    assert problems == ["XLE: in the ledger but not at the broker"]


def test_duplicates_and_bad_quantities_are_problems():
    old = {"positions": [position("NVDA"), position("NVDA")]}
    _, problems = rebuild(old, {"NVDA": 10})
    assert problems == ["NVDA: duplicate ledger position"]
    _, problems = rebuild(ledger(position("XLE")), {"XLE": "10"})
    assert "XLE: broker quantity is not a number" in problems
