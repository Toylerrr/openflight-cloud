"""Wire-contract primitives shared by the API and the web UI.

Every constant here traces to a rule in the upstream uploader spec
(docs/reference/cloud-uploader-spec.md in the open-flight/openflight repo),
sections referenced as §2, §3, §4, §4b below.
"""

import gzip
import json
import re
import secrets
import string
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

# §4: the client's allowlist; the server parses these into structured rows
# while storing the whole blob verbatim.
KEEP_TYPES = {
    "session_start",
    "session_end",
    "shot_detected",
    "trigger_event",
    "session_error",
    "upload_manifest",
}

# §7: unknown entry types and unknown fields are accepted, never rejected.
# They land verbatim in the stored blob; they are just not parsed further.

# §4b: raw mode keeps everything except the deprecated kld7_buffer dumps.
RAW_DROP_TYPES = {"kld7_buffer"}

LINK_CODE_ALPHABET = string.ascii_uppercase  # filtered below
TOKEN_ALPHABET = string.ascii_letters + string.digits

# §8 reference values.
MAX_BODY_GZ = 20 * 1024 * 1024  # §3: 20 MB gzipped body cap
MAX_INFLATED = 64 * 1024 * 1024  # §3: 64 MB inflated cap
MAX_LINE_FILTERED = 32 * 1024  # §4: per-line cap in filtered mode
MAX_LINE_RAW = 1024 * 1024  # §4b: 1 MB per-line guard in raw mode

CAPTURE_MAX = 8 * 1024 * 1024  # §4b: 8 MB per capture
CAPTURE_MAGIC = b"ILD1"  # §4b: only accept real IWR6843 L3 dumps
CAPTURE_KINDS = {"iwr6843"}

LINK_INTERVAL_S = 5  # §2: minimum seconds between polls
LINK_EXPIRES_S = 900  # §2: link-code lifetime (~15 min)


def _link_code_alphabet() -> str:
    # §2: ^[ABCDEFGHJKLMNPQRSTUVWXYZ]{4}$ — no I or O.
    return "".join(c for c in LINK_CODE_ALPHABET if c not in "IO")


def new_link_code() -> str:
    """A code shaped ˆ^[ABCDEFGHJKLMNPQRSTUVWXYZ]{4}-[2-9]{4}$, readable off a screen."""
    letters = "".join(secrets.choice(_link_code_alphabet()) for _ in range(4))
    digits = "".join(secrets.choice("23456789") for _ in range(4))
    return f"{letters}-{digits}"


def new_poll_token() -> str:
    """High-entropy opaque token; treated as a secret (never logged)."""
    return secrets.token_urlsafe(48)


def new_device_token() -> str:
    """§2: of_device_ followed by 32 chars of [0-9A-Za-z]."""
    return "of_device_" + "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(32))


def sha256_hex(value: str) -> str:
    """The server stores only SHA-256 hashes of bearer/poll tokens (§2)."""
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


DEVICE_TOKEN_RE = re.compile(r"^of_device_[0-9A-Za-z]{32}$")


class BodyTooLarge(Exception):
    """Gzipped request body exceeded MAX_BODY_GZ → 413 body_too_large."""


class InflatedTooLarge(Exception):
    """Decompressed body exceeded MAX_INFLATED → 413 inflated_too_large."""


class InvalidGzip(Exception):
    """Body was not valid gzip → 422 invalid_gzip."""


def read_gzip(body: bytes) -> bytes:
    """Validate and decompress a session-upload body with the spec caps.

    Streams the decompression under MAX_INFLATED so a gzip bomb cannot blow
    up the process memory before the cap rejects it.
    """
    if not body:
        raise InvalidGzip("empty body")
    dec = zlib.decompressobj(31)  # gzip
    out = bytearray()
    pos = 0
    try:
        while not dec.eof:
            chunk = body[pos : pos + (1 << 20)]
            pos += len(chunk)
            if not chunk:
                raise InvalidGzip("truncated stream")
            out += dec.decompress(chunk)
            if len(out) > MAX_INFLATED:
                raise InflatedTooLarge()
    except zlib.error as exc:
        raise InvalidGzip(str(exc)) from exc
    except InflatedTooLarge:
        raise
    return bytes(out)


