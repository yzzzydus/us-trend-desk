"""Apply cloud/forward/seats.json to the Forward templates.

  $env:QODER_PAT = ...   # never printed, logged or written
  python cloud/forward/apply_forward.py            # dry run: show the plan
  python cloud/forward/apply_forward.py --apply    # clone -v2 templates and update them

Published templates are frozen. Every target is a fresh -v2 clone of its frozen source; an
existing target name aborts instead of updating in place. Skill bindings are pinned to exact
numeric versions, and the rebuilt runtime/market-data archives are compared file-by-file with
the stored skill version before anything is written.

No template receives environment variables: Forward rejects any session whose resolved config
contains a credential, so secrets stay in the console vault and the platform supplies the
runtime token. scout and skeptic are limited to WebFetch/WebSearch, so they cannot read the
sandbox env or /proc.
Created template ids and pinned versions are written back into seats.json. The token is read
from the environment only and is never echoed.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "cloud" / "forward" / "seats.json"
DIST = ROOT / "dist" / "skills"
API = "https://api.qoder.com/api/v1/forward/templates"
SKILLS_API = "https://api.qoder.com/api/v1/cloud/skills"
MOUNTS_API = "https://api.qoder.com/api/v1/forward/identities"
AGENT_TOOLSET = "agent_toolset_20260401"
ALLOWED_ENV = {"QODER_PAT"}
VERIFY = {
    "ftsd-runtime": ("payload/scripts/sync_memory.py", "payload/scripts/ledger_rebuild.py",
                     "payload/scripts/fetch_klines.py"),
    "market-data": (),
}


def token() -> str:
    value = os.environ.get("QODER_PAT")
    if not value:
        sys.exit("missing: QODER_PAT in the environment (never pass it as an argument)")
    return value


def call(method: str, url: str, bearer: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {bearer}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail}") from None


def list_templates(bearer: str) -> dict[str, str]:
    found, after = {}, None
    while True:
        url = API + "?status=active&limit=100" + (f"&after_id={after}" if after else "")
        page = call("GET", url, bearer)
        for item in page.get("data") or []:
            found[item["name"]] = item["id"]
        if not page.get("has_more"):
            return found
        after = page.get("last_id")


def skill_catalog(bearer: str) -> dict[str, dict]:
    found, after = {}, None
    while True:
        url = SKILLS_API + "?limit=100" + (f"&after_id={after}" if after else "")
        page = call("GET", url, bearer)
        for item in page.get("data") or []:
            found[item["id"]] = item
        if not page.get("has_more"):
            return found
        after = page.get("next_page") or page.get("last_id")


def get_template(template_id: str, bearer: str) -> dict:
    return call("GET", f"{API}/{template_id}", bearer)


def zip_map(data: bytes) -> dict[str, bytes]:
    """Map a skill archive to paths relative to its single top-level directory.

    Forward repackages uploads with SKILL.md at the root, so only a nested archive is stripped.
    """
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        roots = {n.split("/", 1)[0] for n in names}
        strip = "SKILL.md" not in names and len(roots) == 1 and all("/" in n for n in names)
        files = {}
        for name in names:
            rel = name.split("/", 1)[1] if strip else name
            files[rel] = archive.read(name)
        return files


def compare_skill(title: str, remote: dict[str, bytes], local_zip: Path) -> list[str]:
    """Every file in the rebuilt archive must exist byte-for-byte in the stored version."""
    if not local_zip.is_file():
        return [f"{local_zip} missing"]
    local = zip_map(local_zip.read_bytes())
    problems = []
    for rel, want in local.items():
        have = remote.get(rel)
        if have is None:
            problems.append(f"{rel}: missing")
        elif hashlib.sha256(have).digest() != hashlib.sha256(want).digest():
            problems.append(f"{rel}: differs")
    for probe in VERIFY.get(title, ()):
        if probe not in remote:
            problems.append(f"{probe}: missing")
    return problems


def fetch_skill_zip(skill_id: str, version: str, bearer: str) -> bytes:
    req = urllib.request.Request(f"{SKILLS_API}/{skill_id}/versions/{version}/content")
    req.add_header("Authorization", f"Bearer {bearer}")
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"skill {skill_id} version {version} -> HTTP {exc.code}") from None


def resolve_pins(bindings: list[dict], catalog: dict[str, dict], bearer: str,
                 verify: bool = True) -> dict[str, str]:
    """Resolve each binding to its pinned version and verify rebuilt archives byte-for-byte."""
    pins: dict[str, str] = {}
    for binding in bindings:
        skill_id, title = binding["skill_id"], binding["title"]
        shell = catalog.get(skill_id)
        if shell is None:
            raise SystemExit(f"skill {skill_id} ({title}) not found")
        if shell.get("display_title") != title:
            raise SystemExit(f"skill {skill_id} is {shell.get('display_title')!r}, expected {title!r}")
        version = str(binding.get("version") or shell.get("latest_version") or "")
        if not version:
            raise SystemExit(f"skill {title} has no version")
        if verify and title in VERIFY:
            remote = zip_map(fetch_skill_zip(skill_id, version, bearer))
            problems = compare_skill(title, remote, DIST / f"{title}.zip")
            if problems:
                raise SystemExit(f"skill {title} version {version} does not match the rebuilt artifact: "
                                 + "; ".join(problems[:6]))
        pins[skill_id] = version
    return pins


def pinned(bindings: list[dict]) -> list[dict]:
    return [{"type": "custom", "skill_id": b["skill_id"], "version": b["version"]} for b in bindings]


def env_body(keys: list[str], bearer: str) -> dict | None:
    unknown = set(keys) - ALLOWED_ENV
    if unknown:
        raise SystemExit(f"refusing to inject unknown environment variables: {sorted(unknown)}")
    return {key: bearer for key in keys} if keys else None


def tools_body(enabled: list[str], mcp_entries: list[dict]) -> list[dict]:
    if not enabled:
        raise SystemExit("every template needs a non-empty tool allowlist")
    return [{"type": AGENT_TOOLSET, "enabled_tools": list(enabled)}] + json.loads(json.dumps(mcp_entries))


def mcp_entries(template: dict) -> list[dict]:
    return [dict(tool) for tool in template.get("tools") or []
            if isinstance(tool, dict) and tool.get("type") == "mcp_toolset"]


def model_id(value) -> str:
    return value if isinstance(value, str) else value["id"]


def plan(manifest: dict) -> list[str]:
    lines = [f"budget per API session: {manifest['session_budget']}"]
    for key in ("desk_head", "trader"):
        item = manifest[key]
        env = ", ".join(item.get("environment_variables") or []) or "none"
        lines.append(f"{item['template_name']} (clone {item['source_template_id']}): "
                     f"model {model_id(item['model'])}, max_tool_rounds {item['max_tool_rounds']}, "
                     f"tools {'+'.join(item['tools'])}, env {env}, {len(item['skills'])} pinned skills")
    for seat in manifest["seats"]:
        env = ", ".join(seat.get("environment_variables") or []) or "none"
        lines.append(f"{seat['template_name']} (clone {manifest['seat_source_template_id']}): "
                     f"model {model_id(seat['model'])}, max_tool_rounds {seat['max_tool_rounds']}, "
                     f"tools {'+'.join(seat['tools'])}, env {env}, {len(seat['skills'])} pinned skills")
    return lines


def save(manifest: dict, path: Path) -> None:
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def ensure_target(target: dict, source_id: str, by_name: dict[str, str], bearer: str,
                  manifest: dict, path: Path, description: str) -> str:
    if target.get("template_id"):
        return target["template_id"]
    name = target["template_name"]
    if name in by_name:
        raise SystemExit(f"template {name!r} already exists ({by_name[name]}); "
                         "archive it or set template_id explicitly instead of updating in place")
    created = call("POST", f"{API}/{source_id}/clone", bearer, {"name": name, "description": description})
    target["template_id"] = created["id"]
    save(manifest, path)
    print(f"cloned {name} -> {created['id']}")
    return created["id"]


def mount_memory(template_id: str, bearer: str, manifest: dict) -> None:
    store = manifest["memory_store_id"]
    url = f"{MOUNTS_API}/{manifest['identity_id']}/templates/{template_id}/memory_stores"
    try:
        call("POST", url, bearer, {"memory_store_id": store, "access": "read_write"})
    except RuntimeError as exc:
        if "HTTP 409" not in str(exc):
            raise
    page = call("GET", url + "?limit=50", bearer)
    items = page.get("data") or []
    match = [m for m in items if store in json.dumps(m)]
    access = (match[0].get("access") if match else None) or (items[0].get("access") if items else None)
    if access != "read_write":
        raise SystemExit(f"memory store {store} is not read_write on {template_id} "
                         f"(read back access={access!r})")
    print(f"mounted {store} read_write on {template_id}")


def apply_manifest(manifest: dict, path: Path, bearer: str) -> None:
    by_name = list_templates(bearer)
    catalog = skill_catalog(bearer)
    head, trader = manifest["desk_head"], manifest["trader"]

    all_bindings = head["skills"] + trader["skills"] + [b for s in manifest["seats"] for b in s["skills"]]
    pins = resolve_pins(all_bindings, catalog, bearer)
    for binding in all_bindings:
        binding["version"] = pins[binding["skill_id"]]

    head_source = get_template(head["source_template_id"], bearer)
    trader_source = get_template(trader["source_template_id"], bearer)
    head_mcp = mcp_entries(head_source)
    trader_mcp = mcp_entries(trader_source)

    head_id = ensure_target(head, head["source_template_id"], by_name, bearer, manifest, path,
                            "US Trend Desk desk-head (v2)")
    trader_id = ensure_target(trader, trader["source_template_id"], by_name, bearer, manifest, path,
                              "US Trend Desk trader (v2)")
    for seat in manifest["seats"]:
        ensure_target(seat, manifest["seat_source_template_id"], by_name, bearer, manifest, path,
                      f"US Trend Desk seat: {seat['seat']} (v2)")

    for seat in manifest["seats"]:
        call("POST", f"{API}/{seat['template_id']}", bearer, {
            "name": seat["template_name"], "description": f"US Trend Desk seat: {seat['seat']} (v2)",
            "model": seat["model"], "system": prompt_of(seat["prompt"]),
            "max_tool_rounds": seat["max_tool_rounds"],
            "tools": tools_body(seat["tools"], head_mcp),
            "skills": pinned(seat["skills"]),
            "environment_variables": env_body(seat.get("environment_variables") or [], bearer),
            "multiagent": None,
        })
        print(f"updated {seat['seat']} ({seat['template_id']}): {len(seat['skills'])} skills, "
              f"tools {'+'.join(seat['tools'])}")

    call("POST", f"{API}/{trader_id}", bearer, {
        "name": trader["template_name"], "description": "US Trend Desk trader (v2)",
        "model": trader["model"], "system": prompt_of(trader["prompt"]),
        "max_tool_rounds": trader["max_tool_rounds"],
        "tools": tools_body(trader["tools"], trader_mcp),
        "skills": pinned(trader["skills"]),
        "environment_variables": env_body(trader.get("environment_variables") or [], bearer),
        "multiagent": None,
    })
    print(f"updated trader ({trader_id}): {len(trader['skills'])} skills, tools {'+'.join(trader['tools'])}")

    roster = [{"type": "agent", "template_id": s["template_id"], "name": s["seat"]}
              for s in manifest["seats"]]
    roster.append({"type": "agent", "template_id": trader_id, "name": "trader"})
    call("POST", f"{API}/{head_id}", bearer, {
        "name": head["template_name"], "description": "US Trend Desk desk-head (v2)",
        "model": head["model"], "system": prompt_of(head["prompt"]),
        "max_tool_rounds": head["max_tool_rounds"],
        "tools": tools_body(head["tools"], head_mcp),
        "skills": pinned(head["skills"]),
        "environment_variables": env_body(head.get("environment_variables") or [], bearer),
        "multiagent": {"type": "coordinator", "agents": roster},
    })
    print(f"updated desk-head ({head_id}): {len(roster)} roster entries, {len(head['skills'])} skills")

    for template_id in (head_id, trader_id):
        mount_memory(template_id, bearer, manifest)

    save(manifest, path)
    print("wrote template ids and pinned versions to", path.name)


def prompt_of(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8").strip()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="write changes; default is a dry run")
    p.add_argument("--manifest", default=str(MANIFEST))
    args = p.parse_args(argv)
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    for line in plan(manifest):
        print(line)
    if not args.apply:
        print("dry run: pass --apply to write")
        return 0

    apply_manifest(manifest, manifest_path, token())
    return 0


if __name__ == "__main__":
    sys.exit(main())
