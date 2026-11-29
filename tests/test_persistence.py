import json
from datetime import date, timedelta

import pytest

import coach_gate
import dashboard_report as dr
import persistence_audit as pa
import trade_journal as tj
from desk_common import (CHUNK_KEY, MEMORY_FILE_BYTES, MEMORY_HARD_BYTES, MissingData, append_text,
                         read_json, read_text, utf8_chunks, write_json, write_text)


def test_utf8_chunks_preserve_boundaries():
    text = "漢字é\n" * MEMORY_FILE_BYTES
    chunks = utf8_chunks(text)
    assert b"".join(chunks).decode("utf-8") == text
    assert all(len(chunk) <= MEMORY_FILE_BYTES for chunk in chunks)
    assert all(chunk.decode("utf-8") for chunk in chunks)


@pytest.mark.parametrize("relative", ["memory/CHANGELOG.md", "memory/lessons.md", "memory/catalysts.md",
                                     "memory/cases/case.md", "logs/post_mortem/report.md"])
def test_large_memories_are_lossless_and_capped(tmp_path, relative):
    path = tmp_path / relative
    text = "évidence\n" * MEMORY_FILE_BYTES
    write_text(path, text)
    assert read_text(path) == text
    append_text(path, "next run\n")
    assert read_text(path) == text + "next run\n"
    assert all(file.stat().st_size <= MEMORY_FILE_BYTES for file in tmp_path.rglob("*") if file.is_file())


@pytest.mark.parametrize("name", ["ledger.json", "runs.json", "candidates.json", "broker_positions.json",
                                 "approved_orders.json", "integrity.json"])
def test_json_snapshot_history_is_not_dropped(tmp_path, name):
    path = tmp_path / "state" / name
    doc = {"records": [{"id": i, "evidence": "漢" * 200} for i in range(500)]}
    write_json(path, doc)
    assert CHUNK_KEY in json.loads(path.read_text())
    assert read_json(path) == doc
    doc["records"].append({"id": "next run", "risk_input": 1})
    write_json(path, doc)
    assert read_json(path) == doc
    assert all(file.stat().st_size <= MEMORY_FILE_BYTES for file in tmp_path.rglob("*") if file.is_file())


def test_chunk_corruption_and_missing_parts_fail_closed(tmp_path):
    path = tmp_path / "state.json"
    write_json(path, {"text": "a" * (MEMORY_FILE_BYTES + 1)})
    parts = list(tmp_path.glob("state.json.parts/*/*.txt"))
    parts[0].write_text("corrupt")
    with pytest.raises(MissingData, match="missing or corrupt"):
        read_json(path)
    parts[0].unlink()
    with pytest.raises(MissingData, match="missing or corrupt"):
        read_json(path)


def test_non_text_memory_is_refused_before_write(tmp_path):
    with pytest.raises(MissingData, match="non-text"):
        write_text(tmp_path / "note.md", "before\x00after")
    assert not (tmp_path / "note.md").exists()


def test_audit_measures_bytes_and_marks_unobserved_growth_missing(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "CHANGELOG.md").write_bytes("é\n".encode("utf-8"))
    report = pa.audit(tmp_path, date(2026, 11, 18), date(2026, 11, 30))
    assert report["changelog_bytes"] == len("é\n".encode("utf-8")) == 3
    assert report["calendar_days_inclusive"] == 13
    assert report["total_current_bytes"] == 3
    row = report["files"][0]
    assert row["kib"] == 3 / 1024 and row["seeded"]
    assert row["per_run_growth_bytes"] == "missing"
    assert "memory/cases" in report["missing_paths"]
    with pytest.raises(ValueError):
        pa.audit(tmp_path, date(2026, 11, 30), date(2026, 11, 18))


def test_audit_flags_current_oversize_without_rewriting(tmp_path):
    path = tmp_path / "state" / "ledger.json"
    path.parent.mkdir()
    text = "x" * MEMORY_HARD_BYTES
    path.write_text(text)
    report = pa.audit(tmp_path, date(2026, 11, 18), date(2026, 11, 30))
    assert report["files"][0]["at_hard_cap"] and report["files"][0]["over_writer_cap"]
    assert path.read_text() == text


