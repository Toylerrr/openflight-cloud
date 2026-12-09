"""Seed the local server with a realistic demo: three paired devices and
four sessions (7i, driver x2, and a 6-club mixed bag), pushed through the
real /v1 contract exactly the way the Pi's uploader would.

Idempotent: device tokens are cached in scripts/.demo_tokens.json and reused
while the server still accepts them; sessions/captures dedupe server-side,
so re-running is safe.

Usage: python scripts/demo_seed.py [base_url]
"""

import gzip
import getpass
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
# No secret lives in the repo: use $FLIGHTWEB_PASSWORD, else ask interactively.
PASSWORD = os.environ.get("FLIGHTWEB_PASSWORD") or getpass.getpass("web console password: ")
TOKEN_CACHE = Path(__file__).resolve().parent / ".demo_tokens.json"


def fetch(method: str, url: str, data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items() or {}), exc.read()


def browser_opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def token_alive(token: str) -> bool:
    """A cheap authenticated probe: re-PUT one fixed session (idempotent 200)."""
    uuid_probe = "00000000-0000-4000-8000-000000000001"
    body = gzip.compress(json.dumps(
        {"type": "upload_manifest", "format_version": 1, "client_version": "demo",
         "filtered": True, "kept_entry_types": []}).encode())
    status, _, _ = fetch(
        "PUT", f"{BASE}/v1/sessions/{uuid_probe}", body,
        {"Authorization": f"Bearer {token}"},
    )
    return status != 401


def pair(device_name: str) -> str:
    status, _, body = fetch(
        "POST", f"{BASE}/v1/device-link/start",
        json.dumps({"device_name": device_name, "client_version": "0.3.0"}).encode(),
        {"Content-Type": "application/json"},
    )
    assert status == 200, (status, body)
    start = json.loads(body)

    browser = browser_opener()
    browser.open(f"{BASE}/login", urllib.parse.urlencode({"password": PASSWORD}).encode())
    page = browser.open(
        f"{BASE}/link", urllib.parse.urlencode({"link_code": start["link_code"]}).encode()
    ).read()
    assert b"next poll will pair" in page, f"approve failed for {start['link_code']}"

    while True:
        status, _, body = fetch(
            "POST", f"{BASE}/v1/device-link/poll",
            json.dumps({"poll_token": start["poll_token"]}).encode(),
            {"Content-Type": "application/json"},
        )
        poll = json.loads(body)
        if poll["status"] == "linked":
            return poll["device_token"]
        assert poll["status"] == "pending", poll
        time.sleep(1)


_TOKENS = json.loads(TOKEN_CACHE.read_text()) if TOKEN_CACHE.exists() else {}


def device_token(name: str, fresh: bool = False) -> str:
    if not fresh and _TOKENS.get(name) and token_alive(_TOKENS[name]):
        return _TOKENS[name]
    token = pair(name)
    _TOKENS[name] = token
    TOKEN_CACHE.write_text(json.dumps(_TOKENS, indent=2))
    return token


def make_session(club: str, shot_specs: list[dict], started: str, seed: str = "") -> tuple[str, bytes]:
    session_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, seed or f"demo:{club}:{started}")).lower()
    lines = [
        json.dumps({
            "type": "upload_manifest", "format_version": 1, "client_version": "0.3.0",
            "device_id": "demo", "filtered": True,
            "kept_entry_types": ["session_start", "shot_detected", "session_error", "session_end"],
        }),
        json.dumps({"type": "session_start", "session_uuid": session_uuid,
                    "ts": started, "club": club, "format_version": 1}),
    ]
    for spec in shot_specs:
        lines.append(json.dumps({"type": "shot_detected", **spec}))
    lines.append(json.dumps({"type": "session_end", "ts": ended(started)}))
    return session_uuid, ("\n".join(lines) + "\n").encode("utf-8")


def ended(started: str) -> str:
    hh, mm = int(started[11:13]), int(started[14:16])
    mm += 2
    return f"{started[:11]}{hh + mm // 60:02d}:{mm % 60:02d}:00"


def upload(token: str, session_uuid: str, body: bytes) -> int:
    """PUT a session; returns the accepted status (201 stored / 200 duplicate)."""
    status, _, resp = fetch(
        "PUT", f"{BASE}/v1/sessions/{session_uuid}", gzip.compress(body),
        {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/x-ndjson",
            "Content-Encoding": "gzip",
        },
    )
    assert status in (200, 201), (status, resp)
    return status


def upload_capture(token: str, session_uuid: str, shot: int, data: bytes, name: str) -> int:
    status, _, resp = fetch(
        "PUT", f"{BASE}/v1/sessions/{session_uuid}/captures/iwr6843/{shot}", data,
        {"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream",
         "X-Capture-Filename": name},
    )
    assert status in (200, 201), (status, resp)
    return status


