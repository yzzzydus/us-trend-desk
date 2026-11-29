import json

import pytest

import market_data as md
import roll_bars
from desk_common import MissingData

NAME = "NVIDIA"


def bar(date, close, name=NAME):
    return {"date": date, "name": name, "time_key": f"{date} 00:00:00",
            "open_price": close - 1, "high_price": close + 1, "low_price": close - 2,
            "close_price": close, "volume": 1000}


def doc(bars):
    return {"ret_code": 0, "ret_msg": "success", "data": {"kline_list": bars}}


def test_merge_appends_new_bars_and_parser_accepts(tmp_path):
    prev = doc([bar(20261114, 100), bar(20261116, 101)])
    new = doc([bar(20261117, 102), bar(20261118, 103)])
    name, bars = roll_bars.merge_docs(prev, new)
    assert name == NAME
    assert [b["date"] for b in bars] == ["20261114", "20261116", "20261117", "20261118"]

    out = roll_bars.raw_doc(name, bars, keep=200)
    assert out["data"]["kline_list"][0]["name"] == NAME
    parsed = md.parse_klines(out, "NVIDIA")
    assert [b["date"] for b in parsed] == ["2026-11-14", "2026-11-16", "2026-11-17", "2026-11-18"]
    done = md.completed_bars(parsed, __import__("datetime").date(2026, 11, 18))
    assert done[-1]["date"] == "2026-11-17"


def test_same_date_same_values_is_idempotent(tmp_path):
    prev = doc([bar(20261117, 102)])
    new = doc([bar(20261117, 102)])
    _, bars = roll_bars.merge_docs(prev, new)
    assert len(bars) == 1


def test_same_date_different_values_is_an_error():
    with pytest.raises(ValueError, match="conflict"):
        roll_bars.merge_docs(doc([bar(20261117, 102)]), doc([bar(20261117, 105)]))


def test_session_date_drops_the_forming_bar():
    prev = doc([bar(20261116, 101)])
    new = doc([bar(20261117, 102), bar(20261118, 150)])
    _, bars = roll_bars.merge_docs(prev, new, "2026-11-18")
    assert [b["date"] for b in bars] == ["20261116", "20261117"]


def test_a_later_partial_bar_is_not_a_conflict():
    _, first = roll_bars.merge_docs(doc([bar(20261116, 101)]),
                                    doc([bar(20261117, 102), bar(20261118, 120)]), "2026-11-18")
    _, bars = roll_bars.merge_docs(roll_bars.raw_doc(NAME, first, 200),
                                   doc([bar(20261117, 102), bar(20261118, 155)]), "2026-11-18")
    assert [b["date"] for b in bars] == ["20261116", "20261117"]


def test_name_mismatch_is_an_error():
    with pytest.raises(ValueError, match="name mismatch"):
        roll_bars.merge_docs(doc([bar(20261117, 102)]), doc([bar(20261118, 103, name="Apple")]))


def test_nonzero_ret_code_is_an_error():
    with pytest.raises(ValueError, match="ret_code -1"):
        roll_bars.merge_docs({"ret_code": -1, "ret_msg": "bad"}, doc([bar(20261118, 103)]))


def test_roll_writes_every_ticker_and_reports_gaps(tmp_path):
    prev_dir, new_dir, out_dir = tmp_path / "prev", tmp_path / "new", tmp_path / "out"
    prev_dir.mkdir(), new_dir.mkdir()
    (prev_dir / "AAA.json").write_text(json.dumps(doc([bar(20261116, 10, "Aaa")])), encoding="utf-8")
    (prev_dir / "BBB.json").write_text(json.dumps(doc([bar(20261116, 20, "Bbb")])), encoding="utf-8")
    (new_dir / "AAA.json").write_text(json.dumps(doc([bar(20261117, 11, "Aaa")])), encoding="utf-8")

    report = roll_bars.roll(prev_dir, new_dir, out_dir, ["AAA", "BBB"], keep=200)
    assert report["errors"] == []
    assert report["missing"] == ["BBB: no new bars"]
    written = json.loads((out_dir / "AAA.json").read_text(encoding="utf-8"))
    assert [b["date"] for b in written["data"]["kline_list"]] == [20261116, 20261117]
    assert not (out_dir / "BBB.json").exists()


def test_keep_trims_oldest_bars():
    bars = [{"date": str(20260101 + i), "open": 100.0 + i, "high": 100.0 + i, "low": 100.0 + i,
             "close": 100.0 + i, "volume": 1000.0} for i in range(10)]
    out = roll_bars.raw_doc(NAME, bars, keep=3)
    assert [b["date"] for b in out["data"]["kline_list"]] == [20260108, 20260109, 20260110]
    md.parse_klines(out, NAME)


def test_cli_exit_codes(tmp_path, capsys):
    prev_dir, new_dir, out_dir = tmp_path / "prev", tmp_path / "new", tmp_path / "out"
    prev_dir.mkdir(), new_dir.mkdir()
    (prev_dir / "AAA.json").write_text(json.dumps(doc([bar(20261116, 10, "Aaa")])), encoding="utf-8")
    (new_dir / "AAA.json").write_text(json.dumps(doc([bar(20261117, 11, "Aaa")])), encoding="utf-8")
    code = roll_bars.main(["--prev", str(prev_dir), "--new", str(new_dir), "--out", str(out_dir)])
    assert code == 0
    (new_dir / "AAA.json").unlink()
    code = roll_bars.main(["--prev", str(prev_dir), "--new", str(new_dir), "--out", str(out_dir)])
    assert code == 1
    assert "no new bars" in capsys.readouterr().out
