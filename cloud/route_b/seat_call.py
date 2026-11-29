"""One stateless Forward turn for a Route B cloud seat (scout, skeptic, coach).

  powershell -NoProfile -Command "$env:QODER_PAT=[Environment]::GetEnvironmentVariable('QODER_PAT','User'); .venv\\Scripts\\python.exe scripts\\premarket.py"

The token is read from QODER_PAT only inside this process, never printed, logged or written.
Each call creates a session, sends one message, waits for idle, saves the reply and appends
its credit usage to logs/cloud_calls/<date>.jsonl. A call above seats.json alert_credits is
appended to state/cloud_alerts.json and returned with alert=true.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from desk_common import LOGS_DIR, STATE_DIR, utc_now  # noqa: E402
from local_ops import SGT  # noqa: E402

API = "https://api.qoder.com/api/v1/forward"
SEATS_PATH = Path(__file__).resolve().parent / "seats.json"
TERMINAL = {"idle", "stopped", "failed", "archived", "completed", "cancelled", "error"}


class SeatError(RuntimeError):
    pass


def load_seats() -> dict:
    return json.loads(SEATS_PATH.read_text(encoding="utf-8"))


def token() -> str:
    value = os.environ.get("QODER_PAT")
    if not value:
        raise SeatError("missing: QODER_PAT in the environment (never pass it as an argument)")
    return value


def call(method: str, url: str, bearer: str, body=None, timeout: float = 120):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {bearer}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise SeatError(f"{method} {url.rsplit('/api/v1', 1)[-1]} -> HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise SeatError(f"{method} {url.rsplit('/api/v1', 1)[-1]} -> {exc.reason}") from None


def seat_template(seat: str, seats: dict, now: datetime) -> str:
    spec = seats["seats"][seat]
    temporary = spec.get("temporary_template")
    if temporary and now < datetime.fromisoformat(temporary["until"]):
        return temporary["template_id"]
    return spec["template_id"]


def create_session(seat: str, title: str, bearer: str, seats: dict | None = None) -> str:
    seats = seats or load_seats()
    spec = seats["seats"][seat]
    body = {
        "identity_id": seats["identity_id"],
        "template_id": seat_template(seat, seats, utc_now()),
        "title": title,
        "budget": {"type": "limit", "max_credit_cost": spec["max_credit_cost"]},
    }
    doc = call("POST", f"{API}/sessions", bearer, body)
    sid = doc.get("id") or (doc.get("data") or {}).get("id")
    if not sid:
        raise SeatError(f"session create returned no id: {json.dumps(doc)[:300]}")
    return sid


def send_message(bearer: str, sid: str, prompt: str) -> dict:
    body = {"events": [{"type": "user.message", "content": [{"type": "text", "text": prompt}]}]}
    return call("POST", f"{API}/sessions/{sid}/events", bearer, body)


def session_state(bearer: str, sid: str) -> dict:
    doc = call("GET", f"{API}/sessions/{sid}", bearer)
    return doc.get("data") or doc


def session_events(bearer: str, sid: str) -> list[dict]:
    doc = call("GET", f"{API}/sessions/{sid}/events?limit=100&order=asc", bearer)
    rows = doc.get("data") or doc.get("events") or []
    return [r for r in rows if isinstance(r, dict)]


def credits_of(state: dict):
    usage = state.get("usage")
    if isinstance(usage, dict):
        for key in ("total_credits", "credits", "total_credit_cost"):
            if isinstance(usage.get(key), (int, float)):
                return float(usage[key])
    if isinstance(usage, list):
        total = [u.get("credits") for u in usage if isinstance(u.get("credits"), (int, float))]
        if total:
            return round(sum(total), 4)
    return None


def _text_parts(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type", "text") == "text")
    return ""


def extract_reply(events: list[dict]) -> str:
    """The last assistant message in the session, as text."""
    chunks = []
    for event in events:
        kind = str(event.get("type") or "").lower()
        if "message" not in kind or kind.startswith("user.") or kind in ("user.message", "session.message"):
            continue
        text = _text_parts(event.get("content"))
        if not text and isinstance(event.get("data"), dict):
            text = _text_parts(event["data"].get("content")) or str(event["data"].get("text") or "")
        if text.strip():
            chunks.append(text)
    return chunks[-1] if chunks else ""


def wait_for_reply(bearer: str, sid: str, timeout: float = 420, poll: float = 6) -> dict:
    deadline = time.monotonic() + timeout
    state: dict = {}
    while time.monotonic() < deadline:
        state = session_state(bearer, sid)
        status = str(state.get("status") or "").lower()
        if status in TERMINAL:
            return state
        time.sleep(poll)
    raise SeatError(f"session {sid} still running after {int(timeout)}s (last status "
                    f"{state.get('status')!r}); it will keep running, review it manually")


def parse_json_reply(text: str) -> dict:
    text = text.strip()
    if not text:
        raise ValueError("empty reply")
    if text.startswith("```"):
        text = text.split("```")[1] if len(text.split("```")) > 1 else text
        if text.lstrip().lower().startswith("json"):
            text = text.lstrip()[4:]
    start = text.find("{")
    if start < 0:
        raise ValueError("reply has no JSON object")
    doc, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(doc, dict):
        raise ValueError("reply JSON is not an object")
    return doc


def log_call(record: dict, alert_credits: float = 10) -> dict:
    stamp = datetime.fromisoformat(record["ts_sgt"]).astimezone(SGT).date().isoformat()
    path = LOGS_DIR / "cloud_calls" / f"{stamp}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    credits = record.get("credits")
    if isinstance(credits, (int, float)) and credits > alert_credits:
        alerts_path = STATE_DIR / "cloud_alerts.json"
        try:
            doc = json.loads(alerts_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {"alerts": []}
        doc.setdefault("alerts", []).append({k: record.get(k) for k in
                                             ("ts_sgt", "seat", "session_id", "credits", "budget")})
        alerts_path.parent.mkdir(parents=True, exist_ok=True)
        alerts_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        return {"alert": True, "reason": f"{credits:g} credits above {alert_credits:g}"}
    return {"alert": False}


def run_seat(seat: str, prompt: str, *, title: str, out_path: Path, timeout: float = 420,
             dry_run: bool = False) -> dict:
    seats = load_seats()
    if seat not in seats["seats"]:
        raise SeatError(f"unknown seat {seat!r}")
    base = {"seat": seat, "title": title, "prompt_chars": len(prompt),
            "ts_sgt": utc_now().astimezone(SGT).isoformat(timespec="seconds")}
    if dry_run:
        return {**base, "dry_run": True, "session_id": None, "credits": None, "text": ""}
    bearer = token()
    sid = create_session(seat, title, bearer, seats)
    send_message(bearer, sid, prompt)
    state = wait_for_reply(bearer, sid, timeout=timeout)
    text = extract_reply(session_events(bearer, sid))
    record = {**base, "session_id": sid, "status": state.get("status"),
              "credits": credits_of(state), "budget": seats["seats"][seat]["max_credit_cost"],
              "reply_chars": len(text)}
    record.update(log_call(record, float(seats.get("alert_credits", 10))))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"seat": seat, "session_id": sid, "credits": record["credits"],
                                    "ts_sgt": record["ts_sgt"], "text": text}, indent=2) + "\n",
                        encoding="utf-8")
    return {**record, "text": text, "reply_file": str(out_path)}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--seat", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--prompt-file", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--timeout", type=float, default=420)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    prompt = Path(a.prompt_file).read_text(encoding="utf-8")
    try:
        result = run_seat(a.seat, prompt, title=a.title, out_path=Path(a.out),
                          timeout=a.timeout, dry_run=a.dry_run)
    except SeatError as exc:
        print(json.dumps({"error": str(exc)}))
        return 1 if str(exc).startswith("missing: QODER_PAT") else 2
    result.pop("text", None)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
