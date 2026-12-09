"""Tests run the API against the wire contract of the real openflight-cloud
client (uploader spec §2/§3/§4/§4b)."""

import gzip
import json
import secrets
import uuid

import pytest


@pytest.fixture()
def app(tmp_path):
    from flightweb.app import create_app

    app = create_app(tmp_path)
    app.config["TESTING"] = True
    return app


@pytest.fixture()
def client(app):
    with app.test_client() as test_client:
        yield test_client


def make_session_body(session_uuid=None, shots=3, raw=False, extra_lines=()):
    if session_uuid is None:
        session_uuid = str(uuid.uuid4()).lower()
    manifest = {
        "type": "upload_manifest",
        "format_version": 1,
        "client_version": "0.3.0",
        "device_id": "d",
        "raw": raw,
        "filtered": not raw,
        "kept_entry_types": [],
    }
    lines = [json.dumps(manifest),
             json.dumps({"type": "session_start", "session_uuid": session_uuid, "ts": "2026-12-08T10:00:00"})]
    for n in range(1, shots + 1):
        lines.append(json.dumps({
            "type": "shot_detected", "shot_number": n, "ball_speed_mph": 150 + n,
            "carry_yd": 220 + 2 * n, "ts": f"2026-12-08T10:0{n}:00",
        }))
    lines.append(json.dumps({"type": "session_end", "ts": "2026-12-08T10:30:00"}))
    lines.extend(extra_lines)
    return session_uuid, ("\n".join(lines) + "\n").encode("utf-8")


def link_device(client, device_name="garage pi"):
    """Run the §2 dance as the real client would."""
    r = client.post("/v1/device-link/start", json={"device_name": device_name, "client_version": "0.3.0"})
    assert r.status_code == 200
    body = r.get_json()
    code = body["link_code"]
    letters, digits = code.split("-")
    assert len(letters) == 4 and len(digits) == 4
    assert all(c in "ABCDEFGHJKLMNPQRSTUVWXYZ" for c in letters)
    assert all(c in "23456789" for c in digits)
    assert body["interval_s"] == 5 and body["expires_s"] == 900

    # Pair it from the browser side (login + approve).
    with client.session_transaction() as s:
        s["authed"] = True
    r = client.post("/link", data={"link_code": code})
    assert r.status_code in (200, 302)

    r = client.post("/v1/device-link/poll", json={"poll_token": body["poll_token"]})
    assert r.status_code == 200
    linked = r.get_json()
    assert linked["status"] == "linked"
    assert linked["device_token"].startswith("of_device_")
    assert len(linked["device_token"]) == len("of_device_") + 32
    # §2c: exactly-once — the next poll on the consumed token answers 404.
    r = client.post("/v1/device-link/poll", json={"poll_token": body["poll_token"]})
    assert r.status_code == 404
    return linked["device_token"], body["link_code"]


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


def test_health(client):
    r = client.get("/v1/health")
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# Device linking (§2)
# ---------------------------------------------------------------------------


def test_link_start_rejects_bad_names(client):
    for name in ("", "   ", "x" * 65):
        r = client.post("/v1/device-link/start", json={"device_name": name})
        assert r.status_code == 422
        assert r.get_json()["reason"] == "invalid_device_name"
    # 64 chars is fine; trimming applies.
    r = client.post("/v1/device-link/start", json={"device_name": "  " + "a" * 64 + " "})
    assert r.status_code == 200


