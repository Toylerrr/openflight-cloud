"""SQLite metadata store.

SQLite holds only structured data (devices, link requests, session metadata,
parsed shots, capture index). The session blobs and capture binaries live on
disk verbatim — see store.py.
"""

import sqlite3
from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  id              TEXT PRIMARY KEY,
  name            TEXT NOT NULL,
  token_hash      TEXT NOT NULL UNIQUE,
  client_version  TEXT,
  created_at      TEXT NOT NULL,
  last_seen_at    TEXT
);

CREATE TABLE IF NOT EXISTS link_requests (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  device_name      TEXT NOT NULL,
  client_version   TEXT,
  link_code        TEXT NOT NULL,
  poll_token_hash  TEXT NOT NULL UNIQUE,
  client_ip        TEXT,
  -- pending → approved → issued (exactly once); expired is terminal.
  status           TEXT NOT NULL DEFAULT 'pending',
  created_at       TEXT NOT NULL,
  expires_at       TEXT NOT NULL,
  approved_at      TEXT,
  issued_device_id TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
  id           TEXT PRIMARY KEY,          -- lowercased session UUID (§3)
  device_id    TEXT NOT NULL,
  device_name  TEXT,
  created_at   TEXT NOT NULL,
  started_at   TEXT,
  shot_count   INTEGER NOT NULL DEFAULT 0,
  stored_size  INTEGER,                   -- gzipped blob size on disk
  inflated_size INTEGER,                  -- size before gzip
  filtered     INTEGER NOT NULL DEFAULT 1,
  raw          INTEGER NOT NULL DEFAULT 0,
  client_version TEXT,
  blob_path    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shots (
  session_id  TEXT NOT NULL,
  shot_number INTEGER NOT NULL,
  entry_type  TEXT NOT NULL DEFAULT 'shot_detected',
  data        TEXT NOT NULL,              -- the raw JSON of the line
  PRIMARY KEY (session_id, shot_number)
);

CREATE TABLE IF NOT EXISTS captures (
  session_id   TEXT NOT NULL,
  kind         TEXT NOT NULL,
  shot_number  INTEGER NOT NULL,
  path         TEXT NOT NULL,
  byte_size    INTEGER,
  file_name    TEXT,                      -- provenance from X-Capture-Filename
  shot_matched INTEGER NOT NULL DEFAULT 1,
  uploaded_at  TEXT NOT NULL,
  PRIMARY KEY (session_id, kind, shot_number)
);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DB_PATH"]
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        g.db = conn
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


SCHEMA_VERSION = 1


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
