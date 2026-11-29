import json
import shutil
from pathlib import Path

import integrity_check as ic

ROOT = Path(__file__).resolve().parents[1]


def copy_tree(dst: Path) -> Path:
    for d in ("scripts", "config"):
        shutil.copytree(ROOT / d, dst / d, ignore=shutil.ignore_patterns("__pycache__"))
    return dst


def manifest_for(tmp_path: Path, root: Path) -> Path:
    m = tmp_path / "manifest.json"
    m.write_text(json.dumps(ic.build(root, "test")))
    return m


def test_clean_copy_passes_and_leaves_control_alone(tmp_path):
    root = copy_tree(tmp_path / "desk")
    state = tmp_path / "state"
    state.mkdir()
    (state / "CONTROL.md").write_text("RUN\n")
    assert ic.verify(manifest_for(tmp_path, root), root, state, log=lambda _: None) == 0
    assert (state / "CONTROL.md").read_text() == "RUN\n"
    assert not (state / "integrity.json").exists()


def test_covers_scripts_and_config_only():
    files = ic.file_hashes(ROOT)
    assert "config/risk.yaml" in files and "config/strategy.yaml" in files
    assert "scripts/run_cycle.py" in files
    assert all(k.startswith(("scripts/", "config/")) for k in files)


def test_changed_config_freezes(tmp_path):
    root = copy_tree(tmp_path / "desk")
    m = manifest_for(tmp_path, root)
    with (root / "config" / "risk.yaml").open("a") as f:
        f.write("\n# edited\n")
    state = tmp_path / "state"
    lines = []
    assert ic.verify(m, root, state, log=lines.append) == 3
    assert (state / "CONTROL.md").read_text().strip() == "FROZEN"
    report = json.loads((state / "integrity.json").read_text())
    assert report["changed"] == ["config/risk.yaml"] and report["ok"] is False
    assert lines[0].startswith("FROZEN integrity.hash_mismatch")


def test_missing_and_extra_scripts_freeze(tmp_path):
    root = copy_tree(tmp_path / "desk")
    m = manifest_for(tmp_path, root)
    (root / "scripts" / "exits.py").unlink()
    (root / "scripts" / "bypass.py").write_text("pass\n")
    state = tmp_path / "state"
    assert ic.verify(m, root, state, log=lambda _: None) == 3
    report = json.loads((state / "integrity.json").read_text())
    assert report["missing"] == ["scripts/exits.py"] and report["extra"] == ["scripts/bypass.py"]


def test_unreadable_manifest_freezes(tmp_path):
    root = copy_tree(tmp_path / "desk")
    bad = tmp_path / "manifest.json"
    bad.write_text("{not json")
    state = tmp_path / "state"
    assert ic.verify(bad, root, state, log=lambda _: None) == 3
    assert (state / "CONTROL.md").read_text().strip() == "FROZEN"
