import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import order_reports  # noqa: E402
import order_run  # noqa: E402


AID = "20261118-us_open-NVDA-3f2c1b9a00"
OTHER = "20261118-us_open-SPY-aa11bb22cc"

SYMBOLIC_STATUSES = [
    ("UNSUBMITTED", "UNSUBMITTED"),
    ("WAITING_SUBMIT", "WAITING_SUBMIT"),
    ("SUBMITTING", "SUBMITTING"),
    ("SUBMITTED", "SUBMITTED"),
    ("FILLED_PART", "FILLED_PART"),
    ("FILLED_ALL", "FILLED_ALL"),
    ("FILLED", "FILLED_ALL"),
    ("CANCELLING_PART", "CANCELLING_PART"),
    ("CANCELLING_ALL", "CANCELLING_ALL"),
    ("CANCELLED_PART", "CANCELLED_PART"),
    ("CANCELLED_ALL", "CANCELLED_ALL"),
    ("CANCELLED", "CANCELLED_ALL"),
    ("CANCELED", "CANCELLED_ALL"),
    ("FAILED", "FAILED"),
    ("SUBMIT_FAILED", "FAILED"),
    ("REJECTED", "FAILED"),
    ("DISABLED", "FAILED"),
    ("DELETED", "DELETED"),
]
INVALID_STATUSES = [
    None, "", " ", 0, -1, 8, 9, 10, 1.0, 4.0, True, False,
    "0", "8", "12", "1.0", "04", "+4", "4e0", "UNKNOWN", "NONE", "NaN", "NOT_FILLED",
    "FILLED_SOMETHING", "CANCEL_REQUESTED", "CANCELLED_PENDING", "REJECT_PENDING", {}, [],
]


def broker_row(**kw):
    row = {"order_id": 7, "order_status": "FILLED_ALL", "order_qty": 10, "dealt_qty": 10,
           "dealt_avg_price": 190.25, "remark": AID}
    row.update(kw)
    return row


def test_order_rows_reads_nested_lists():
    assert order_reports.order_rows({"data": {"order_list": [{"a": 1}]}}) == [{"a": 1}]
    assert order_reports.order_rows({"data": [{"a": 1}]}) == [{"a": 1}]
    assert order_reports.order_rows([{"a": 1}]) == [{"a": 1}]
    assert order_reports.order_rows({"order_id": 7}) == [{"order_id": 7}]


@pytest.mark.parametrize("doc", [None, 1, "orders", {"data": None}, {"orders": {}},
                                      {"data": {"order_list": [None]}}, [False]])
def test_order_rows_refuses_malformed_documents(doc):
    with pytest.raises(ValueError, match="missing: invalid order list"):
        order_reports.order_rows(doc)


def test_match_filled_order_by_remark():
    reports, missing = order_reports.match_reports([broker_row()], [AID, OTHER])
    assert reports[AID] == {"order_id": "7", "status": "FILLED_ALL", "raw_status": "FILLED_ALL",
                            "filled_qty": 10, "avg_fill_price": 190.25}
    assert missing == [OTHER]


@pytest.mark.parametrize("prefix", ["", "TEST_FIRE "])
@pytest.mark.parametrize("status, filled", [("SUBMITTED", 0), ("FILLED_PART", 5),
                                           ("FILLED_ALL", 10), ("CANCELLED_PART", 5)])
def test_test_fire_prefix_still_matches(prefix, status, filled):
    rows = [broker_row(order_status=status, dealt_qty=filled, remark=prefix + AID)]
    reports, missing = order_reports.match_reports(rows, [AID])
    assert reports[AID]["status"] == status and reports[AID]["filled_qty"] == filled
    assert missing == []


@pytest.mark.parametrize("raw, expected", SYMBOLIC_STATUSES)
def test_status_normalization_is_explicit_and_preserves_raw_status(raw, expected):
    raw = "  " + raw.lower() + "  "
    assert order_reports.normalize_status(raw) == expected
    reports, missing = order_reports.match_reports([broker_row(order_status=raw)], [AID])
    assert missing == []
    assert reports[AID]["status"] == expected
    assert reports[AID]["raw_status"] == raw