def shot(n: int, ts: str, **metrics) -> dict:
    return {"type": "shot_detected", "shot_number": n, "ts": ts, **metrics}


SEVEN_IRON = dict(
    club="7 iron", club_speed_mph=78.0, ball_speed_mph=112.0, smash=1.44,
    launch_angle_deg=18.5, launch_angle_horizontal=-1.2, side_angle_deg=-0.4,
    carry_yd=168.0, total_yd=181.0, spin_rpm=7300.0,
)
DRIVER = dict(
    club="Driver", club_speed_mph=101.0, ball_speed_mph=149.0, smash=1.48,
    launch_angle_deg=12.8, launch_angle_horizontal=-2.3, side_angle_deg=1.1,
    carry_yd=246.0, total_yd=271.0, spin_rpm=2650.0,
)


def main() -> int:
    status, _, body = fetch("GET", f"{BASE}/v1/health")
    assert status == 200 and json.loads(body)["status"] == "ok"
    print("health ok")

    # --- device 1: garage pi, 7-iron session ---
    t1 = device_token("garage-pi-1")
    print("garage-pi-1 token ready")

    s1_id, s1 = make_session(
        "7 iron",
        [
            shot(1, "2026-12-08T17:05:31", **SEVEN_IRON),
            shot(2, "2026-12-08T17:07:12", club="7 iron", club_speed_mph=77.1, ball_speed_mph=110.2,
                 smash=1.43, launch_angle_deg=19.1, launch_angle_horizontal=-0.8, side_angle_deg=0.3,
                 carry_yd=164.0, total_yd=176.0, spin_rpm=7500.0),
            shot(3, "2026-12-08T17:08:47", **SEVEN_IRON | dict(ball_speed_mph=114.6, carry_yd=172.0,
                 total_yd=186.0, smash=1.47, spin_rpm=7100.0)),
            shot(4, "2026-12-08T17:10:05", club="7 iron", club_speed_mph=79.4, ball_speed_mph=115.0,
                 smash=1.45, launch_angle_deg=17.9, launch_angle_horizontal=0.6, side_angle_deg=-0.9,
                 carry_yd=171.0, total_yd=184.0, spin_rpm=7200.0),
            shot(5, "2026-12-08T17:11:20", club="7 iron", club_speed_mph=76.8, ball_speed_mph=109.4,
                 smash=1.42, launch_angle_deg=20.2, launch_angle_horizontal=2.0, side_angle_deg=1.6,
                 carry_yd=161.0, total_yd=172.0, spin_rpm=7800.0),
        ],
        "2026-12-08T17:05:00",
    )
    print(f"session 1: HTTP {upload(t1, s1_id, s1)}")

    # --- device 2: backyard radar, driver sessions ---
    t2 = device_token("backyard-radar")
    print("backyard-radar token ready")

    s2_id, s2 = make_session(
        "Driver",
        [
            shot(1, "2026-12-08T21:14:22", **DRIVER),
            shot(2, "2026-12-08T21:15:50", **DRIVER | dict(club_speed_mph=103.2, ball_speed_mph=151.8,
                 carry_yd=251.0, total_yd=277.0, spin_rpm=2450.0, launch_angle_horizontal=0.9)),
            shot(3, "2026-12-08T21:17:31", **DRIVER | dict(ball_speed_mph=146.2, carry_yd=240.0,
                 total_yd=264.0, spin_rpm=2900.0, smash=1.45)),
            shot(4, "2026-12-08T21:19:02", **DRIVER | dict(club_speed_mph=98.7, ball_speed_mph=144.0,
                 carry_yd=235.0, total_yd=258.0, spin_rpm=3100.0, launch_angle_deg=13.5)),
            shot(5, "2026-12-08T21:20:44", **DRIVER | dict(ball_speed_mph=153.5, carry_yd=257.0,
                 total_yd=285.0, spin_rpm=2300.0, smash=1.49)),
            shot(6, "2026-12-08T21:22:16", **DRIVER | dict(club_speed_mph=104.8, ball_speed_mph=154.2,
                 carry_yd=259.0, total_yd=288.0, spin_rpm=2280.0, launch_angle_horizontal=1.4)),
        ],
        "2026-12-08T21:14:00",
    )
    print(f"session 2: HTTP {upload(t2, s2_id, s2)}")

    # an older one from yesterday + an error entry
    s3_id, s3 = make_session(
        "Driver",
        [
            shot(1, "2026-12-07T09:02:14", **DRIVER | dict(ball_speed_mph=147.6, carry_yd=248.0,
                 total_yd=272.0, spin_rpm=2600.0)),
            shot(2, "2026-12-07T09:03:40", **DRIVER | dict(club_speed_mph=100.1, ball_speed_mph=148.9,
                 carry_yd=249.0, total_yd=273.0, spin_rpm=2550.0)),
        ],
        "2026-12-07T09:02:00", seed="demo:driver-morning-2",
    )
    lines = s3.split(b"\n")
    lines.insert(2, json.dumps({"type": "session_error", "ts": "2026-12-07T09:04:05",
                                "detail": "radar re-init after interference"}).encode())
    print(f"session 3: HTTP {upload(t2, s3_id, b'\n'.join(lines))}")

    # --- device 3: mixed-club range session (6 clubs → exercises the club colors) ---
    t3 = device_token("range-mixed")
    print("range-mixed token ready")
    bag = [
        shot(1, "2026-12-06T15:31:10", club="Pitching wedge", club_speed_mph=64.2, ball_speed_mph=90.8,
             smash=1.42, launch_angle_deg=28.6, launch_angle_horizontal=1.1, carry_yd=108.0,
             total_yd=118.0, spin_rpm=9400.0),
        shot(2, "2026-12-06T15:33:05", club="Pitching wedge", club_speed_mph=63.8, ball_speed_mph=89.5,
             smash=1.40, launch_angle_deg=29.4, launch_angle_horizontal=-0.7, carry_yd=105.5,
             total_yd=115.0, spin_rpm=9600.0),
        shot(3, "2026-12-06T15:35:22", club="9 iron", club_speed_mph=71.0, ball_speed_mph=101.5,
             smash=1.43, launch_angle_deg=23.8, launch_angle_horizontal=0.4, carry_yd=128.0,
             total_yd=140.0, spin_rpm=8600.0),
        shot(4, "2026-12-06T15:37:48", club="7 iron", club_speed_mph=78.5, ball_speed_mph=113.0,
             smash=1.44, launch_angle_deg=19.2, launch_angle_horizontal=-1.4, carry_yd=164.0,
             total_yd=178.0, spin_rpm=7200.0),
        shot(5, "2026-12-06T15:40:10", club="7 iron", club_speed_mph=79.1, ball_speed_mph=114.2,
             smash=1.44, launch_angle_deg=18.6, launch_angle_horizontal=2.2, carry_yd=167.0,
             total_yd=182.0, spin_rpm=7050.0),
        shot(6, "2026-12-06T15:43:37", club="5 iron", club_speed_mph=86.0, ball_speed_mph=124.0,
             smash=1.44, launch_angle_deg=16.1, launch_angle_horizontal=0.8, carry_yd=187.0,
             total_yd=205.0, spin_rpm=5200.0),
        shot(7, "2026-12-06T15:46:02", club="Hybrid", club_speed_mph=92.4, ball_speed_mph=133.5,
             smash=1.44, launch_angle_deg=14.8, launch_angle_horizontal=-1.9, carry_yd=203.0,
             total_yd=224.0, spin_rpm=4200.0),
        shot(8, "2026-12-06T15:48:55", club="3 wood", club_speed_mph=97.8, ball_speed_mph=142.1,
             smash=1.45, launch_angle_deg=13.0, launch_angle_horizontal=1.6, carry_yd=218.0,
             total_yd=242.0, spin_rpm=3400.0),
        shot(9, "2026-12-06T15:51:30", club="Driver", club_speed_mph=102.7, ball_speed_mph=151.5,
             smash=1.48, launch_angle_deg=12.4, launch_angle_horizontal=-2.6, carry_yd=249.0,
             total_yd=276.0, spin_rpm=2500.0),
        shot(10, "2026-12-06T15:54:18", club="Driver", club_speed_mph=104.1, ball_speed_mph=153.8,
             smash=1.48, launch_angle_deg=11.9, launch_angle_horizontal=0.5, carry_yd=254.0,
             total_yd=283.0, spin_rpm=2400.0),
    ]
    s4_id, s4 = make_session("mixed", bag, "2026-12-06T15:31:00", seed="demo:range-mixed")
    print(f"mixed session (10 shots, 6 clubs): HTTP {upload(t3, s4_id, s4)}")

    # one raw radar capture (as `openflight-cloud raw on` devices send) — ILD1 magic
    cap = b"ILD1" + bytes(range(256)) * 4
    print(f"capture: HTTP {upload_capture(t2, s2_id, 2, cap, 'iwr6843_20261208_211550_000_002.l3dump')}")

    print("\ndone — open http://localhost:8000 to see it")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
