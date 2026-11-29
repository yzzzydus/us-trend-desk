import copy
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import automation_run
import broker_snapshot
from desk_common import MissingData


# Synthetic values in the actual connector reply shapes; never contact a broker.
ACCOUNT_TITLE = "Moomoo x Qoder AI Paper Trading Agent Challenge"
ABSENT = object()
SNAPSHOT_FILES = ("broker_cash.json", "broker_positions.json", "broker_refresh.json")


@pytest.fixture
def snapshot(tmp_path, monkeypatch, config):
    config = copy.deepcopy(config)
    monkeypatch.delenv("FTSD_SESSION_DATE", raising=False)
    monkeypatch.setattr(broker_snapshot, "STATE_DIR", tmp_path)
    monkeypatch.setattr(broker_snapshot, "load_config", lambda: config)
    now = datetime.fromisoformat("2026-11-18T21:30:00+08:00")
    observed = now - timedelta(seconds=1)
    equity = config.strategy["accounts"]["starting_equity_usd"]
    ticker, zero_ticker = config.strategy["universe"][:2]
    key = "2026-11-18:pre_market"
    capture = {
        "run_key": key,
        "fetched_at": observed.isoformat(),
        "account": {"account_id": config.account_id, "account_title": ACCOUNT_TITLE,
                    "account_type": 2, "market_id": 100},
        "cash_query": {"acc_id": config.account_id},
        "positions_query": {"acc_id": config.account_id, "market": 100},
        "cash": {"ret_code": 0, "data": {"balance": str(equity), "total_asset": str(equity)}},
        "positions": {"ret_code": 0, "data": {"positions": [
            {"symbol": ticker, "qty": "12", "market": 100},
            {"symbol": zero_ticker, "qty": "0", "market": 100}]}},
    }
    common = {"acc_id": config.account_id, "run_key": key,
              "fetched_at": observed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
    pair = ({**common, "total_asset": float(equity), "cash": float(equity)},
            {**common, "positions": {ticker: 12}})
    return SimpleNamespace(state=tmp_path, config=config, now=now, observed=observed,
                           capture=capture, pair=pair, ticker=ticker, equity=equity)


def dump(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def save_snapshot(snapshot):
    for name, doc in zip(SNAPSHOT_FILES, (*snapshot.pair, snapshot.capture)):
        dump(snapshot.state / name, doc)


def contents(state):
    return {str(path.relative_to(state)): path.read_bytes()
            for path in state.rglob("*") if path.is_file()}


def change(doc, path, value):
    for key in path[:-1]:
        doc = doc[key]
    if value is ABSENT:
        doc.pop(path[-1], None)
    else:
        doc[path[-1]] = copy.deepcopy(value)


BAD_CAPTURES = [
    pytest.param(("run_key",), ABSENT, "missing capture", id="missing-run-key"),
    pytest.param(("run_key",), "2026-11-18:us_open", "missing capture", id="wrong-run"),
    pytest.param(("run_key",), "2026-11-17:pre_market", "missing capture", id="wrong-session"),
    pytest.param(("account",), ABSENT, "account id missing", id="missing-account-record"),
    pytest.param(("account", "account_id"), ABSENT, "account id missing", id="missing-account-id"),
    pytest.param(("account", "account_id"), "wrong-account", "not the competition account", id="wrong-account"),
    pytest.param(("account", "account_title"), ABSENT, "identity is not confirmed", id="missing-title"),
    pytest.param(("account", "account_title"), "Other Paper Account", "identity is not confirmed", id="wrong-title"),
    pytest.param(("account", "account_type"), ABSENT, "identity is not confirmed", id="missing-type"),
    pytest.param(("account", "account_type"), 1, "identity is not confirmed", id="real-account-type"),
    pytest.param(("account", "account_type"), "2", "identity is not confirmed", id="string-type"),
    pytest.param(("account", "market_id"), ABSENT, "identity is not confirmed", id="missing-market"),
    pytest.param(("account", "market_id"), 1, "identity is not confirmed", id="wrong-market"),
    pytest.param(("cash_query",), ABSENT, "query arguments", id="missing-cash-query"),
    pytest.param(("cash_query", "acc_id"), "wrong-account", "query arguments", id="wrong-cash-query"),
    pytest.param(("cash_query", "market"), 100, "query arguments", id="extra-cash-query-argument"),
    pytest.param(("positions_query",), ABSENT, "query arguments", id="missing-positions-query"),
    pytest.param(("positions_query", "acc_id"), "wrong-account", "query arguments", id="wrong-positions-query"),
    pytest.param(("positions_query", "market"), ABSENT, "query arguments", id="missing-query-market"),
    pytest.param(("positions_query", "market"), "100", "query arguments", id="string-query-market"),
    pytest.param(("positions_query", "extra"), True, "query arguments", id="extra-positions-query-argument"),
    pytest.param(("cash",), ABSENT, "query failed", id="missing-cash-reply"),
    pytest.param(("positions",), ABSENT, "query failed", id="missing-positions-reply"),
    pytest.param(("cash", "ret_code"), ABSENT, "query failed", id="missing-cash-success"),
    pytest.param(("positions", "ret_code"), ABSENT, "query failed", id="missing-positions-success"),
    pytest.param(("cash", "ret_code"), -1, "query failed", id="failed-cash"),
    pytest.param(("positions", "ret_code"), -1, "query failed", id="failed-positions"),
    pytest.param(("cash", "ret_code"), False, "query failed", id="boolean-success"),
    pytest.param(("positions", "ret_code"), "0", "query failed", id="string-success"),
    pytest.param(("cash", "error"), "unavailable", "query failed", id="cash-error-with-success-code"),
    pytest.param(("positions", "error"), "unavailable", "query failed", id="positions-error-with-success-code"),
    pytest.param(("cash", "data"), {}, "cash snapshot", id="missing-cash-amounts"),
    pytest.param(("positions", "data"), {}, "explicit position list", id="false-empty-positions"),
    pytest.param(("cash", "acc_id"), "wrong-account", "not the competition account", id="wrong-cash-reply-account"),
    pytest.param(("positions", "data", "acc_id"), "wrong-account", "not the competition account", id="wrong-positions-reply-account"),
]


def test_cash_actual_string_balance_and_total_asset(snapshot):
    assert broker_snapshot.normalize_cash(snapshot.capture["cash"]) == {
        "total_asset": float(snapshot.equity), "cash": float(snapshot.equity)}


def test_cash_uses_unique_usd_row(snapshot):
    row = snapshot.capture["cash"]["data"]
    doc = {"data": {"cash_info_list": [
        {"currency": "HKD", "total_asset": "not a USD amount", "cash": "ignored"},
        {"currency": "usd", "total_asset": row["total_asset"], "cash": row["balance"]}]}}
    assert broker_snapshot.normalize_cash(doc) == {
        "total_asset": float(snapshot.equity), "cash": float(snapshot.equity)}
    doc["data"]["cash_info_list"].append(copy.deepcopy(doc["data"]["cash_info_list"][-1]))
    with pytest.raises(MissingData, match="unique USD"):
        broker_snapshot.normalize_cash(doc)


@pytest.mark.parametrize("field", ["balance", "total_asset"])
@pytest.mark.parametrize("value", [ABSENT, None, "", "unavailable", True, "NaN", "Infinity", "-Infinity"])
def test_cash_rejects_missing_or_nonfinite_amounts(snapshot, field, value):
    change(snapshot.capture["cash"], ("data", field), value)
    with pytest.raises(MissingData, match="cash snapshot|numeric amount"):
        broker_snapshot.normalize_cash(snapshot.capture["cash"])


def test_positions_actual_reply_strips_prefix_and_drops_zero(snapshot):
    snapshot.capture["positions"]["data"]["positions"][0]["symbol"] = f"US.{snapshot.ticker}"
    assert broker_snapshot.normalize_positions(snapshot.capture["positions"]) == {snapshot.ticker: 12}


@pytest.mark.parametrize("shape", ["positions", "position_list", "stock_list", "data-list"])
def test_positions_accept_explicit_empty_lists(shape):
    doc = {"data": [] if shape == "data-list" else {shape: []}}
    assert broker_snapshot.normalize_positions(doc) == {}


def test_positions_accept_zero_row_and_plain_map(snapshot):
    assert broker_snapshot.normalize_positions({"data": {"positions": [
        {"symbol": snapshot.ticker, "qty": "0", "market": 100}]}}) == {}
    assert broker_snapshot.normalize_positions({"data": {"positions": {snapshot.ticker: 3}}}) == {
        snapshot.ticker: 3}


@pytest.mark.parametrize("data", [{}, None, "", {"orders": []}, {"positions": None}, {"positions": "[]"}])
def test_positions_missing_list_is_not_flat(data):
    with pytest.raises(MissingData, match="missing explicit position list"):
        broker_snapshot.normalize_positions({"ret_code": 0, "data": data})


@pytest.mark.parametrize("quantity", [ABSENT, None, "", "bad", True, -1, "-1", "0.5", "NaN", "Infinity", "-Infinity"])
def test_positions_reject_invalid_quantities(snapshot, quantity):
    change(snapshot.capture["positions"], ("data", "positions", 0, "qty"), quantity)
    with pytest.raises(MissingData, match="quantity|numeric amount"):
        broker_snapshot.normalize_positions(snapshot.capture["positions"])


@pytest.mark.parametrize("row", [None, [], "bad", {}, {"qty": 0}, {"symbol": " ", "qty": 0},
                                     {"symbol": 123, "qty": 1}, {"symbol": "US.", "qty": 1},
                                     {"symbol": "HK.TEST", "qty": 1},
                                     {"symbol": "SG.TEST", "qty": 1},
                                     {"symbol": "TEST", "qty": 1, "market": 1}])
def test_positions_reject_malformed_rows_even_beside_valid_ones(snapshot, row):
    snapshot.capture["positions"]["data"]["positions"].append(row)
    with pytest.raises(MissingData, match="position|symbol"):
        broker_snapshot.normalize_positions(snapshot.capture["positions"])


def test_positions_reject_duplicate_normalized_symbols_including_zero(snapshot):
    snapshot.capture["positions"]["data"]["positions"].append(
        {"symbol": f"US.{snapshot.ticker}", "qty": 0})
    with pytest.raises(MissingData, match="duplicate symbol"):
        broker_snapshot.normalize_positions(snapshot.capture["positions"])


@pytest.mark.parametrize("bad", [None, "", "9900002", "9900003", "9900004", "wrong-account"])
def test_account_guard_rejects_missing_and_other_accounts(snapshot, bad):
    with pytest.raises(MissingData, match="account"):
        broker_snapshot.check_account(bad, snapshot.config)


def test_account_guard_accepts_only_confirmed_configured_account(snapshot):
    assert broker_snapshot.check_account(snapshot.config.account_id, snapshot.config) == snapshot.config.account_id
    config = replace(snapshot.config, account_id="unconfirmed")
    with pytest.raises(MissingData, match="unconfirmed"):
        broker_snapshot.check_account(snapshot.config.account_id, config)


def test_build_checks_pair_and_preserves_observation_time(snapshot):
    cash, positions = copy.deepcopy((snapshot.capture["cash"], snapshot.capture["positions"]))
    for doc in (cash, positions):
        doc["data"]["acc_id"] = snapshot.config.account_id
    assert broker_snapshot.build(cash, positions, "pre_market", snapshot.observed, snapshot.config) == snapshot.pair


@pytest.mark.parametrize("reply", ["cash", "positions"])
@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "data-object"])
@pytest.mark.parametrize("account_key", broker_snapshot.ACC_KEYS)
def test_build_rejects_conflicting_account_in_either_reply(snapshot, reply, nested, account_key):
    cash, positions = snapshot.capture["cash"], snapshot.capture["positions"]
    cash["acc_id"] = positions["acc_id"] = snapshot.config.account_id
    target = snapshot.capture[reply]
    (target["data"] if nested else target)[account_key] = "wrong-account"
    with pytest.raises(MissingData, match="not the competition account"):
        broker_snapshot.build(cash, positions, "pre_market", snapshot.now, snapshot.config)


