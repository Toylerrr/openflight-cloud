"""End-to-end check: boot this server as a real process, then drive it over
real HTTP with a minimal, dependency-free client that mirrors the upstream
openflight-cloud client call-for-call (endpoint, headers, auth, gzip body).
Useful as a smoke test after deploying.

Usage:  python scripts/e2e_upstream_check.py
"""

import gzip
import http.cookiejar
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from tempfile import mkdtemp
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class NoFollow(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(method: str, url: str, data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items() or {}), exc.read()


def browser(session_cookie: tuple | None, method: str, url: str, data: dict | None = None):
    headers = {}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    cookie = f"{session_cookie[0]}={session_cookie[1]}" if session_cookie else None
    if cookie:
        headers["Cookie"] = cookie
    status, _, body = fetch(method, url, urllib.parse.urlencode(data).encode() if data is not None else None, headers)
    set_cookie = None
    return status, body, set_cookie


def main() -> int:
    data_dir = mkdtemp(prefix="flightweb-e2e-")
    port = 8157
    base = f"http://127.0.0.1:{port}"

    proc = subprocess.Popen(
        [sys.executable, "-m", "flightweb", "--host", "127.0.0.1", "--port", str(port),
         "--data", data_dir],
        cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        pw_file = Path(data_dir) / "web_password.txt"
        for _ in range(100):
            if pw_file.exists():
                break
            time.sleep(0.1)
        password = pw_file.read_text().strip()

        # health
        status, _, body = fetch("GET", f"{base}/v1/health")
        assert status == 200 and json.loads(body)["status"] == "ok", (status, body)
        print("1. health: ok")

        # Â§2a link start (as `openflight-cloud link` runs it)
        status, _, body = fetch(
            "POST", f"{base}/v1/device-link/start",
            json.dumps({"device_name": "garage pi e2e", "client_version": "0.3.0"}).encode(),
            {"Content-Type": "application/json"},
        )
        assert status == 200, (status, body)
        start = json.loads(body)
        print(f"2. link code {start['link_code']} issued (interval {start['interval_s']}s)")

        # human at the web console: login + approve (cookies are state here)
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        login_resp = opener.open(
            f"{base}/login",
            urllib.parse.urlencode({"password": password}).encode(),
        )
        assert login_resp.status == 200, login_resp.status
        page = opener.open(
            f"{base}/link",
            urllib.parse.urlencode({"link_code": start["link_code"]}).encode(),
        ).read()
        assert b"next poll will pair" in page, page
        print("3. code approved at the web console")

        # Â§2c poll â†’ linked once, then gone
        status, _, body = fetch(
            "POST", f"{base}/v1/device-link/poll",
            json.dumps({"poll_token": start["poll_token"]}).encode(),
            {"Content-Type": "application/json"},
        )
        assert status == 200, (status, body)
        linked = json.loads(body)
        assert linked["status"] == "linked" and linked["device_token"].startswith("of_device_"), linked
        token = linked["device_token"]
        status, _, body = fetch(
            "POST", f"{base}/v1/device-link/poll",
            json.dumps({"poll_token": start["poll_token"]}).encode(),
            {"Content-Type": "application/json"},
        )
        assert status == 404, (status, body)
        print(f"4. linked, device_id {linked['device_id']}; token shown exactly once")

        # Â§3+Â§4: filtered session Put
        session_uuid = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
        lines = [
            json.dumps({"type": "upload_manifest", "format_version": 1,
                        "client_version": "0.3.0", "device_id": linked["device_id"],
                        "filtered": True, "kept_entry_types": []}),
            json.dumps({"type": "session_start", "session_uuid": session_uuid,
                        "ts": "2026-12-08T10:00:00", "club": "7i"}),
            json.dumps({"type": "shot_detected", "shot_number": 1, "ball_speed_mph": 152.3,
                        "launch_angle_deg": 14.2, "carry_yd": 218.5, "smash": 1.51}),
            json.dumps({"type": "shot_detected", "shot_number": 2, "ball_speed_mph": 149.9,
                        "carry_yd": 212.0}),
            json.dumps({"type": "session_error", "detail": "radar reset"}),
            json.dumps({"type": "iq_blocks", "payload": "RAW-NEVER-PARSED"}),
        ]
        gz = gzip.compress(("\n".join(lines) + "\n").encode())
        status, _, body = fetch(
            "PUT", f"{base}/v1/sessions/{session_uuid}", gz,
            {"Authorization": f"Bearer {token}", "Content-Type": "application/x-ndjson",
             "Content-Encoding": "gzip"},
        )
        assert status == 201, (status, body)
        result = json.loads(body)
        assert result["shot_count"] == 2, result
        print(f"5. session uploaded: 201, shot_count={result['shot_count']}")

        status, _, body = fetch(
            "PUT", f"{base}/v1/sessions/{session_uuid}", gz,
            {"Authorization": f"Bearer {token}"},
        )
        assert status == 200, (status, body)
        print("6. duplicate upload: 200 (idempotent)")

        stored = gzip.decompress(
            (Path(data_dir) / "sessions" / f"{session_uuid}.ndjson.gz").read_bytes()
        ).decode()
        assert "RAW-NEVER-PARSED" in stored, "blob not stored verbatim"
        print("7. blob stored verbatim (device-side Â§4 filtering is authoritative)")

        # Â§4b capture
        cap = b"ILD1" + b"\x11" * 512
        status, _, body = fetch(
            "PUT", f"{base}/v1/sessions/{session_uuid}/captures/iwr6843/1", cap,
            {"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream",
             "X-Capture-Filename": "demo.l3dump"},
        )
        assert status == 201 and json.loads(body)["shot_matched"] is True, (status, body)
        status, _, body = fetch(
            "PUT", f"{base}/v1/sessions/{session_uuid}/captures/iwr6843/1", cap,
            {"Authorization": f"Bearer {token}"},
        )
        assert status == 200, (status, body)
        print("8. capture uploaded (201, matched shot 1) and duplicate (200)")

        # unauthorized reads bounce to login (no auto-redirect follow here)
        no_redirect = urllib.request.build_opener(NoFollow())
        try:
            no_redirect.open(f"{base}/sessions/{session_uuid}/download", timeout=15)
            raise AssertionError("download was reachable without login")
        except urllib.error.HTTPError as exc:
            assert exc.code == 302, exc.code
        print("9. downloads require the web login")

        print("\nE2E PASSED â€” uploader contract works end-to-end over real HTTP.")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
