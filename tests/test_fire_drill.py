from load_config import load_config

import fire_drill


def test_all_fifteen_fire_drill_cases_are_handled_by_code():
    rows = fire_drill.row(load_config())
    assert [r["case"] for r in rows] == list(range(1, 16))
    assert [r["trigger"] for r in rows if not r["pass"]] == []