@pytest.mark.parametrize("reply", ["cash", "positions"])
@pytest.mark.parametrize("entrypoint", ["build", "build_capture"])
def test_account_checks_include_supported_data_list_rows(snapshot, reply, entrypoint):
    cash, positions = snapshot.capture["cash"], snapshot.capture["positions"]
    cash["acc_id"] = positions["acc_id"] = snapshot.config.account_id
    if reply == "cash":
        cash["data"] = [{**cash["data"], "acc_id": "wrong-account"}]
    else:
        positions["data"] = [{**positions["data"]["positions"][0], "acc_id": "wrong-account"}]
    with pytest.raises(MissingData, match="not the competition account"):
        if entrypoint == "build":
            broker_snapshot.build(cash, positions, "pre_market", snapshot.now, snapshot.config)
        else:
            broker_snapshot.build_capture(snapshot.capture, "pre_market", snapshot.now, snapshot.config)


def test_build_rejects_pair_without_account_id(snapshot):
    with pytest.raises(MissingData, match="account id missing"):
        broker_snapshot.build(snapshot.capture["cash"], snapshot.capture["positions"],
                              "pre_market", snapshot.now, snapshot.config)


def test_build_capture_golden_actual_replies(snapshot):
    before = copy.deepcopy(snapshot.capture)
    assert broker_snapshot.build_capture(snapshot.capture, "pre_market", snapshot.now, snapshot.config) == snapshot.pair
    assert snapshot.capture == before


