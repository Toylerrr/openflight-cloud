"""Import real OpenFlight session logs into the self-hosted cloud.

Scans a directory (recursively) for OpenFlight ``session_*.jsonl`` logs and
uploads each through /v1 exactly the way the Pi's uploader would:
  - builds the §4-filtered body (allowlist + upload_manifest first line)
  - --raw uploads everything except kld7_buffer instead (§4b)
  - uploads found ``iwr6843/*.l3dump`` captures per shot afterwards (§4b)
Sessions dedupe server-side by session_uuid, so re-runs are safe.

Usage:
  python scripts/import_sessions.py <directory> [--base-url URL] [--device NAME] [--raw]

Default base-url http://127.0.0.1:8000, device name "test-import".
"""

import gzip
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_BASE = "http://127.0.0.1:8000"
DEFAULT_DEVICE = "test-import"

# §4: the client's keep list; the manifest goes first.
KEEP_TYPES = {"session_start", "session_end", "shot_detected", "trigger_event", "session_error"}
RAW_DROP_TYPES = {"kld7_buffer"}
MAX_BODY_GZ = 20 * 1024 * 1024
MAX_INFLATED = 64 * 1024 * 1024
MAX_LINE_FILTERED = 32 * 1024
MAX_LINE_RAW = 1024 * 1024


def fetch(method: str, url: str, data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items() or {}), exc.read()


def pair(base: str, device_name: str, password: str) -> tuple[str, str]:
    """§2 dance, but the web side approves it for you (we're at the console)."""
    import http.cookiejar

    status, _, body = fetch(
        "POST", f"{base}/v1/device-link/start",
        json.dumps({"device_name": device_name}).encode(),
        {"Content-Type": "application/json"},
    )
    assert status == 200, (status, body)
    start = json.loads(body)

    if not password:
        password = input(f"web console password (for {start['link_code']} approval): ").strip()
    browser = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    browser.open(f"{base}/login", urllib.parse.urlencode({"password": password}).encode())
    page = browser.open(
        f"{base}/link", urllib.parse.urlencode({"link_code": start["link_code"]}).encode()).read()
    assert b"next poll will pair" in page, "code approval failed"

    while True:
        status, _, body = fetch(
            "POST", f"{base}/v1/device-link/poll",
            json.dumps({"poll_token": start["poll_token"]}).encode(),
            {"Content-Type": "application/json"},
        )
        poll = json.loads(body)
        if poll["status"] == "linked":
            return poll["device_token"], poll["device_id"]
        assert poll["status"] == "pending", poll
        time.sleep(1)


def build_filtered_body(raw_text: str, raw: bool, device_id: str) -> bytes:
    """The uploader's transformation: manifest line + allowlist filter + gzip."""
    kept_types = []
    lines = []
    dropped_over_cap = 0
    cap = MAX_LINE_RAW if raw else MAX_LINE_FILTERED
    for line in raw_text.splitlines():
        line, line_type = line.strip(), None
        if not line:
            continue
        try:
            obj = json.loads(line)
            line_type = obj.get("type") if isinstance(obj, dict) else None
        except (json.JSONDecodeError, ValueError):
            line_type = None
        if raw:
            # §4b: everything except deprecated kld7_buffer, 1 MB per-line guard.
            if line_type in RAW_DROP_TYPES:
                continue
            if len(line) > cap:
                dropped_over_cap += 1
                continue
            kept_types.append(line_type or "unknown")
        else:
            # §4: strict allowlist, 32 KB per-line cap. Anything unknown is dropped.
            if line_type not in KEEP_TYPES:
                continue
            if len(line) > cap:
                dropped_over_cap += 1
                continue
            kept_types.append(line_type)
        lines.append(line)
    manifest = {
        "type": "upload_manifest", "format_version": 1, "client_version": "import-1.0",
        "device_id": device_id, "raw": raw, "filtered": not raw,
        "kept_entry_types": sorted(set(kept_types)),
    }
    body = ("\n".join([json.dumps(manifest)] + lines) + "\n").encode("utf-8")
    inflated = len(body)
    gz = gzip.compress(body)
    assert len(gz) <= MAX_BODY_GZ and inflated <= MAX_INFLATED, "session exceeds caps"
    return gz


