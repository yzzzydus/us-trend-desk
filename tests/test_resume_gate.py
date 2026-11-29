"""Resume gate: show every ledger/broker difference; RUN only on the literal confirm word."""

from __future__ import annotations

import json

import pytest

import resume_gate
from desk_common import MissingData

ACC = "9900001"


def positions(*rows, acc=ACC):
    return {"ret_code": 0, "ret_msg": "success",
            "data": {"positions": [{"symbol": t, "market": 100, "qty": str(q), "acc_id": acc}
                                   for t, q in rows]}}


def put(state, ledger, control="HALT"):
    (state / "CONTROL.md").write_text(control + "\n", encoding="utf-8")
    (state / "ledger.json").write_text(json.dumps(ledger), encoding="utf-8")


def held(*rows, pending=()):
    return {"positions": [{"ticker": t, "shares": q} for t, q in rows], "pending_orders": list(pending)}


def control(state):
    return (state / "CONTROL.md").read_text(encoding="utf-8").strip()


def test_check_shows_every_difference_and_never_writes(tmp_path):
    put(tmp_path, held(("GLD", 6)))
    summary = resume_gate.report(tmp_path, positions(("NVDA", 3)), ACC)
    assert summary["control"] == "HALT"
    assert summary["differences"] == [{"ticker": "GLD", "ledger": 6, "broker": 0},
                                      {"ticker": "NVDA", "ledger": 0, "broker": 3}]
    assert control(tmp_path) == "HALT"


def test_resume_without_the_literal_word_refuses(tmp_path):
    put(tmp_path, held(("GLD", 6)))
    code, summary = resume_gate.resume(tmp_path, positions(("GLD", 6)), ACC, None)
    assert code == 1 and summary["refused"].startswith("--confirm")
    code, summary = resume_gate.resume(tmp_path, positions(("GLD", 6)), ACC, "RESUME")
    assert code == 1 and control(tmp_path) == "HALT"


def test_resume_refuses_while_the_book_differs(tmp_path):
    put(tmp_path, held(("GLD", 6)))
    code, summary = resume_gate.resume(tmp_path, positions(), ACC, "resume")
    assert code == 1 and summary["refused"].startswith("book differs")
    assert summary["differences"] == [{"ticker": "GLD", "ledger": 6, "broker": 0}]
    assert control(tmp_path) == "HALT"


def test_resume_sets_run_only_after_a_matching_book_and_the_word(tmp_path):
    put(tmp_path, held(("GLD", 6), pending=[{"approval_id": "a", "filled_qty": 6, "status": "FILLED_ALL"}]))
    code, summary = resume_gate.resume(tmp_path, positions(("GLD", 6)), ACC, "resume")
    assert code == 0 and summary["resumed"] is True and summary["previous_control"] == "HALT"
    assert summary["pending_orders"] == [{"approval_id": "a", "filled_qty": 6, "status": "FILLED_ALL"}]
    assert control(tmp_path) == "RUN"


def test_a_reply_from_another_account_is_refused(tmp_path):
    put(tmp_path, held())
    with pytest.raises(MissingData, match="another account"):
        resume_gate.report(tmp_path, positions(("GLD", 1), acc="9900002"), ACC)
    assert control(tmp_path) == "HALT"


def test_signed_positions_must_match(tmp_path):
    put(tmp_path, held(("GLD", 6)))
    summary = resume_gate.report(tmp_path, positions(("US.GLD", -6)), ACC)
    assert summary["differences"] == [{"ticker": "GLD", "ledger": 6, "broker": -6}]


def test_missing_ledger_is_missing_data(tmp_path):
    (tmp_path / "CONTROL.md").write_text("HALT\n")
    with pytest.raises(MissingData, match="ledger"):
        resume_gate.report(tmp_path, positions(), ACC)


def test_cli_check_and_resume(tmp_path, config):
    put(tmp_path, held(("GLD", 6)))
    raw = tmp_path / "positions.json"
    raw.write_text(json.dumps(positions(("GLD", 6), acc=config.account_id)), encoding="utf-8")
    out = tmp_path / "resume.json"
    common = ["--positions", str(raw), "--state-dir", str(tmp_path), "--json", str(out)]
    assert resume_gate.main(["check", *common]) == 0 and control(tmp_path) == "HALT"
    assert resume_gate.main(["resume", *common]) == 1 and control(tmp_path) == "HALT"
    assert resume_gate.main(["resume", "--confirm", "resume", *common]) == 0
    assert control(tmp_path) == "RUN"
    assert json.loads(out.read_text(encoding="utf-8"))["resumed"] is True