@pytest.mark.parametrize("path,value,error", BAD_CAPTURES)
def test_build_capture_rejects_invalid_evidence(snapshot, path, value, error):
    change(snapshot.capture, path, value)
    with pytest.raises(MissingData, match=error):
        broker_snapshot.build_capture(snapshot.capture, "pre_market", snapshot.now, snapshot.config)


@pytest.mark.parametrize("capture", [None, [], "not a capture"])
def test_build_capture_rejects_nonobject(capture, snapshot):
    with pytest.raises(MissingData, match="missing capture"):
        broker_snapshot.build_capture(capture, "pre_market", snapshot.now, snapshot.config)


@pytest.mark.parametrize("case,error", [
    ("missing", "missing observation time"), ("invalid", "missing observation time"),
    ("naive", "needs a timezone"), ("future", "stale or future"), ("stale", "stale or future"),
])
def test_build_capture_rejects_bad_observation_time(snapshot, case, error):
    value = {"missing": None, "invalid": "not a timestamp", "naive": snapshot.now.replace(tzinfo=None).isoformat(),
             "future": (snapshot.now + timedelta(seconds=1)).isoformat(),
             "stale": (snapshot.now - timedelta(minutes=snapshot.config.strategy["data"]["max_quote_age_min"],
                                                 seconds=1)).isoformat()}[case]
    snapshot.capture["fetched_at"] = value
    with pytest.raises(MissingData, match=error):
        broker_snapshot.build_capture(snapshot.capture, "pre_market", snapshot.now, snapshot.config)


