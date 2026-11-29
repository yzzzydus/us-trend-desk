import json
import subprocess
import zipfile
from datetime import date

import pytest

import package_skills as ps


def _freeze_tag_present() -> bool:
    try:
        ps.git("rev-parse", "--verify", "--quiet", f"{ps.FREEZE_TAG}^{{commit}}")
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    return True


def _zip(path, files):
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return path


GOOD = "---\nname: demo-skill\ndescription: Use for tests.\n---\n# demo\n"


def test_valid_zip_passes(tmp_path):
    info = ps.validate(_zip(tmp_path / "demo-skill.zip", {"demo-skill/SKILL.md": GOOD}))
    assert info["name"] == "demo-skill" and info["files"] == 1


@pytest.mark.parametrize("files, problem", [
    ({"a/SKILL.md": GOOD, "b/x.txt": "x"}, "one top-level"),
    ({"demo-skill/README.md": "x"}, "SKILL.md missing"),
    ({"other/SKILL.md": GOOD}, "!= directory"),
    ({"demo-skill/SKILL.md": GOOD.replace("Use for tests.", "x" * 5121)}, "description"),
    ({"demo-skill/SKILL.md": GOOD, "demo-skill/.env": "A=1"}, "banned file"),
    ({"demo-skill/SKILL.md": GOOD, "demo-skill/run.py": "api_key = 'abcdefghijklmnopqrstuvwxyz123'"},
     "possible secret"),
    ({"demo-skill/SKILL.md": GOOD, "demo-skill/payload/seed/state/big.json": "x" * (100 * 1024 + 1)},
     "exceeds 100 KiB"),
])
def test_invalid_zips_are_refused(tmp_path, files, problem):
    with pytest.raises(ValueError, match=problem):
        ps.validate(_zip(tmp_path / "demo-skill.zip", files))


def test_frozen_value_drift_flags_changed_and_removed_keys_only():
    tag = {"limits": {"max_position_pct": 10, "min_cash_pct": 20}, "universe": ["SPY"]}
    assert ps.frozen_value_drift(tag, {**tag, "new_key": 1}) == []
    changed = {"limits": {"max_position_pct": 12, "min_cash_pct": 20}, "universe": ["SPY"]}
    assert ps.frozen_value_drift(tag, changed) == ["limits.max_position_pct"]
    assert ps.frozen_value_drift(tag, {"universe": ["SPY"]}) == ["limits"]


def test_working_config_has_only_approved_probation_date_drift(config):
    assert config.strategy["calendar"]["probation"]["date"] == date(2026, 11, 19)
    if not _freeze_tag_present():
        pytest.skip(f"git tag {ps.FREEZE_TAG} is not in this copy; "
                    "config drift needs the working repository's history")
    assert ps.config_drift() == ["strategy.yaml:calendar.probation.date"]


def test_runtime_payload_manifest_matches_its_own_scripts(tmp_path):
    missing = [rel for rel in ps.SEED if not (ps.ROOT / rel).is_file()]
    if missing:
        pytest.skip("live seed not shipped: " + ", ".join(missing))
    dst = tmp_path / "ftsd-runtime"
    ps.stage_runtime(dst, "test")
    manifest = json.loads((dst / "manifest.json").read_text(encoding="utf-8"))
    assert ps.integrity_check.compare(manifest, dst / "payload") == {"changed": [], "missing": [], "extra": []}
    assert (dst / "payload" / "seed" / "state" / "CONTROL.md").exists()
    assert (dst / "payload" / "evals" / "cases" / "cap_breach" / "expected.json").exists()
    out = tmp_path / "ftsd-runtime.zip"
    ps.write_zip(dst, "ftsd-runtime", out)
    assert ps.validate(out)["name"] == "ftsd-runtime"


def test_shell_scripts_are_zipped_with_lf_and_exec_bit(tmp_path):
    src = tmp_path / "demo-skill"
    src.mkdir()
    (src / "SKILL.md").write_text(GOOD)
    (src / "run.sh").write_bytes(b"#!/bin/sh\r\necho hi\r\n")
    out = tmp_path / "demo-skill.zip"
    ps.write_zip(src, "demo-skill", out)
    with zipfile.ZipFile(out) as z:
        assert z.read("demo-skill/run.sh") == b"#!/bin/sh\necho hi\n"
        assert (z.getinfo("demo-skill/run.sh").external_attr >> 16) & 0o111