@pytest.mark.parametrize("raw,expected", [
    (1, "WAITING_SUBMIT"), (2, "SUBMITTED"), (3, "FILLED_PART"), (4, "FILLED_ALL"),
    (5, "CANCELLED_ALL"), (6, "FAILED"), (7, "CANCELLED_PART"),
])
@pytest.mark.parametrize("encoding", [int, str, lambda n: f" {n} "])
def test_documented_sim_statuses_preserve_raw_value(raw, expected, encoding):
    value = encoding(raw)
    reports, missing = order_reports.match_reports([broker_row(order_status=value)], [AID])
    assert missing == []
    assert reports[AID]["status"] == expected
    assert reports[AID]["raw_status"] == value
    assert type(reports[AID]["raw_status"]) is type(value)


@pytest.mark.parametrize("status", INVALID_STATUSES)
def test_undocumented_missing_and_invalid_statuses_refuse_matched_reports(status):
    with pytest.raises(ValueError, match="broker status"):
        order_reports.normalize_status(status)
    with pytest.raises(ValueError, match="broker status"):
        order_reports.match_reports([broker_row(order_status=status)], [AID])


@pytest.mark.parametrize("key", ["order_status", "order_id", "dealt_qty", "dealt_avg_price"])
def test_missing_required_report_fields_are_not_defaulted(key):
    row = broker_row()
    del row[key]
    with pytest.raises(ValueError, match="missing:"):
        order_reports.match_reports([row], [AID])


@pytest.mark.parametrize("filled", [None, "", "n/a", -1, "-0.1", "1.5", 2.1, "1e-100",
                                    float("nan"), float("inf"), "-Infinity", "NaN", True, {}, []])
def test_invalid_filled_quantity_is_not_zero_or_truncated(filled):
    with pytest.raises(ValueError, match="filled_qty"):
        order_reports.match_reports([broker_row(dealt_qty=filled)], [AID])


@pytest.mark.parametrize("quantity", [None, "", "n/a", -1, "1.5", "NaN", "Infinity", True, 5])
def test_invalid_order_quantity_or_overfill_is_refused(quantity):
    with pytest.raises(ValueError, match="order_qty"):
        order_reports.match_reports([broker_row(order_qty=quantity)], [AID])


@pytest.mark.parametrize("price", [None, 0, -1, "", "n/a", "NaN", "Infinity", float("nan"),
                                   float("inf"), "1e1000", "1e-1000", True, {}, []])
def test_invalid_price_on_a_fill_is_refused(price):
    with pytest.raises(ValueError, match="avg_fill_price"):
        order_reports.match_reports([broker_row(dealt_avg_price=price)], [AID])


@pytest.mark.parametrize("price", [None, 0, "0.0"])
def test_unfilled_order_can_have_no_execution_price(price):
    row = broker_row(order_status="SUBMITTED", dealt_qty=0, dealt_avg_price=price)
    reports, missing = order_reports.match_reports([row], [AID])
    assert missing == []
    assert reports[AID]["filled_qty"] == 0 and reports[AID]["avg_fill_price"] is None
    del row["dealt_avg_price"]
    assert order_reports.match_reports([row], [AID])[0][AID]["avg_fill_price"] is None


@pytest.mark.parametrize("price", ["garbage", "NaN", "Infinity", -1, False])
def test_unfilled_order_does_not_hide_an_invalid_supplied_price(price):
    with pytest.raises(ValueError, match="avg_fill_price"):
        order_reports.match_reports([broker_row(order_status="SUBMITTED", dealt_qty=0,
                                                dealt_avg_price=price)], [AID])


@pytest.mark.parametrize("order_id", [None, "", " ", 0, -1, 7.0, float("nan"), True, {}, []])
def test_invalid_order_id_is_not_coerced(order_id):
    with pytest.raises(ValueError, match="order_id"):
        order_reports.match_reports([broker_row(order_id=order_id)], [AID])


def test_numeric_strings_and_large_identifiers_are_parsed_without_float_rounding():
    row = broker_row(order_id=9007199254740993, dealt_qty="10.000", dealt_avg_price="190.25")
    report = order_reports.match_reports([row], [AID])[0][AID]
    assert report["order_id"] == "9007199254740993" and report["filled_qty"] == 10
    assert report["avg_fill_price"] == 190.25
    row.update(order_qty="9007199254740993", dealt_qty="9007199254740993")
    assert order_reports.match_reports([row], [AID])[0][AID]["filled_qty"] == 9007199254740993