@pytest.mark.parametrize("at_limit", [False, True], ids=["now", "configured-age-boundary"])
def test_build_capture_accepts_freshness_boundaries_without_restamping(snapshot, at_limit):
    age = timedelta(minutes=snapshot.config.strategy["data"]["max_quote_age_min"]) if at_limit else timedelta()
    stamp = snapshot.now - age
    snapshot.capture["fetched_at"] = stamp.isoformat()
    pair = broker_snapshot.build_capture(snapshot.capture, "pre_market", snapshot.now, snapshot.config)
    expected = stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    assert all(doc["fetched_at"] == expected for doc in pair)


@pytest.mark.parametrize("mode", ["dry", "live"])
def test_require_fresh_accepts_matching_pair_without_writes(snapshot, mode):
    save_snapshot(snapshot)
    before = contents(snapshot.state)
    assert broker_snapshot.require_fresh(snapshot.state, "pre_market", snapshot.now, snapshot.config, mode) is None
    assert contents(snapshot.state) == before


@pytest.mark.parametrize("name", SNAPSHOT_FILES)
@pytest.mark.parametrize("fault", ["missing", "invalid-json", "nonobject"])
def test_require_fresh_rejects_missing_or_malformed_files(snapshot, name, fault):
    save_snapshot(snapshot)
    path = snapshot.state / name
    if fault == "missing":
        path.unlink()
    else:
        path.write_text("{" if fault == "invalid-json" else "null", encoding="utf-8")
    before = contents(snapshot.state)
    with pytest.raises(MissingData, match="broker refresh"):
        broker_snapshot.require_fresh(snapshot.state, "pre_market", snapshot.now, snapshot.config, "dry")
    assert contents(snapshot.state) == before


