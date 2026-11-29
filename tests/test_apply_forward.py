import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("apply_forward", ROOT / "cloud" / "forward" / "apply_forward.py")
af = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(af)

MANIFEST = json.loads((ROOT / "cloud" / "forward" / "seats.json").read_text(encoding="utf-8"))


def make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buf.getvalue()


def test_plan_is_short_and_names_env_keys_only(monkeypatch):
    monkeypatch.setenv("QODER_PAT", "super-secret")
    lines = af.plan(MANIFEST)
    assert len(lines) == 9
    text = "\n".join(lines)
    assert "desk-head-v2" in text and "trader-v2" in text
    assert "env none" in text and "env QODER_PAT" not in text
    assert "ftsd-scout-v2" in text and "tools WebFetch+WebSearch" in text
    assert "super-secret" not in text


def test_no_template_injects_credentials():
    assert MANIFEST["desk_head"]["environment_variables"] == []
    assert MANIFEST["trader"]["environment_variables"] == []
    head = MANIFEST["desk_head"]
    assert head["model"] == "fast" and head["max_tool_rounds"] == 8
    seats = {s["seat"]: s for s in MANIFEST["seats"]}
    assert seats["quant"]["model"] == "fast"
    assert seats["scout"]["model"] == "fast"
    assert seats["scout"]["tools"] == ["WebFetch", "WebSearch"]
    assert seats["skeptic"]["tools"] == ["WebFetch", "WebSearch"]
    assert all(s["environment_variables"] == [] for s in MANIFEST["seats"])


def test_pinned_bindings_carry_versions():
    bindings = [{"skill_id": "skill_a", "title": "a", "version": "123"},
                {"skill_id": "skill_b", "title": "b", "version": "456"}]
    assert af.pinned(bindings) == [
        {"type": "custom", "skill_id": "skill_a", "version": "123"},
        {"type": "custom", "skill_id": "skill_b", "version": "456"},
    ]


def test_tools_body_keeps_mcp_and_does_not_mutate():
    mcp = [{"type": "mcp_toolset", "mcp_server_name": "moomoo",
            "configs": [{"name": "sim_trade_input_order", "enabled": True,
                         "permission_policy": {"type": "always_deny"}}]}]
    out = af.tools_body(["Bash", "Read"], mcp)
    assert out[0] == {"type": "agent_toolset_20260401", "enabled_tools": ["Bash", "Read"]}
    assert out[1]["configs"][0]["permission_policy"]["type"] == "always_deny"
    out[1]["configs"][0]["name"] = "changed"
    assert mcp[0]["configs"][0]["name"] == "sim_trade_input_order"
    with pytest.raises(SystemExit):
        af.tools_body([], mcp)


def test_env_body_only_injects_named_secrets():
    assert af.env_body(["QODER_PAT"], "tok") == {"QODER_PAT": "tok"}
    assert af.env_body([], "tok") is None
    with pytest.raises(SystemExit, match="unknown environment variables"):
        af.env_body(["HOME"], "tok")


def test_zip_map_does_not_strip_root_level_skills():
    root = af.zip_map(make_zip({"SKILL.md": b"s", "payload/VERSION": b"v"}))
    assert set(root) == {"SKILL.md", "payload/VERSION"}
    nested = af.zip_map(make_zip({"ftsd-runtime/SKILL.md": b"s", "ftsd-runtime/payload/VERSION": b"v"}))
    assert set(nested) == {"SKILL.md", "payload/VERSION"}


def test_compare_skill_matches_bytes_and_reports_problems(tmp_path):
    probes = {name: f"# {name}\n".encode() for name in af.VERIFY["ftsd-runtime"]}
    local_entries = {"ftsd-runtime/SKILL.md": b"skill\n"} | {
        f"ftsd-runtime/{name}": data for name, data in probes.items()}
    local = tmp_path / "ftsd-runtime.zip"
    local.write_bytes(make_zip(local_entries))
    good = {"SKILL.md": b"skill\n"} | probes
    assert af.compare_skill("ftsd-runtime", good, local) == []
    tampered = dict(good) | {"payload/scripts/sync_memory.py": b"print(2)\n"}
    assert "payload/scripts/sync_memory.py: differs" in af.compare_skill("ftsd-runtime", tampered, local)
    missing = af.compare_skill("ftsd-runtime", {"SKILL.md": b"skill\n"}, local)
    assert "payload/scripts/sync_memory.py: missing" in missing
    assert "payload/scripts/ledger_rebuild.py: missing" in missing
    assert "payload/scripts/fetch_klines.py: missing" in missing


def test_ensure_target_refuses_in_place_update_and_reuses_recorded_id(tmp_path):
    manifest = {"x": 1}
    path = tmp_path / "seats.json"
    with pytest.raises(SystemExit, match="already exists"):
        af.ensure_target({"template_name": "desk-head-v2", "template_id": None}, "tmpl_old",
                         {"desk-head-v2": "tmpl_existing"}, "tok", manifest, path, "d")
    assert af.ensure_target({"template_name": "desk-head-v2", "template_id": "tmpl_v2"}, "tmpl_old",
                            {"desk-head-v2": "tmpl_other"}, "tok", manifest, path, "d") == "tmpl_v2"