@pytest.mark.parametrize("status,filled", [("SUBMITTED", "0"), ("FILLED_PART", "3"), ("FILLED_ALL", "6")])
def test_sim_cumulative_quantity_is_supported(status, filled):
    row = {"order_id": "synthetic-sim", "status": status, "qty": "6", "cum_qty": filled,
           "avg_fill_price": "337.026" if filled != "0" else "0", "text": "TEST_FIRE " + AID}
    reports, missing = order_reports.match_reports([row], [AID])
    assert missing == []
    assert reports[AID]["filled_qty"] == int(filled)
    assert reports[AID]["avg_fill_price"] == (337.026 if filled != "0" else None)


@pytest.mark.parametrize("filled", [None, "", "-1", "1.5", "NaN", "Infinity", True, "7"])
def test_invalid_sim_cumulative_quantity_stops(filled):
    row = {"order_id": "synthetic-sim", "status": "FILLED_ALL", "qty": "6", "cum_qty": filled,
           "avg_fill_price": "337.026", "text": "TEST_FIRE " + AID}
    with pytest.raises(ValueError, match="filled_qty"):
        order_reports.match_reports([row], [AID])


def test_invalid_primary_fill_cannot_fall_back_to_cum_qty():
    row = broker_row(dealt_qty=None, cum_qty="10")
    with pytest.raises(ValueError, match="filled_qty"):
        order_reports.match_reports([row], [AID])


def test_field_aliases_are_supported():
    row = {"id": "O1", "order_state": "FILLED_PART", "quantity": "10", "filled_quantity": "5",
           "avg_fill_price": "190.25", "note": "TEST_FIRE " + AID}
    reports, missing = order_reports.match_reports([row], [AID])
    assert missing == []
    assert reports[AID] == {"order_id": "O1", "status": "FILLED_PART", "raw_status": "FILLED_PART",
                            "filled_qty": 5, "avg_fill_price": 190.25}


@pytest.mark.parametrize("primary, invalid, alias, valid", [
    ("order_status", 0, "status", "SUBMITTED"),
    ("order_status", None, "status", "FILLED_ALL"),
    ("order_id", "", "id", "7"),
    ("dealt_qty", None, "filled_qty", 10),
    ("dealt_avg_price", "bad", "avg_fill_price", 190.25),
])
def test_invalid_primary_field_cannot_fall_back_to_alias(primary, invalid, alias, valid):
    with pytest.raises(ValueError, match="missing:"):
        order_reports.match_reports([broker_row(**{primary: invalid, alias: valid})], [AID])


def test_unmatched_rows_do_not_supply_reports():
    reports, missing = order_reports.match_reports([broker_row(remark=OTHER, order_status="UNKNOWN")], [AID])
    assert reports == {} and missing == [AID]


def test_duplicate_rows_cannot_hide_an_unknown_status():
    with pytest.raises(ValueError, match="ambiguous"):
        order_reports.match_reports([broker_row(order_status="UNKNOWN"), broker_row()], [AID])


def test_one_row_cannot_match_multiple_approvals():
    with pytest.raises(ValueError, match="ambiguous"):
        order_reports.match_reports([broker_row(remark=AID + " " + OTHER)], [AID, OTHER])


@pytest.fixture
def report_files(tmp_path, monkeypatch, config):
    monkeypatch.setattr(order_reports, "STATE_DIR", tmp_path)
    monkeypatch.setattr(order_reports, "load_config", lambda: config)
    orders = tmp_path / "raw_orders.json"
    approved = tmp_path / "approved_orders.json"
    output = tmp_path / "order_reports.json"
    orders.write_text(json.dumps({"orders": [broker_row()]}), encoding="utf-8")
    approved.write_text(json.dumps({"tickets": [{"approval_id": AID}]}), encoding="utf-8")
    output.write_bytes(b'{"reports": {"prior": {"order_id": "old"}}}\r\n')
    return orders, approved, output


def assert_main_refuses_unchanged(orders, output, capsys):
    before = output.read_bytes()
    assert order_reports.main(["--orders", str(orders)]) == 1
    assert output.read_bytes() == before
    message = capsys.readouterr().out
    assert "missing:" in message and "stop before reconciliation" in message
    return message


@pytest.mark.parametrize("status", INVALID_STATUSES)
def test_main_refuses_bad_status_without_overwriting_prior_reports(report_files, capsys, status):
    orders, approved, output = report_files
    approved.write_text(json.dumps({"tickets": [{"approval_id": AID}, {"approval_id": OTHER}]}))
    # A valid first match must not be published when another match is invalid.
    orders.write_text(json.dumps({"orders": [broker_row(), broker_row(remark=OTHER, order_status=status)]}))
    assert_main_refuses_unchanged(orders, output, capsys)