@dataclass
class ParsedSession:
    """What the server extracts from the NDJSON, in addition to storing it verbatim."""

    session_uuid: Optional[str] = None  # from the session_start line (§3)
    started_at: Optional[str] = None  # session_start's timestamp field, if any
    shot_count: int = 0  # unique shot_detected numbers (deduped)
    valid_lines: int = 0  # parseable JSON lines used
    raw: bool = False  # manifest said raw (§4b)
    manifest_seen: bool = False
    filtered: bool = True  # manifest said filtered (the normal §4 path)
    kept_types: Set[str] = field(default_factory=set)
    dropped_over_cap: int = 0
    shots: List[Dict[str, Any]] = field(default_factory=list)  # parsed shot rows
    session_start: Optional[Dict[str, Any]] = None
    session_end: Optional[Dict[str, Any]] = None


def _json_line(line: str) -> Optional[Dict[str, Any]]:
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def parse_session(text: str) -> ParsedSession:
    """Extract structured data from an inflated session body.

    The blob is stored verbatim by the caller; this only decides what gets
    parsed into queryable rows. Follows §4/§4b: filtered mode parses the
    allowlist under a 32 KB per-line cap, raw mode parses everything except
    kld7_buffer under a 1 MB cap. Invalid lines are skipped, never rejected (§7).
    """
    parsed = ParsedSession()
    lines = text.split("\n")

    # Find the manifest first (normally line 1, but lenient per §7): it tells
    # us whether this device uploaded filtered or raw.
    any_valid = False
    for line in lines:
        line = line.strip()
        if not line:
            continue
        obj = _json_line(line)
        if obj is None:
            continue
        any_valid = True
        if obj.get("type") == "upload_manifest":
            parsed.manifest_seen = True
            parsed.raw = obj.get("raw") is True
            parsed.filtered = obj.get("filtered") is not False
            break
    if not any_valid:
        return parsed  # zero parseable lines → caller answers no_valid_jsonl

    line_cap = MAX_LINE_RAW if parsed.raw else MAX_LINE_FILTERED
    seen_shot_numbers = set()

    for line in lines:
        line = line.strip()
        if not line:
            continue
        obj = _json_line(line)
        if obj is None:
            continue
        line_type = obj.get("type")
        if not isinstance(line_type, str):
            continue
        if len(line) > line_cap:  # §4/§4b: per-line guard; kept verbatim, not parsed
            parsed.dropped_over_cap += 1
            continue
        if parsed.raw:
            # §4b: everything except the deprecated kld7_buffer dumps.
            if line_type in RAW_DROP_TYPES:
                continue
        elif line_type not in KEEP_TYPES:
            continue
        parsed.valid_lines += 1
        parsed.kept_types.add(line_type)
        if line_type == "shot_detected":
            number = obj.get("shot_number")
            if isinstance(number, int) and number not in seen_shot_numbers:
                seen_shot_numbers.add(number)
                parsed.shot_count += 1
                parsed.shots.append(obj)
        elif line_type == "session_start":
            parsed.session_start = obj
            uuid_value = obj.get("session_uuid")
            if isinstance(uuid_value, str) and uuid_value:
                parsed.session_uuid = uuid_value
            started = obj.get("ts") or obj.get("timestamp") or obj.get("started_at")
            if isinstance(started, str):
                parsed.started_at = started
        elif line_type == "session_end":
            parsed.session_end = obj
    return parsed


def new_session_id() -> str:
    return str(uuid.uuid4()).lower()


def valid_session_id(value: str) -> Optional[str]:
    """§3: lowercase UUID; None if the id is invalid."""
    if not value:
        return None
    try:
        return str(uuid.UUID(value, version=None)).lower()
    except (ValueError, AttributeError):
        return None


def session_ids_match(url_id: str, body_uuid: Optional[str]) -> bool:
    """§3: case-insensitive comparison of the URL id and the session_start uuid."""
    if not body_uuid:
        return True
    try:
        return valid_session_id(url_id) == valid_session_id(body_uuid)
    except ValueError:
        return False


def capture_is_valid(data: bytes) -> bool:
    """§4b: non-empty and starts with the ILD1 magic."""
    return len(data) >= 4 and data[:4] == CAPTURE_MAGIC
