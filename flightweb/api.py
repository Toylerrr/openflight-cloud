"""The /v1 wire contract — an open, compatible implementation of the
FlightWeb contract documented in the open-flight/openflight uploader spec.

Endpoint summary (paths under /v1):
  GET  /health                                  → 200 {"status":"ok"}
  POST /device-link/start                       → link_code + poll_token
  POST /device-link/poll                        → pending / expired / linked
  PUT  /sessions/{uuid}                         → 201 new · 200 duplicate
  PUT  /sessions/{uuid}/captures/{kind}/{shot}  → 201/200, matches by shot

All contract status codes and reasons follow the upstream tables:
  401 {missing_or_malformed_token | invalid_or_revoked_token}
  402 {quota_exceeded}                  (never returned here: no entitlements)
  413 {body_too_large | inflated_too_large | capture_too_large}
  422 {invalid_session_id | session_uuid_mismatch | invalid_gzip |
       no_valid_jsonl | invalid_device_name | missing_poll_token |
       unknown_capture_kind | invalid_shot_number | invalid_capture}
  429 {rate_limited} + Retry-After      (§1: back off per Retry-After)
  404 {unknown_poll_token}              (unknown OR already consumed)
  404 {session_not_found}               (capture before its session landed)
"""

import json
import uuid
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, current_app, g, jsonify, request

from . import wire
from .db import get_db
from .ratelimit import (
    CAPTURE_RATE,
    LINK_POLL_RATE,
    LINK_START_RATE,
    UPLOAD_RATE,
    SlidingWindow,
)
from .store import BlobStore

bp = Blueprint("api", __name__)

# Single-process limiter; see ratelimit.py.
limiter = SlidingWindow()

ISO = "%Y-%m-%dT%H:%M:%S.%f"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _json_body() -> dict:
    try:
        data = json.loads(request.get_data(as_text=True) or "{}")
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _err(status: int, reason: str, headers: dict = None) -> Response:
    resp = jsonify({"reason": reason})
    resp.status_code = status
    if headers:
        resp.headers.update(headers)
    return resp


def _client_ip() -> str:
    # Prefer the immediate TCP peer; set X-Forwarded-For-aware limits at the
    # reverse proxy if you front this with one.
    return request.remote_addr or "unknown"


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@bp.get("/v1/health")
def health():
    return jsonify({"status": "ok"})


# ---------------------------------------------------------------------------
# Device linking (§2)
# ---------------------------------------------------------------------------


@bp.post("/v1/device-link/start")
def link_start():
    payload = _json_body()
    device_name = (payload.get("device_name") or "").strip()
    # §2a: required, 1–64 chars after trimming.
    if not device_name or len(device_name) > 64:
        return _err(422, "invalid_device_name")

    retry_after = limiter.allow(f"link-start:{_client_ip()}", *LINK_START_RATE)
    if retry_after is not None:
        return _err(429, "rate_limited", {"Retry-After": str(retry_after)})

    db = get_db()
    now, expires = _now(), _now() + timedelta(seconds=wire.LINK_EXPIRES_S)
    # Link codes are short: make sure the new one does not collide with a live one.
    for _ in range(50):
        link_code = wire.new_link_code()
        live = db.execute(
            "SELECT 1 FROM link_requests WHERE link_code = ? AND status = 'pending'"
            " AND expires_at > ?",
            (link_code, _iso(now)),
        ).fetchone()
        if live is None:
            break
    else:  # pragma: no cover — 48^8 live codes; unreachable collision
        return _err(500, "link_code_generation_failed")

    poll_token = wire.new_poll_token()
    db.execute(
        "INSERT INTO link_requests (device_name, client_version, link_code,"
        " poll_token_hash, client_ip, status, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
        (
            device_name,
            str(payload.get("client_version") or "")[:64],
            link_code,
            wire.sha256_hex(poll_token),
            _client_ip(),
            _iso(now),
            _iso(expires),
        ),
    )
    db.commit()
    current_app.logger.info("link requested: %s (%s)", device_name, link_code)
    return jsonify(
        {
            "link_code": link_code,
            "poll_token": poll_token,
            "interval_s": wire.LINK_INTERVAL_S,
            "expires_s": wire.LINK_EXPIRES_S,
        }
    )


