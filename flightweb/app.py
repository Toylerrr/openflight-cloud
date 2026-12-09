"""Flask application factory."""

import secrets
from pathlib import Path

from flask import Flask

from .db import close_db, init_db
from .store import BlobStore


def bootstrap_web_password(data_dir: Path) -> str:
    """The web-console password.

    Precedence: ``$FLIGHTWEB_PASSWORD`` (docker/.env) → ``data/web_password.txt``
    → generated on first run and written (mode ~0600) so a fresh deployment
    always has a known, readable credential. Never used for device tokens:
    devices authenticate with their own ``of_device_`` bearer tokens.
    """
    import os

    env_password = os.environ.get("FLIGHTWEB_PASSWORD")
    if env_password:
        return env_password
    path = data_dir / "web_password.txt"
    if path.exists():
        return path.read_text().strip()
    password = secrets.token_urlsafe(13)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(password + "\n")
    print("=" * 72)
    print(f"Web console password (generated, saved to {path}):")
    print(f"    {password}")
    print("Set FLIGHTWEB_PASSWORD to pin your own instead.")
    print("=" * 72)
    return password


def create_app(data_dir: Path = None) -> Flask:
    import os

    app = Flask(__name__)
    data_dir = Path(data_dir or os.environ.get("DATA_DIR", "data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    app.config["DATA_DIR"] = data_dir
    app.config["DB_PATH"] = data_dir / "flightweb.sqlite3"
    app.config["BLOB_STORE"] = BlobStore(data_dir)

    # A persistent web-secret so login cookies survive restarts.
    secret_path = data_dir / "secret_key"
    if not secret_path.exists():
        secret_path.write_bytes(secrets.token_bytes(32))
    app.secret_key = secret_path.read_bytes()
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
    )
    app.config["WEB_PASSWORD"] = bootstrap_web_password(data_dir)

    with sqlite_connect(app) as conn:
        init_db(conn)

    app.teardown_appcontext(close_db)

    from .api import limiter

    from . import api, webui

    app.register_blueprint(api.bp)
    app.register_blueprint(webui.bp)

    return app


def sqlite_connect(app: Flask):
    from contextlib import closing

    import sqlite3

    return closing(sqlite3.connect(app.config["DB_PATH"]))