@pytest.mark.parametrize("key, value", [("dealt_qty", None), ("dealt_qty", "1.5"),
                                       ("dealt_qty", "Infinity"), ("order_id", None),
                                       ("dealt_avg_price", "n/a"), ("dealt_avg_price", "1e1000")])
def test_main_refuses_bad_matched_data_without_overwriting(report_files, capsys, key, value):
    orders, _, output = report_files
    orders.write_text(json.dumps({"orders": [broker_row(**{key: value})]}))
    assert_main_refuses_unchanged(orders, output, capsys)


def test_main_missing_status_field_does_not_overwrite(report_files, capsys):
    orders, _, output = report_files
    row = broker_row()
    del row["order_status"]
    orders.write_text(json.dumps({"orders": [row]}))
    assert_main_refuses_unchanged(orders, output, capsys)


def test_main_missing_match_does_not_publish_valid_subset(report_files, capsys):
    orders, approved, output = report_files
    approved.write_text(json.dumps({"tickets": [{"approval_id": AID}, {"approval_id": OTHER}]}))
    assert OTHER in assert_main_refuses_unchanged(orders, output, capsys)


@pytest.mark.parametrize("contents", ["not json", "null", "false", '"orders"',
                                      '{"data": null}', '{"orders": [false]}'])
def test_main_invalid_order_document_preserves_output(report_files, capsys, contents):
    orders, _, output = report_files
    orders.write_text(contents)
    assert_main_refuses_unchanged(orders, output, capsys)


@pytest.mark.parametrize("contents", ["not json", "null", "[]", '{"tickets": null}',
                                      '{"tickets": [null]}', '{"tickets": [{}]}',
                                      '{"tickets": [{"approval_id": 1}]}', '{"tickets": []}'])
def test_main_invalid_approvals_preserve_output(report_files, capsys, contents):
    orders, approved, output = report_files
    approved.write_text(contents)
    assert_main_refuses_unchanged(orders, output, capsys)


@pytest.mark.parametrize("contents", ["not json", "null", "[]", '{"reports": null}', '{"reports": []}'])
def test_main_invalid_existing_reports_are_not_overwritten(report_files, capsys, contents):
    orders, _, output = report_files
    output.write_text(contents)
    assert_main_refuses_unchanged(orders, output, capsys)


@pytest.mark.parametrize("missing_file", ["orders", "approved"])
def test_main_missing_input_preserves_output(report_files, capsys, missing_file):
    orders, approved, output = report_files
    {"orders": orders, "approved": approved}[missing_file].unlink()
    assert_main_refuses_unchanged(orders, output, capsys)


def test_main_refusal_does_not_create_a_report_file(report_files, capsys):
    orders, _, output = report_files
    output.unlink()
    orders.write_text(json.dumps({"orders": [broker_row(order_status="UNKNOWN")]}))
    assert order_reports.main(["--orders", str(orders)]) == 1
    assert not output.exists()
    assert "missing:" in capsys.readouterr().out


def test_main_success_merges_valid_reports_and_preserves_raw_status(report_files, capsys):
    orders, _, output = report_files
    orders.write_text(json.dumps({"data": {"order_list": [broker_row(order_status=" filled_all ")]}}))
    assert order_reports.main(["--orders", str(orders)]) == 0
    reports = json.loads(output.read_text())["reports"]
    assert reports["prior"] == {"order_id": "old"}
    assert reports[AID] == {"order_id": "7", "status": "FILLED_ALL", "raw_status": " filled_all ",
                            "filled_qty": 10, "avg_fill_price": 190.25}
    assert json.loads(capsys.readouterr().out)["missing"] == []


def test_run_line_carries_counts_and_alerts():
    text = order_run.run_line("us_open", {"session_date": "2026-11-18", "status": "done",
                                          "control_state": "RUN",
                                          "counts": {"candidates": 2, "approved": 2, "tickets_ready": 2}},
                              {"cancels": [], "start": {"alerts": ["late start: us_open began 20 min"]}},
                              False)
    assert "us_open 2026-11-18" in text and "tickets ready 2" in text
    assert "WARN late start" in text