@bp.post("/v1/device-link/poll")
def link_poll():
    payload = _json_body()
    poll_token = payload.get("poll_token")
    if not poll_token or not isinstance(poll_token, str):
        return _err(422, "missing_poll_token")

    # §2c: 30 polls / 60 s per poll_token.
    retry_after = limiter.allow(f"link-poll:{wire.sha256_hex(poll_token)}", *LINK_POLL_RATE)
    if retry_after is not None:
        return _err(429, "rate_limited", {"Retry-After": str(retry_after)})

    db = get_db()
    row = db.execute(
        "SELECT * FROM link_requests WHERE poll_token_hash = ?",
        (wire.sha256_hex(poll_token),),
    ).fetchone()
    if row is None:
        # §2c: unknown OR already-consumed both answer 404.
        return _err(404, "unknown_poll_token")

    now = _now()
    if row["status"] == "issued":
        # The token was consumed when pairing completed.
        return _err(404, "unknown_poll_token")
    if row["status"] == "expired" or _iso(now) > row["expires_at"]:
        db.execute("UPDATE link_requests SET status='expired' WHERE id = ?", (row["id"],))
        db.commit()
        return jsonify({"status": "expired"})
    if row["status"] == "pending":
        return jsonify({"status": "pending"})

    # Owner approved the code on the /link page. Issue the device credential
    # exactly once: the UPDATE's status guard makes concurrent polls safe.
    device_id = str(uuid.uuid4())
    token = wire.new_device_token()
    claimed = db.execute(
        "UPDATE link_requests SET status='issued', issued_device_id = ?"
        " WHERE id = ? AND status = 'approved'",
        (device_id, row["id"]),
    )
    if claimed.rowcount != 1:  # pragma: no cover — a simultaneous poll won the race
        return _err(404, "unknown_poll_token")
    db.execute(
        "INSERT INTO devices (id, name, token_hash, client_version, created_at, last_seen_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            device_id,
            row["device_name"],
            wire.sha256_hex(token),
            row["client_version"],
            _iso(now),
            _iso(now),
        ),
    )
    db.commit()
    # §2c: the linked response — with the plaintext token — is shown once.
    return jsonify({"status": "linked", "device_token": token, "device_id": device_id})


# ---------------------------------------------------------------------------
# Bearer auth (§3)
# ---------------------------------------------------------------------------


def _device_or_401():
    """Resolve the Authorization bearer token to a device row, or None with
    the contract's 401 already raised into flask.g."""
    header = request.headers.get("Authorization", "")
    parts = header.split(" ", 1)
    if len(parts) != 2 or parts[0] != "Bearer" or not wire.DEVICE_TOKEN_RE.match(parts[1].strip()):
        g.auth_error = _err(401, "missing_or_malformed_token")
        return None
    device = get_db().execute(
        "SELECT * FROM devices WHERE token_hash = ?", (wire.sha256_hex(parts[1].strip()),)
    ).fetchone()
    if device is None:
        g.auth_error = _err(401, "invalid_or_revoked_token")
        return None
    db = get_db()
    db.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (_iso(_now()), device["id"]))
    db.commit()
    return device


def _read_body_capped(cap: int) -> bytes:
    """Read the request body enforcing a hard cap before buffering it all."""
    declared = request.headers.get("Content-Length")
    try:
        if declared is not None and int(declared) > cap:
            raise wire.BodyTooLarge()
    except ValueError:
        pass
    stream = request.stream
    total = 0
    chunks = []
    while True:
        chunk = stream.read(1 << 20)
        if not chunk:
            break
        total += len(chunk)
        if total > cap:
            raise wire.BodyTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# Session upload (§3)
# ---------------------------------------------------------------------------


