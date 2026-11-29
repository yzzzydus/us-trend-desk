import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "cloud" / "route_b"))

import seat_call  # noqa: E402


@pytest.mark.parametrize("now,expected", [
    ("2026-11-21T23:59:59+08:00", "temporary"),
    ("2026-11-22T00:00:00+08:00", "baseline"),
    ("2026-11-21T16:00:00+00:00", "baseline"),
    ("2026-11-23T09:00:00+08:00", "baseline"),
])
def test_temporary_model_reverts_at_cutoff(now, expected):
    seats = {"seats": {"scout": {"template_id": "baseline", "temporary_template": {
        "template_id": "temporary", "until": "2026-11-22T00:00:00+08:00"}}}}
    assert seat_call.seat_template("scout", seats, datetime.fromisoformat(now)) == expected


def test_seat_without_temporary_model_keeps_baseline():
    seats = {"seats": {"scout": {"template_id": "baseline"}}}
    assert seat_call.seat_template("scout", seats, datetime.fromisoformat("2026-11-18T00:00:00Z")) == "baseline"


@pytest.mark.parametrize("now,expected", [
    ("2026-11-21T23:59:59+08:00", "temporary"),
    ("2026-11-22T00:00:00+08:00", "baseline"),
])
def test_create_session_selects_template_using_actual_clock(monkeypatch, now, expected):
    seats = {"identity_id": "idn-test", "seats": {"scout": {
        "template_id": "baseline", "max_credit_cost": "8.00", "temporary_template": {
            "template_id": "temporary", "until": "2026-11-22T00:00:00+08:00"}}}}
    monkeypatch.setattr(seat_call, "utc_now", lambda: datetime.fromisoformat(now))
    sent = []
    monkeypatch.setattr(seat_call, "call", lambda method, url, bearer, body:
                        (sent.append(body) or {"id": "session-test"}))
    assert seat_call.create_session("scout", "test", "unused", seats) == "session-test"
    assert sent[0]["template_id"] == expected
    assert "unused" not in json.dumps(sent)


def test_parse_json_reply_handles_fences_and_prose():
    assert seat_call.parse_json_reply('```json\n{"NVDA": {"score": 1}}\n```') == {"NVDA": {"score": 1}}
    assert seat_call.parse_json_reply('Here you go: {"A": 0} trailing') == {"A": 0}
    with pytest.raises(ValueError):
        seat_call.parse_json_reply("no json here")


def test_extract_reply_takes_the_last_agent_message():
    events = [
        {"type": "user.message", "content": [{"type": "text", "text": "prompt"}]},
        {"type": "agent.tool_call", "content": [{"type": "text", "text": "search"}]},
        {"type": "agent.message", "content": [{"type": "text", "text": "first"}]},
        {"type": "agent.message", "content": [{"type": "text", "text": "final"}]},
    ]
    assert seat_call.extract_reply(events) == "final"


def test_extract_reply_reads_string_and_data_shapes():
    assert seat_call.extract_reply([{"type": "agent.message", "content": "plain"}]) == "plain"
    assert seat_call.extract_reply([{"type": "agent.message", "data": {"text": "nested"}}]) == "nested"
    assert seat_call.extract_reply([]) == ""


def test_credits_parsing():
    assert seat_call.credits_of({"usage": {"total_credits": 1.5}}) == 1.5
    assert seat_call.credits_of({"usage": [{"credits": 1}, {"credits": 2}]}) == 3.0
    assert seat_call.credits_of({}) is None


def test_log_call_appends_and_alerts_over_threshold(tmp_path, monkeypatch):
    monkeypatch.setattr(seat_call, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(seat_call, "STATE_DIR", tmp_path / "state")
    base = {"ts_sgt": "2026-11-18T21:35:00+08:00", "seat": "scout", "session_id": "s1", "budget": "8.00"}
    assert seat_call.log_call({**base, "credits": 4.0})["alert"] is False
    assert seat_call.log_call({**base, "credits": 12.5})["alert"] is True
    log = tmp_path / "logs" / "cloud_calls" / "2026-11-18.jsonl"
    assert len(log.read_text(encoding="utf-8").strip().splitlines()) == 2
    alerts = json.loads((tmp_path / "state" / "cloud_alerts.json").read_text(encoding="utf-8"))
    assert [a["credits"] for a in alerts["alerts"]] == [12.5]


def test_dry_run_needs_no_token(tmp_path, monkeypatch):
    monkeypatch.delenv("QODER_PAT", raising=False)
    result = seat_call.run_seat("scout", "prompt", title="t", out_path=tmp_path / "r.json", dry_run=True)
    assert result["dry_run"] is True and result["credits"] is None
    assert not (tmp_path / "r.json").exists()


@pytest.mark.parametrize("seat", ["scout", "skeptic", "coach"])
def test_manifest_routes_every_seat_through_qwen(seat):
    seats = seat_call.load_seats()
    spec = seats["seats"][seat]
    assert spec["model"] == "qmodel_latest"
    assert "temporary_template" not in spec
    for now in ("2026-11-20T00:00:00+08:00", "2026-11-23T09:00:00+08:00"):
        assert seat_call.seat_template(seat, seats, datetime.fromisoformat(now)) == spec["template_id"]
    assert seats["seats"]["scout"]["template_id"] != "tmpl_PLACEHOLDER_TEST_DEFAULT"


def test_seats_manifest_has_no_secrets():
    seats = seat_call.load_seats()
    assert seats["identity_id"].startswith("idn_")
    assert set(seats["seats"]) == {"scout", "skeptic", "coach"}
    text = seat_call.SEATS_PATH.read_text(encoding="utf-8").lower()
    for word in ("token", "bearer", "secret", "password"):
        assert word not in text