def test_link_and_upload_roundtrip(client):
    token, code = link_device(client)

    sid, body = make_session_body(shots=2)
    r = client.put(
        f"/v1/sessions/{sid}",
        data=gzip.compress(body),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/x-ndjson",
            "Content-Encoding": "gzip",
        },
    )
    assert r.status_code == 201
    assert r.get_json() == {"session_id": sid, "shot_count": 2}

    # §3: re-upload is a 200 duplicate, nothing replaced.
    r = client.put(
        f"/v1/sessions/{sid}",
        data=gzip.compress(body),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200
    assert r.get_json()["shot_count"] == 2


def test_link_codes_expire(client, app):
    from flightweb.db import get_db

    r = client.post("/v1/device-link/start", json={"device_name": "garage pi"})
    poll_token = r.get_json()["poll_token"]

    with app.test_request_context():
        db = get_db()
        db.execute("UPDATE link_requests SET expires_at = '2000-01-01'", )
        db.commit()
    r = client.post("/v1/device-link/poll", json={"poll_token": poll_token})
    assert r.status_code == 200
    assert r.get_json() == {"status": "expired"}


def test_session_auth(client):
    sid, body = make_session_body()
    gz = gzip.compress(body)
    path = f"/v1/sessions/{sid}"
    r = client.put(path, data=gz)  # no token
    assert r.status_code == 401
    assert r.get_json()["reason"] == "missing_or_malformed_token"
    r = client.put(path, data=gz, headers={"Authorization": "Bearer not_a_real_format"})
    assert r.status_code == 401
    r = client.put(
        path, data=gz,
        headers={"Authorization": "Bearer of_device_" + secrets.token_hex(16)},
    )
    assert r.status_code == 401
    assert r.get_json()["reason"] == "invalid_or_revoked_token"


def test_session_validation(client):
    token, _ = link_device(client)
    headers = {"Authorization": f"Bearer {token}"}

    # invalid session id
    r = client.put("/v1/sessions/not-a-uuid", data=gzip.compress(*make_session_body()[1:]), headers=headers)
    assert r.status_code == 422
    assert r.get_json()["reason"] == "invalid_session_id"

    # not gzip
    r = client.put(f"/v1/sessions/{uuid.uuid4()}", data=b"hello", headers=headers)
    assert r.status_code == 422
    assert r.get_json()["reason"] == "invalid_gzip"

    # no parseable jsonl
    sid = str(uuid.uuid4())
    r = client.put(f"/v1/sessions/{sid}", data=gzip.compress(b"\x00\x01\x02"), headers=headers)
    assert r.status_code == 422
    assert r.get_json()["reason"] == "no_valid_jsonl"

    # §3: session_uuid mismatch with the URL id
    other_id, body = make_session_body(shots=1)
    own_id = str(uuid.uuid4())  # URL says this, body says other_id
    r = client.put(f"/v1/sessions/{own_id}", data=gzip.compress(body), headers=headers)
    assert r.status_code == 422
    assert r.get_json()["reason"] == "session_uuid_mismatch"


def test_body_cap_gz(client):
    token, _ = link_device(client)
    sid, body = make_session_body()
    blob = gzip.compress(body)
    with open_limit_patch(app, 10):  # shrink the cap for the test
        r = client.put(
            f"/v1/sessions/{sid}", data=blob,
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 413
    assert r.get_json()["reason"] == "body_too_large"


class open_limit_patch:
    """Context manager to shrink MAX_BODY_GZ for a test."""

    def __init__(self, app, cap):
        self._app, self._cap = app, cap

    def __enter__(self):
        from flightweb import wire
        self._old = wire.MAX_BODY_GZ
        wire.MAX_BODY_GZ = self._cap

    def __exit__(self, *exc):
        from flightweb import wire
        wire.MAX_BODY_GZ = self._old


def test_filtered_entry_allowlist_stored_verbatim(client, app):
    """The device blob must land on disk exactly as received (§0)."""
    token, _ = link_device(client)
    sid, body = make_session_body(
        shots=1,
        extra_lines=(
            json.dumps({"type": "iq_blocks", "blob": "sensitive-raw-data"}),  # must be stored, not parsed
            json.dumps({"type": "shot_detected", "shot_number": 1, "duplicate": True}),  # deduped
        ),
    )
    gz = gzip.compress(body)
    r = client.put(f"/v1/sessions/{sid}", data=gz, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 201
    from flightweb.db import get_db

    with app.test_request_context():
        row = get_db().execute("SELECT shot_count FROM sessions WHERE id = ?", (sid,)).fetchone()
        assert row["shot_count"] == 1  # repeated shot_number deduped
    with client.session_transaction() as s:
        s["authed"] = True
    stored = client.get(f"/sessions/{sid}/download").data
    assert stored == gz  # verbatim


def test_upload_never_exposes_blob_to_others(client):
    token_a, _ = link_device(client, "device a")
    token_b, _ = link_device(client, "device b")
    with client.session_transaction() as s:
        s["authed"] = False
    # device b cannot fetch device a's blob via a forged cookie + api key...
    sid, body = make_session_body()
    r = client.put(f"/v1/sessions/{sid}", data=gzip.compress(body), headers={"Authorization": f"Bearer {token_a}"})
    assert r.status_code == 201
    with client.session_transaction() as s:
        s["authed"] = False
    assert client.get(f"/sessions/{sid}/download").status_code == 302  # bounced to login


# ---------------------------------------------------------------------------
# Captures (§4b)
# ---------------------------------------------------------------------------


def test_capture_flow(client):
    token, _ = link_device(client)
    sid = str(uuid.uuid4()).lower()
    headers = {"Authorization": f"Bearer {token}"}

    # §4b: capture before its session → 404, client retries later.
    r = client.put(f"/v1/sessions/{sid}/captures/iwr6843/1", data=b"ILD1234", headers=headers)
    assert r.status_code == 404
    assert r.get_json()["reason"] == "session_not_found"

    # land the session (it parses shots 1..1)
    _, body = make_session_body(session_uuid=sid, shots=1)
    r = client.put(f"/v1/sessions/{sid}", data=gzip.compress(body), headers=headers)
    assert r.status_code == 201

    # bad kind
    r = client.put(f"/v1/sessions/{sid}/captures/radar/1", data=b"ILD1234", headers=headers)
    assert r.status_code == 422
    assert r.get_json()["reason"] == "unknown_capture_kind"

    # bad number
    r = client.put(f"/v1/sessions/{sid}/captures/iwr6843/nine", data=b"ILD1234", headers=headers)
    assert r.status_code == 422
    assert r.get_json()["reason"] == "invalid_shot_number"

    # bad magic
    r = client.put(f"/v1/sessions/{sid}/captures/iwr6843/1", data=b"XLD1", headers=headers)
    assert r.status_code == 422
    assert r.get_json()["reason"] == "invalid_capture"

    # happy path — shot 1 exists → shot_matched true
    r = client.put(f"/v1/sessions/{sid}/captures/iwr6843/1", data=b"ILD1" + b"\x00" * 100, headers=headers)
    assert r.status_code == 201
    assert r.get_json() == {"session_id": sid, "kind": "iwr6843", "shot_number": 1, "shot_matched": True}

    # duplicate → 200
    r = client.put(f"/v1/sessions/{sid}/captures/iwr6843/1", data=b"ILD1" + b"\x00" * 100, headers=headers)
    assert r.status_code == 200

    # unmatched shot number still stored, reported as matched=false
    r = client.put(f"/v1/sessions/{sid}/captures/iwr6843/9", data=b"ILD1\x00", headers=headers)
    assert r.status_code == 201
    assert r.get_json()["shot_matched"] is False


# ---------------------------------------------------------------------------
# Rate limits (§2/§3 windows)
# ---------------------------------------------------------------------------


def test_link_poll_rate_limit(client):
    from flightweb.api import limiter

    limiter.reset()
    r = client.post("/v1/device-link/start", json={"device_name": "garage pi"})
    poll_token = r.get_json()["poll_token"]
    statuses = []
    for _ in range(31):
        rr = client.post("/v1/device-link/poll", json={"poll_token": poll_token})
        statuses.append(rr.status_code)
    assert 429 in statuses
    limited = [rr for rr in statuses if rr == 429]
    assert limited  # §1: honor Retry-After
    assert len([s for s in statuses if s == 429]) >= 1


def test_delete_session_and_capture(client, app):
    """Web-console deletes remove blob + captures + rows; /v1 stays append-only."""
    token, _ = link_device(client)
    headers = {"Authorization": f"Bearer {token}"}
    sid, body = make_session_body(shots=2)
    gz = gzip.compress(body)

    r = client.put(f"/v1/sessions/{sid}", data=gz, headers=headers)
    assert r.status_code == 201
    r = client.put(f"/v1/sessions/{sid}/captures/iwr6843/1", data=b"ILD1\x00" * 4, headers=headers)
    assert r.status_code == 201

    blob = app.config["DATA_DIR"] / "sessions" / f"{sid}.ndjson.gz"
    cap = app.config["DATA_DIR"] / "captures" / sid / "iwr6843" / "1"
    assert blob.exists() and cap.exists()

    # unauthenticated delete must not delete anything (bounced to login)
    with client.session_transaction() as s:
        s["authed"] = False
    r = client.post(f"/sessions/{sid}/delete")
    assert r.status_code == 302
    assert blob.exists()
    with client.session_transaction() as s:
        s["authed"] = True

    # capture delete: file + row gone, session survives
    r = client.post(f"/sessions/{sid}/captures/iwr6843/1/delete")
    assert r.status_code == 302
    assert not cap.exists()
    from flightweb.db import get_db

    with app.test_request_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) n FROM captures WHERE session_id=?", (sid,)).fetchone()["n"] == 0
        assert db.execute("SELECT COUNT(*) n FROM sessions WHERE id=?", (sid,)).fetchone()["n"] == 1

    # session delete: everything gone
    r = client.post(f"/sessions/{sid}/delete")
    assert r.status_code == 302
    assert not blob.exists()
    with app.test_request_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) n FROM sessions WHERE id=?", (sid,)).fetchone()["n"] == 0
        for table in ("shots", "captures"):
            n = db.execute(f"SELECT COUNT(*) n FROM {table} WHERE session_id=?", (sid,)).fetchone()["n"]
            assert n == 0, table

    # ...and the id is free again: the same upload lands as fresh (201)
    r = client.put(f"/v1/sessions/{sid}", data=gz, headers=headers)
    assert r.status_code == 201
    # cleanup for symmetry: remove the re-uploaded session
    client.post(f"/sessions/{sid}/delete")


def test_web_login_flow(client, app):
    # wrong password → 401
    r = client.post("/login", data={"password": "bad"})
    assert r.status_code == 401
    # the generated password is in data/web_password.txt
    pw_file = app.config["DATA_DIR"] / "web_password.txt"
    r = client.post("/login", data={"password": pw_file.read_text().strip()})
    assert r.status_code == 302
    assert client.get("/").status_code == 200