def find_session_uuid(text: str) -> str | None:
    for line in text.splitlines():
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict) and obj.get("type") == "session_start":
            sid = obj.get("session_uuid")
            if isinstance(sid, str) and sid:
                return sid.lower()
    return None


def import_one(token: str, base: str, path: Path, raw: bool, device_id: str) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    gz = build_filtered_body(text, raw, device_id)
    session_uuid = find_session_uuid(text) or path.stem
    status, _, resp = fetch(
        "PUT", f"{base}/v1/sessions/{session_uuid}", gz,
        {"Authorization": f"Bearer {token}", "Content-Type": "application/x-ndjson",
         "Content-Encoding": "gzip"},
    )
    if status not in (200, 201):
        print(f"  !! {path.name}: HTTP {status} {resp[:200].decode(errors='replace')}")
        return "failed"
    return "stored" if status == 201 else "duplicate"


def import_captures(token: str, base: str, path: Path, session_uuid: str) -> tuple[int, int]:
    """§4b uploads: any .l3dump referenced by an iwr6843_capture entry."""
    dump_dir = path.parent / "iwr6843"
    if not dump_dir.is_dir():
        return 0, 0
    dumps = {p.name: p for p in dump_dir.glob("*.l3dump")}
    if not dumps:
        return 0, 0
    ok, failed = 0, 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict) or obj.get("type") != "iwr6843_capture":
            continue
        captured = Path(str(obj.get("capture_path") or "")).name
        shot = obj.get("shot_number")
        match = dumps.get(captured) or (
            dumps.get(f"{session_uuid}_shot{shot:03d}.l3dump"))
        if match is None and shot is not None:
            # fall back to the only dump when naming differs
            cands = [p for p in dumps.values() if f"shot{shot:03d}" in p.name or f"_{shot:03d}_" in p.name]
            match = cands[0] if len(cands) == 1 else None
        if match is None or shot is None:
            continue
        data = match.read_bytes()
        if not data.startswith(b"ILD1") or len(data) > 8 * 1024 * 1024:
            continue
        status, _, resp = fetch(
            "PUT", f"{base}/v1/sessions/{session_uuid}/captures/iwr6843/{int(shot)}", data,
            {"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream",
             "X-Capture-Filename": match.name},
        )
        if status in (200, 201):
            ok += 1
        else:
            failed += 1
            print(f"  !! capture {match.name}: HTTP {status} {resp[:120].decode(errors='replace')}")
    return ok, failed


def main() -> int:
    args = sys.argv[1:]
    directory = None
    base, device, raw, password = DEFAULT_BASE, DEFAULT_DEVICE, False, ""
    i = 0
    while i < len(args):
        if args[i] == "--base-url":
            base = args[i + 1].rstrip("/"); i += 2
        elif args[i] == "--device":
            device = args[i + 1]; i += 2
        elif args[i] == "--password":
            password = args[i + 1]; i += 2
        elif args[i] == "--raw":
            raw = True; i += 1
        else:
            directory = args[i]; i += 1
    if not directory:
        print(__doc__)
        return 1

    root = Path(directory)
    sessions = sorted(root.rglob("session_*.jsonl"))
    print(f"{len(sessions)} session log(s) under {root}")
    if not sessions:
        return 0

    token, device_id = pair(base, device, password)
    print("paired")

    counts = {"stored": 0, "duplicate": 0, "failed": 0}
    total_caps = (0, 0)
    for path in sessions:
        outcome = import_one(token, base, path, raw, device_id)
        counts[outcome if outcome in counts else "failed"] += 1
        uuid_value = find_session_uuid(path.read_text(encoding="utf-8", errors="replace"))
        caps = (0, 0)
        if uuid_value and outcome != "failed":
            caps = import_captures(token, base, path, uuid_value)
        total_caps = (total_caps[0] + caps[0], total_caps[1] + caps[1])
        print(f"  {path.relative_to(root)}: {outcome} ({path.stat().st_size / 1024:.0f} KB"
              + (f", {caps[0]} capture(s)" if caps[0] else "") + ")")
    print(f"\ndone: {counts['stored']} stored, {counts['duplicate']} duplicate(s), "
          f"{counts['failed']} failed, {total_caps[0]} capture(s) uploaded"
          + (f", {total_caps[1]} capture(s) failed" if total_caps[1] else ""))
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