@pytest.mark.parametrize("index", [0, 1], ids=["cash", "positions"])
@pytest.mark.parametrize("field", ["acc_id", "run_key", "fetched_at", "payload"])
def test_require_fresh_rejects_tampered_or_stale_pair_member(snapshot, index, field):
    doc = snapshot.pair[index]
    if field == "payload":
        doc["cash" if index == 0 else "positions"] = 0 if index == 0 else {}
    else:
        doc[field] = "old-or-wrong"
    save_snapshot(snapshot)
    with pytest.raises(MissingData, match=f"{SNAPSHOT_FILES[index]} does not match current capture"):
        broker_snapshot.require_fresh(snapshot.state, "pre_market", snapshot.now, snapshot.config, "dry")


def test_require_fresh_rejects_stale_capture_even_when_pair_matches(snapshot):
    save_snapshot(snapshot)
    now = snapshot.now + timedelta(minutes=snapshot.config.strategy["data"]["max_quote_age_min"])
    with pytest.raises(MissingData, match="stale or future.*no old snapshot fallback"):
        broker_snapshot.require_fresh(snapshot.state, "pre_market", now, snapshot.config, "live")


@pytest.mark.parametrize("mode", ["dry", "live"])
@pytest.mark.parametrize("relation", ["before", "equal", "after", "naive", "missing", "invalid"])
def test_require_fresh_honors_lifecycle_admission(snapshot, mode, relation):
    save_snapshot(snapshot)
    started = {"before": snapshot.observed + timedelta(seconds=1),
               "equal": snapshot.observed, "after": snapshot.observed - timedelta(seconds=1),
               "naive": snapshot.observed.replace(tzinfo=None)}
    record = {"run": "pre_market", "session_date": "2026-11-18", "mode": mode,
              "status": "started", "retry": False}
    if relation in started:
        record["started_at"] = started[relation].isoformat()
    elif relation == "invalid":
        record["started_at"] = "bad"
    dump(snapshot.state / "run_records" / "2026-11-18" / "pre_market" / mode / "started.json", record)
    if relation in ("equal", "after"):
        broker_snapshot.require_fresh(snapshot.state, "pre_market", snapshot.now, snapshot.config, mode)
    else:
        with pytest.raises(MissingData, match="predates this run's admission|broker refresh required"):
            broker_snapshot.require_fresh(snapshot.state, "pre_market", snapshot.now, snapshot.config, mode)


def test_query_retry_uses_existing_config_and_reports_exhaustion(snapshot):
    policy = snapshot.config.strategy["data"]["retry"]
    before = copy.deepcopy(policy)
    for attempt in range(1, policy["max_attempts"] + 1):
        result = broker_snapshot.query_retry(snapshot.config, attempt)
        retry = attempt < policy["max_attempts"]
        assert result == {
            "attempt": attempt, "max_attempts": policy["max_attempts"], "retry": retry,
            "delay_seconds": policy["backoff_seconds"][attempt - 1] if retry else None,
            "error": None if retry else "missing: broker refresh exhausted; no old snapshot fallback"}
    assert snapshot.config.strategy["data"]["retry"] == before


@pytest.mark.parametrize("attempt", [0, -1, True, 1.5, "1", None, "past-max"])
def test_query_retry_rejects_invalid_attempt(snapshot, attempt):
    if attempt == "past-max":
        attempt = snapshot.config.strategy["data"]["retry"]["max_attempts"] + 1
    with pytest.raises(MissingData, match="invalid query attempt"):
        broker_snapshot.query_retry(snapshot.config, attempt)


