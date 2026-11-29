import hashlib
import json
import urllib.error

import pytest

import sync_memory as sm


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class FakeApi:
    """In-memory Memory Store behind sync_memory._call."""

    def __init__(self):
        self.items = {}
        self.fail_updates = 0
        self.reads = 0

    def __call__(self, method, url, token, body=None):
        self.reads += 1
        if method == "GET" and "/memories/" in url:
            mid = url.rsplit("/", 1)[1]
            path = next(k for k, v in self.items.items() if v["id"] == mid)
            return {"id": mid, "path": path, "content": self.items[path]["content"],
                    "content_sha256": sha(self.items[path]["content"])}
        if method == "GET":
            return {"data": [{"id": v["id"], "path": p, "content_sha256": sha(v["content"])}
                             for p, v in self.items.items()],
                    "has_more": False, "last_id": None}
        if method == "POST" and url.endswith("/memories"):
            self.items[body["path"]] = {"id": f"mem_{len(self.items)}", "content": body["content"]}
            return {"id": self.items[body["path"]]["id"], "path": body["path"]}
        if method == "POST":
            if self.fail_updates:
                self.fail_updates -= 1
                raise urllib.error.HTTPError(url, 429, "slow down", {}, None)
            mid = url.rsplit("/", 1)[1]
            path = next(k for k, v in self.items.items() if v["id"] == mid)
            assert body["content_sha256"] == sha(self.items[path]["content"]) or body["content_sha256"] is None
            self.items[path]["content"] = body["content"]
            return {"id": mid, "path": path}
        raise AssertionError(f"unexpected call {method} {url}")


@pytest.fixture
def root(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "ledger.json").write_text('{"positions": []}\n')
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "equity").mkdir()
    (tmp_path / "logs" / "equity" / "2026-11-18.csv").write_text("a,b\n1,2\n")
    return tmp_path


def test_push_creates_skips_and_updates(tmp_path, root, monkeypatch):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    api = FakeApi()
    monkeypatch.setattr(sm, "_call", api)
    first = sm.push(root, "memstore_test", "tok")
    assert first["ok"] and len(first["pushed"]) == 2 and first["skipped"] == 0
    second = sm.push(root, "memstore_test", "tok")
    assert second["ok"] and second["pushed"] == [] and second["skipped"] == 2
    (root / "state" / "ledger.json").write_bytes(b'{"positions": [1]}\n')
    third = sm.push(root, "memstore_test", "tok")
    assert third["ok"] and third["pushed"] == ["state/ledger.json (updated)"]
    assert api.items["state/ledger.json"]["content"] == '{"positions": [1]}\n'


def test_update_retries_and_succeeds(root, monkeypatch):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    api = FakeApi()
    monkeypatch.setattr(sm, "_call", api)
    sm.push(root, "memstore_test", "tok")
    api.fail_updates = 2
    (root / "state" / "ledger.json").write_text('{"positions": [2]}\n')
    report = sm.push(root, "memstore_test", "tok")
    assert report["ok"] and report["pushed"] == ["state/ledger.json (updated)"]


def test_push_failure_is_reported_and_recorded(root, monkeypatch):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    api = FakeApi()
    monkeypatch.setattr(sm, "_call", api)
    sm.push(root, "memstore_test", "tok")
    api.fail_updates = 99
    (root / "state" / "ledger.json").write_text('{"positions": [3]}\n')
    report = sm.push(root, "memstore_test", "tok")
    assert not report["ok"] and report["failed"][0].startswith("state/ledger.json")
    sm.write_status(root / "state", report)
    assert sm.last_failed(root / "state") is True
    sm.write_status(root / "state", {"ok": True})
    assert sm.last_failed(root / "state") is False
    assert sm.last_failed(root / "state" / "nope") is False


def test_local_files_include_chunks_and_skip_tmp(root):
    part = root / "state" / "journal.jsonl.parts" / "abc"
    part.mkdir(parents=True)
    (part / "000000.txt").write_text("x" * 10)
    (root / "state" / "journal.jsonl").write_text("manifest")
    (root / "state" / "x.tmp").write_text("scratch")
    files = sm.local_files(root)
    assert "state/journal.jsonl.parts/abc/000000.txt" in files
    assert "state/journal.jsonl" in files
    assert "state/x.tmp" not in files


def test_main_without_token_returns_4(monkeypatch, capsys):
    monkeypatch.delenv("FTSD_MEMORY_TOKEN", raising=False)
    monkeypatch.delenv("QODER_PAT", raising=False)
    assert sm.main(["--push"]) == 4
    assert "missing: memory token" in capsys.readouterr().out


def test_check_reports_pending(root, monkeypatch, capsys):
    api = FakeApi()
    monkeypatch.setattr(sm, "_call", api)
    monkeypatch.setenv("FTSD_MEMORY_TOKEN", "tok")
    assert sm.main(["--check", "--root", str(root), "--store", "memstore_test"]) == 0
    pending = json.loads(capsys.readouterr().out)["pending"]
    assert pending == ["logs/equity/2026-11-18.csv", "state/ledger.json"]