def test_decision_near_cap_rotates_without_rewriting_existing_file(tmp_path):
    day = date(2026, 11, 18)
    row = tj.decision_record(action="SKIP", ticker="SPY", catalyst_reason="")
    overhead = len((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
    row["catalyst_reason"] = "é" * ((MEMORY_FILE_BYTES - overhead - 64) // 2)
    tj.append_decisions([row], tmp_path, session=day)
    first = tmp_path / "decisions" / "2026-11-18.jsonl"
    before = first.read_bytes()
    tj.append_decisions([{"action": "SKIP", "ticker": "QQQ"}], tmp_path, session=day)
    paths = tj.journal_paths(tmp_path, "decisions")
    assert len(paths) == 2 and paths[1].name == "2026-11-18-000001.jsonl"
    assert first.read_bytes() == before
    assert [row["ticker"] for row in tj.read_decisions(tmp_path)] == ["SPY", "QQQ"]
    assert all(path.stat().st_size <= MEMORY_FILE_BYTES for path in paths)


def test_csv_near_cap_rotates_with_one_header_per_segment(tmp_path):
    row = {"session_date": "2026-11-18", "ticker": "SPY", "filled_qty": 1, "trade_id": ""}
    overhead = len(tj._csv_bytes(tj.FILL_FIELDS)) + len(tj._csv_bytes(tj.FILL_FIELDS, row))
    row["trade_id"] = "x" * (MEMORY_FILE_BYTES - overhead - 16)
    tj.append_fills([row], tmp_path)
    first = tj.journal_paths(tmp_path, "fills")[0]
    before = first.read_bytes()
    tj.append_fills([{"session_date": "2026-11-18", "ticker": "QQQ", "filled_qty": 1}], tmp_path)
    paths = tj.journal_paths(tmp_path, "fills")
    assert len(paths) == 2 and first.read_bytes() == before
    assert all(path.read_text().count("ordered_qty") == 1 for path in paths)
    assert [row["ticker"] for row in tj.read_fills(tmp_path)] == ["SPY", "QQQ"]
    assert all(path.stat().st_size <= MEMORY_FILE_BYTES for path in paths)


def test_equity_rotation_preserves_last_close_across_segments(tmp_path):
    row = {"session_date": "2026-11-18", "equity": 100000, "source": ""}
    overhead = len(tj._csv_bytes(tj.EQUITY_FIELDS)) + len(tj._csv_bytes(tj.EQUITY_FIELDS, row))
    row["source"] = "x" * (MEMORY_FILE_BYTES - overhead - 16)
    tj.append_equity(row, tmp_path)
    tj.append_equity({"session_date": "2026-11-18", "equity": 100001}, tmp_path)
    assert len(tj.journal_paths(tmp_path, "equity")) == 2
    assert tj.daily_closes(tmp_path) == [("2026-11-18", 100001)]


def test_journal_day_boundaries_and_index_are_bounded(tmp_path):
    start, through = date(2026, 11, 18), date(2026, 11, 30)
    for offset in range((through - start).days + 1):
        day = start + timedelta(days=offset)
        tj.append_decisions([{"action": "SKIP", "ticker": str(offset)}], tmp_path, session=day)
        tj.append_equity({"session_date": day.isoformat(), "equity": 100000}, tmp_path)
    rows = tj.read_decisions(tmp_path)
    assert len(rows) == 13 and rows[0]["ticker"] == "0" and rows[-1]["ticker"] == "12"
    index = read_json(tmp_path / "index.json")
    assert set(index["current"]) == {"decisions", "equity"}
    assert (tmp_path / "index.json").stat().st_size < 1024
    assert tj.journal_inventory(tmp_path)["equity"] == 13


def test_oversize_record_is_refused_before_any_batch_append(tmp_path):
    with pytest.raises(MissingData, match="record exceeds"):
        tj.append_decisions([{"action": "SKIP"}, {"action": "SKIP", "catalyst_reason": "a" * MEMORY_HARD_BYTES}],
                            tmp_path, session=date(2026, 11, 18))
    assert tj.read_decisions(tmp_path) == [] and not (tmp_path / "index.json").exists()


def test_missing_journal_date_is_not_replaced_with_current_date(tmp_path):
    with pytest.raises(MissingData, match="date or timestamp"):
        tj.append_decisions([{"action": "SKIP"}], tmp_path)
    with pytest.raises(MissingData, match="date or timestamp"):
        tj.append_fills([{"ticker": "SPY"}], tmp_path)


def test_stale_index_cannot_hide_or_overwrite_segments(tmp_path):
    tj.append_decisions([{"action": "SKIP", "ticker": "SPY"}], tmp_path, session=date(2026, 11, 18))
    write_json(tmp_path / "index.json", {"version": 1, "current": {}})
    tj.append_decisions([{"action": "SKIP", "ticker": "QQQ"}], tmp_path, session=date(2026, 11, 18))
    assert [row["ticker"] for row in tj.read_decisions(tmp_path)] == ["SPY", "QQQ"]


def test_coach_changelog_near_cap_preserves_all_history(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    prior = "# CHANGELOG\n" + "historical\n" * MEMORY_FILE_BYTES
    write_text(path, prior)
    coach_gate.record({"key": "test", "from": 1, "to": 2}, None, changelog=path, day="2026-11-18")
    assert read_text(path).startswith(prior.rstrip("\n"))
    assert "gate FAIL" in read_text(path)
    assert all(file.stat().st_size <= MEMORY_FILE_BYTES for file in tmp_path.rglob("*") if file.is_file())


def test_journal_lock_rejects_overlap_and_releases(tmp_path):
    with tj.journal_lock(tmp_path):
        with pytest.raises(MissingData, match="writer already active"):
            tj.append_equity({"session_date": "2026-11-18", "equity": 100000}, tmp_path)
    tj.append_equity({"session_date": "2026-11-18", "equity": 100000}, tmp_path)
    assert len(tj.read_equity(tmp_path)) == 1


def test_csv_control_characters_are_refused(tmp_path):
    with pytest.raises(MissingData, match="non-text journal"):
        tj.append_fills([{"session_date": "2026-11-18", "ticker": "SPY", "trade_id": "bad\x00id"}], tmp_path)
    assert tj.read_fills(tmp_path) == []


def test_size_audit_freezes_an_oversize_mount(tmp_path):
    path = tmp_path / "memory" / "CHANGELOG.md"
    path.parent.mkdir()
    path.write_bytes(b"x" * (MEMORY_FILE_BYTES + 1))
    code = pa.main(["--root", str(tmp_path), "--as-of", "2026-11-18", "--through", "2026-11-30",
                    "--check", "--freeze-state", str(tmp_path / "state")])
    assert code == 3
    assert read_text(tmp_path / "state" / "CONTROL.md") == "FROZEN\n"
    assert read_json(tmp_path / "state" / "integrity.json")["oversized"] == ["memory/CHANGELOG.md"]


def test_dashboard_paginates_and_keeps_full_json(tmp_path, config):
    data = dr.build(config, {"positions": []}, {}, "RUN", tmp_path / "logs",
                    {"session_date": "2026-11-18", "run": "daily_review"})
    rows = [{"session_date": "2026-11-18", "trade_id": f"TEST-{i}-" + "x" * 100,
             "ticker": "SPY", "side": "BUY", "filled_qty": 1, "test_fire": True} for i in range(1000)]
    data["participation"]["test_trades"] = rows
    dr.write(data, tmp_path / "dashboard")
    pages = sorted((tmp_path / "dashboard").glob("*.html"))
    assert len(pages) > 1 and "Next" in (tmp_path / "dashboard" / "index.html").read_text()
    displayed = []
    for page in pages:
        text = page.read_text(encoding="utf-8")
        payload = text.split('<script id="data" type="application/json">', 1)[1].split("</script>", 1)[0]
        displayed.extend(json.loads(payload)["participation"]["test_trades"])
    assert displayed == rows
    assert read_json(tmp_path / "dashboard" / "data.json") == data
    assert all(file.stat().st_size <= MEMORY_FILE_BYTES for file in tmp_path.rglob("*") if file.is_file())