@pytest.mark.parametrize("exhausted", [False, True])
def test_cli_retry_exit_code_and_no_snapshot_fallback(snapshot, capsys, exhausted):
    save_snapshot(snapshot)
    before = contents(snapshot.state)
    maximum = snapshot.config.strategy["data"]["retry"]["max_attempts"]
    attempt = maximum if exhausted else 1
    result = broker_snapshot.query_retry(snapshot.config, attempt)
    assert broker_snapshot.main(["--run", "pre_market", "--now", snapshot.now.isoformat(),
                                 "--retry-attempt", str(attempt)]) == (0 if result["retry"] else 1)
    assert json.loads(capsys.readouterr().out) == result
    assert contents(snapshot.state) == before


@pytest.mark.parametrize("path,value,error", BAD_CAPTURES)
def test_cli_bad_capture_never_writes_or_replaces_existing_snapshots(snapshot, monkeypatch, capsys, path, value, error):
    save_snapshot(snapshot)
    change(snapshot.capture, path, value)
    source = snapshot.state / "incoming.json"
    dump(source, snapshot.capture)
    before = contents(snapshot.state)
    writer = Mock(side_effect=AssertionError("invalid capture must not begin writing"))
    monkeypatch.setattr(automation_run, "atomic_json", writer)
    assert broker_snapshot.main(["--run", "pre_market", "--now", snapshot.now.isoformat(),
                                 "--capture", str(source)]) == 1
    output = capsys.readouterr().out
    assert output.startswith("missing:") and error in output
    writer.assert_not_called()
    assert contents(snapshot.state) == before


@pytest.mark.parametrize("fault", ["missing-file", "malformed-json", "stale", "malformed-account"])
def test_cli_invalid_capture_leaves_empty_state_untouched(snapshot, monkeypatch, capsys, fault):
    source = snapshot.state / "incoming.json"
    if fault == "malformed-json":
        source.write_text("{", encoding="utf-8")
    elif fault != "missing-file":
        if fault == "stale":
            snapshot.capture["fetched_at"] = (snapshot.now - timedelta(
                minutes=snapshot.config.strategy["data"]["max_quote_age_min"], seconds=1)).isoformat()
        else:
            snapshot.capture["account"] = [snapshot.capture["account"]]
        dump(source, snapshot.capture)
    before = contents(snapshot.state)
    writer = Mock(side_effect=AssertionError("invalid capture must not begin writing"))
    monkeypatch.setattr(automation_run, "atomic_json", writer)
    assert broker_snapshot.main(["--run", "pre_market", "--now", snapshot.now.isoformat(),
                                 "--capture", str(source)]) == 1
    assert capsys.readouterr().out.startswith("missing:")
    writer.assert_not_called()
    assert contents(snapshot.state) == before


def test_cli_premarket_requires_capture_even_with_legacy_inputs(snapshot, capsys):
    save_snapshot(snapshot)
    cash = snapshot.state / "raw_cash.json"
    positions = snapshot.state / "raw_positions.json"
    dump(cash, snapshot.capture["cash"])
    dump(positions, snapshot.capture["positions"])
    before = contents(snapshot.state)
    assert broker_snapshot.main(["--run", "pre_market", "--now", snapshot.now.isoformat(),
                                 "--cash", str(cash), "--positions", str(positions)]) == 1
    assert "pre_market requires --capture" in capsys.readouterr().out
    assert contents(snapshot.state) == before


def test_cli_valid_capture_writes_golden_pair_and_does_not_restamp_on_replay(snapshot, capsys):
    source = snapshot.state / "incoming.json"
    dump(source, snapshot.capture)
    source_bytes = source.read_bytes()
    for now in (snapshot.now, snapshot.now + timedelta(seconds=1)):
        assert broker_snapshot.main(["--run", "pre_market", "--now", now.isoformat(),
                                     "--capture", str(source)]) == 0
        output = json.loads(capsys.readouterr().out)
        assert output == {"acc_id": snapshot.config.account_id, "run_key": snapshot.capture["run_key"],
                          "total_asset": float(snapshot.equity), "cash": float(snapshot.equity),
                          "positions": len(snapshot.pair[1]["positions"])}
        for name, expected in zip(SNAPSHOT_FILES, (*snapshot.pair, snapshot.capture)):
            assert json.loads((snapshot.state / name).read_text(encoding="utf-8")) == expected
        broker_snapshot.require_fresh(snapshot.state, "pre_market", now, snapshot.config, "dry")
    assert source.read_bytes() == source_bytes