@bp.put("/v1/sessions/<session_id>")
def upload_session(session_id: str):
    device = _device_or_401()
    if device is None:
        return g.auth_error

    # §3: 120 uploads / hour per device.
    retry_after = limiter.allow(f"upload:{device['id']}", *UPLOAD_RATE)
    if retry_after is not None:
        return _err(429, "rate_limited", {"Retry-After": str(retry_after)})

    session_id = session_id.strip().lower()
    if wire.valid_session_id(session_id) is None:
        return _err(422, "invalid_session_id")

    try:
        body = _read_body_capped(wire.MAX_BODY_GZ)
    except wire.BodyTooLarge:
        return _err(413, "body_too_large")

    try:
        inflated = wire.read_gzip(body)
    except wire.InflatedTooLarge:
        return _err(413, "inflated_too_large")
    except wire.InvalidGzip:
        return _err(422, "invalid_gzip")

    parsed = wire.parse_session(inflated.decode("utf-8", errors="replace"))
    if parsed.valid_lines == 0:
        return _err(422, "no_valid_jsonl")

    # §3: a session_start with a session_uuid must equal the URL id.
    if parsed.session_uuid and not wire.session_ids_match(session_id, parsed.session_uuid):
        return _err(422, "session_uuid_mismatch")

    db = get_db()
    store: BlobStore = current_app.config["BLOB_STORE"]
    existing = db.execute(
        "SELECT id, shot_count FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()

    if existing is not None:
        # §3: PUT is idempotent; never replace a stored blob (§4b: a filtered
        # upload is not replaced by a later raw one).
        return jsonify({"session_id": session_id, "shot_count": existing["shot_count"]})

    blob_path = store.session_blob(session_id)
    store.write_atomic(blob_path, body)
    db.execute(
        "INSERT INTO sessions (id, device_id, device_name, created_at, started_at,"
        " shot_count, stored_size, inflated_size, filtered, raw, client_version, blob_path)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            session_id,
            device["id"],
            device["name"],
            _iso(_now()),
            parsed.started_at,
            parsed.shot_count,
            len(body),
            len(inflated),
            1 if parsed.filtered else 0,
            1 if parsed.raw else 0,
            request.headers.get("X-Client-Version") or device["client_version"],
            str(blob_path),
        ),
    )
    for shot in parsed.shots:
        db.execute(
            "INSERT INTO shots (session_id, shot_number, entry_type, data) VALUES (?, ?, ?, ?)",
            (session_id, shot["shot_number"], "shot_detected", json.dumps(shot)),
        )
    db.commit()
    current_app.logger.info(
        "session %s from %s (%d shots)", session_id, device["name"], parsed.shot_count
    )
    return jsonify({"session_id": session_id, "shot_count": parsed.shot_count}), 201


# ---------------------------------------------------------------------------
# Capture upload (§4b) — raw opt-in devices send IWR6843 L3 dumps here
# ---------------------------------------------------------------------------


@bp.put("/v1/sessions/<session_id>/captures/<kind>/<shot_number>")
def upload_capture(session_id: str, kind: str, shot_number: str):
    device = _device_or_401()
    if device is None:
        return g.auth_error

    if kind not in wire.CAPTURE_KINDS:
        return _err(422, "unknown_capture_kind")

    try:
        shot = int(shot_number)
        if shot < 0:
            raise ValueError
    except (ValueError, TypeError):
        return _err(422, "invalid_shot_number")

    session_id = session_id.strip().lower()
    if wire.valid_session_id(session_id) is None:
        return _err(422, "invalid_session_id")

    db = get_db()
    session_row = db.execute("SELECT id FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if session_row is None:
        # §4b: 404 means "session not stored (yet)" → the client retries later.
        return _err(404, "session_not_found")

    # §4b: 1200 / hour per device.
    retry_after = limiter.allow(f"capture:{device['id']}", *CAPTURE_RATE)
    if retry_after is not None:
        return _err(429, "rate_limited", {"Retry-After": str(retry_after)})

    try:
        data = _read_body_capped(wire.CAPTURE_MAX)
    except wire.BodyTooLarge:
        return _err(413, "capture_too_large")
    if not wire.capture_is_valid(data):
        return _err(422, "invalid_capture")

    existing = db.execute(
        "SELECT shot_matched FROM captures WHERE session_id = ? AND kind = ? AND shot_number = ?",
        (session_id, kind, shot),
    ).fetchone()
    if existing is not None:
        return jsonify(
            {
                "session_id": session_id,
                "kind": kind,
                "shot_number": shot,
                "shot_matched": bool(existing["shot_matched"]),
            }
        )

    shot_matched = (
        db.execute(
            "SELECT 1 FROM shots WHERE session_id = ? AND shot_number = ?", (session_id, shot)
        ).fetchone()
        is not None
    )
    store: BlobStore = current_app.config["BLOB_STORE"]
    path = store.capture_blob(session_id, kind, shot)
    store.write_atomic(path, data)
    db.execute(
        "INSERT INTO captures (session_id, kind, shot_number, path, byte_size, file_name,"
        " shot_matched, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            session_id,
            kind,
            shot,
            str(path),
            len(data),
            request.headers.get("X-Capture-Filename"),
            1 if shot_matched else 0,
            _iso(_now()),
        ),
    )
    db.commit()
    return (
        jsonify(
            {
                "session_id": session_id,
                "kind": kind,
                "shot_number": shot,
                "shot_matched": shot_matched,
            }
        ),
        201,
    )
