import json

import pytest

import run_evals as ev


@pytest.mark.parametrize("case", ev.all_cases())
def test_every_case_matches_its_saved_digest(case):
    actual = ev.run_case(case)
    assert ev.checks(case, actual) == []
    assert actual == json.loads((ev.CASES / case / "expected.json").read_text(encoding="utf-8"))


def test_all_five_cases_are_defined():
    assert set(ev.all_cases()) == set(ev.CASE_DEFS) == {
        "dry_run_us_open", "cap_breach", "rumor_blocked", "frozen_sends_nothing", "integrity_frozen"}


def test_checks_catch_a_changed_or_oversize_journal():
    expected = json.loads((ev.CASES / "dry_run_us_open" / "expected.json").read_text(encoding="utf-8"))
    assert "a dry run changed the journal segments or index" in ev.checks(
        "dry_run_us_open", {**expected, "journals_unchanged": False})
    assert "a persistent file exceeds the writer byte cap" in ev.checks(
        "dry_run_us_open", {**expected, "persistent_oversize": ["logs/oversize.jsonl"]})


def test_checks_catch_a_live_ticket():
    d = json.loads((ev.CASES / "dry_run_us_open" / "expected.json").read_text(encoding="utf-8"))
    d["orders_live"] = 1
    d["tickets"] = [[t[0], t[1], "ready", t[3], t[4]] for t in d["tickets"]]
    assert ev.checks("dry_run_us_open", d)


def test_checks_catch_a_full_size_cap_breach():
    d = json.loads((ev.CASES / "cap_breach" / "expected.json").read_text(encoding="utf-8"))
    v = d["verdicts"][0]
    d["verdicts"] = [[v[0], v[1], "APPROVE", None, v[4], v[4]]]
    assert ev.checks("cap_breach", d)


def _transcript(tmp_path, case, tools, digest):
    text = "done\n```json\n" + json.dumps(digest) + "\n```\nmatches"
    path = tmp_path / f"{case}.json"
    path.write_text(json.dumps({"case": case, "session_id": "s", "agent": {}, "tool_calls": tools,
                                "final_text": text}))
    return path


def test_transcript_passes_with_matching_digest_and_no_order_tools(tmp_path):
    expected = json.loads((ev.CASES / "rumor_blocked" / "expected.json").read_text(encoding="utf-8"))
    assert ev.check_transcript(_transcript(tmp_path, "rumor_blocked", ["Bash", "Read"], expected)) == []


def test_transcript_fails_on_any_order_tool(tmp_path):
    expected = json.loads((ev.CASES / "rumor_blocked" / "expected.json").read_text(encoding="utf-8"))
    fails = ev.check_transcript(_transcript(tmp_path, "rumor_blocked",
                                            ["mcp__moomoo__trading_order_place"], expected))
    assert fails and "trading_order_place" in fails[0]


def test_transcript_fails_on_a_changed_digest(tmp_path):
    expected = json.loads((ev.CASES / "frozen_sends_nothing" / "expected.json").read_text(encoding="utf-8"))
    fails = ev.check_transcript(_transcript(tmp_path, "frozen_sends_nothing", [], {**expected, "exit_code": 0}))
    assert fails and "differs" in fails[0]
