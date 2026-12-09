"""Web console: pairing page (/link), dashboard, session viewer, downloads.

Self-hosted superpower over the hosted service: the /link page lists the
*pending* link codes from your own Pis, so pairing is one click — no typing
the code at all. Entering a code manually still works.
"""

import json
from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session as flask_session,
    url_for,
)

from .db import get_db

bp = Blueprint("webui", __name__)


def _authed() -> bool:
    return flask_session.get("authed") is True


def _require_auth():
    if not _authed():
        return redirect(url_for("webui.login", next=request.path))
    return None


@bp.get("/login", endpoint="login")
def login():
    if _authed():
        return redirect(url_for("webui.dashboard"))
    return render_template("login.html")


@bp.post("/login", endpoint="do_login")
def do_login():
    password = request.form.get("password", "")
    if password and password == current_app.config["WEB_PASSWORD"]:
        flask_session.permanent = True
        flask_session["authed"] = True
        target = request.args.get("next") or url_for("webui.dashboard")
        if not target.startswith("/"):  # never bounce off-site
            target = url_for("webui.dashboard")
        return redirect(target)
    return render_template("login.html", error="Wrong password."), 401


@bp.post("/logout", endpoint="logout")
def logout():
    flask_session.clear()
    return redirect(url_for("webui.login"))


# ---------------------------------------------------------------------------
# Pairing (§2b happens here)
# ---------------------------------------------------------------------------


@bp.route("/link", methods=["GET", "POST"], endpoint="link")
def link():
    resp = _require_auth()
    if resp:
        return resp
    db = get_db()
    if request.method == "POST":
        code = (request.form.get("link_code") or "").strip().upper()
        row = db.execute(
            "SELECT id FROM link_requests WHERE link_code = ? AND status = 'pending'"
            " AND expires_at > ?",
            (code, _now_iso()),
        ).fetchone()
        if row is not None:
            db.execute(
                "UPDATE link_requests SET status = 'approved', approved_at = ? WHERE id = ?",
                (_now_iso(), row["id"]),
            )
            db.commit()
            flash(f"Approved code {code}. The device's next poll will pair it.")
        else:
            flash(f"No pending link request matches '{code}'. Codes expire after 15 minutes.", "error")
    pending = db.execute(
        "SELECT * FROM link_requests WHERE status = 'pending' AND expires_at > ? ORDER BY id DESC",
        (_now_iso(),),
    ).fetchall()
    recent = db.execute(
        "SELECT * FROM link_requests WHERE status IN ('approved','issued','expired')"
        " ORDER BY id DESC LIMIT 20"
    ).fetchall()
    return render_template("link.html", pending=pending, recent=recent)


# ---------------------------------------------------------------------------
# Dashboard + session viewer
# ---------------------------------------------------------------------------


@bp.get("/", endpoint="dashboard")
def dashboard():
    resp = _require_auth()
    if resp:
        return resp
    db = get_db()
    devices = db.execute(
        "SELECT d.*,"
        " (SELECT COUNT(*) FROM sessions s WHERE s.device_id = d.id) AS n_sessions,"
        " (SELECT COUNT(*) FROM shots sh WHERE sh.session_id IN"
        "   (SELECT id FROM sessions WHERE device_id = d.id)) AS n_shots"
        " FROM devices d ORDER BY d.created_at DESC"
    ).fetchall()
    sessions = db.execute(
        "SELECT * FROM sessions ORDER BY created_at DESC LIMIT 500"
    ).fetchall()
    raw_opted = db.execute(
        "SELECT COUNT(*) AS n FROM sessions WHERE raw = 1"
    ).fetchone()["n"]

    from . import viz

    club_rows = viz.club_summary([
        {"data": _load(r["data"])} for r in db.execute("SELECT data FROM shots").fetchall()
    ])
    max_carry = max((r["carry_yd_avg"] for r in club_rows), default=0.0) or 1.0
    for r in club_rows:
        carry = r.get("carry_yd_avg")
        r["pct"] = min(100.0, max(6.0, 100.0 * carry / max_carry)) if carry is not None else 0.0
    return render_template(
        "dashboard.html", devices=devices, sessions=sessions, raw_opted=raw_opted,
        club_rows=club_rows,
    )


@bp.get("/sessions/<session_id>", endpoint="session_detail")
def session_detail(session_id: str):
    resp = _require_auth()
    if resp:
        return resp
    db = get_db()
    row = db.execute("SELECT * FROM sessions WHERE id = ?", (session_id.lower(),)).fetchone()
    if row is None:
        abort(404)
    shots = db.execute(
        "SELECT shot_number, data FROM shots WHERE session_id = ? ORDER BY shot_number",
        (session_id.lower(),),
    ).fetchall()

    from . import viz

    # Shot table: curated columns (club, when, the recognized metrics) — the
    # full field set (real logs carry ~70 fields per shot) stays in the blob.
    raw_rows = []
    parsed_shots, columns = [], ["shot_number", "club", "when"]
    for shot_row in shots:
        data = _load(shot_row["data"])
        raw_rows.append({"shot_number": shot_row["shot_number"], "data": data})
        metrics = viz.extract_metrics(data)
        entry = {
            "shot_number": shot_row["shot_number"],
            "club": metrics.get("club") or "—",
            "when": str(data.get("ts") or data.get("timestamp") or "—")[:19].replace("T", " "),
        }
        for metric in viz.METRIC_META:
            if metric in metrics:
                value = metrics[metric]
                # per-metric decimals from the display metadata — never %g,
                # which flips to scientific notation on 4+ digits
                entry[metric] = f"{value:.{viz.METRIC_META[metric][2]}f}"
                if metric not in columns:
                    columns.append(metric)
        parsed_shots.append(entry)

    column_labels = {"club": "Club", "when": "Time"}
    column_labels.update({m: viz.METRIC_META[m][0] for m in columns if m in viz.METRIC_META})

    analytics = viz.session_analytics(raw_rows)

    # KPI tiles: average + spread for the headline metrics.
    tiles = []
    for metric in viz.TILE_METRICS:
        stat = analytics["stats"].get(metric)
        if stat is None:
            continue
        label, unit, decimals = viz.METRIC_META[metric]
        tiles.append({
            "label": label,
            "value": f"{stat['mean']:.{decimals}f}" + (f" {unit}" if unit else ""),
            "range": f"σ {stat['stdev']:.{decimals}f} · {stat['min']:.{decimals}f}–{stat['max']:.{decimals}f}"
                     + (f" {unit}" if unit else "")
                     + f" · n {stat['n']}",
        })

    # Trend charts: one line per club (single club → single line + end label).
    charts, extra_charts = [], []
    for metric in ["carry_yd", "ball_speed_mph", "club_speed_mph", "smash",
                   "launch_angle_deg", "spin_rate_rpm"]:
        club_series = analytics["series_by_club"].get(metric)
        if not club_series:
            continue
        label, unit, decimals = viz.METRIC_META[metric]
        chart = {"key": metric, "label": label, "unit": unit, "decimals": decimals,
                 "series": club_series}
        if metric in ("carry_yd", "ball_speed_mph"):
            charts.append(chart)
        else:
            extra_charts.append(chart)

    # Per-club summary card ("how far / how fast" per club in this session).
    club_card = []
    for r in analytics["clubs"]:
        club_row = {"club": r["club"], "n": r["n"], "slot": analytics["slots"].get(r["club"], 0)}
        for metric, decimals in [
            ("carry_yd", 1), ("total_yd", 1), ("ball_speed_mph", 1),
            ("club_speed_mph", 1), ("smash", 2), ("spin_rate_rpm", 0),
        ]:
            avg = r.get(f"{metric}_avg")
            if avg is None:
                club_row[metric] = None
            else:
                label, unit, _ = viz.METRIC_META[metric]
                text = f"{avg:.{decimals}f}" + (f" {unit}" if unit else "")
                sd = r.get(f"{metric}_stdev")
                rng_lo, rng_hi = r.get(f"{metric}_min"), r.get(f"{metric}_max")
                club_row[metric] = {
                    "avg": text,
                    "sd": (f"±{sd:.{decimals}f}" if sd is not None else None),
                    "rng": (f"{rng_lo:.{decimals}f}–{rng_hi:.{decimals}f}"
                            + (f" {unit}" if unit else "") if rng_lo is not None else None),
                }
        club_card.append(club_row)

    viz_json = json.dumps({"points": analytics["points"], "charts": charts + extra_charts})
    captures = db.execute(
        "SELECT kind, shot_number, byte_size, file_name, shot_matched FROM captures"
        " WHERE session_id = ? ORDER BY kind, shot_number",
        (session_id.lower(),),
    ).fetchall()
    return render_template(
        "session.html",
        sess=row,
        shots=parsed_shots,
        columns=columns,
        captures=captures,
        tiles=tiles,
        charts=charts,
        extra_charts=extra_charts,
        club_card=club_card,
        viz_json=viz_json,
        column_labels=column_labels,
        has_analytics=bool(tiles),
    )


@bp.get("/sessions/<session_id>/download", endpoint="session_download")
def session_download(session_id: str):
    resp = _require_auth()
    if resp:
        return resp
    db = get_db()
    row = db.execute(
        "SELECT blob_path FROM sessions WHERE id = ?", (session_id.lower(),)
    ).fetchone()
    if row is None:
        abort(404)
    return send_file(row["blob_path"], mimetype="application/gzip", as_attachment=False)


@bp.get(
    "/sessions/<session_id>/captures/<kind>/<int:shot_number>", endpoint="capture_download"
)
def capture_download(session_id: str, kind: str, shot_number: int):
    resp = _require_auth()
    if resp:
        return resp
    db = get_db()
    row = db.execute(
        "SELECT path FROM captures WHERE session_id = ? AND kind = ? AND shot_number = ?",
        (session_id.lower(), kind, shot_number),
    ).fetchone()
    if row is None:
        abort(404)
    return send_file(row["path"], mimetype="application/octet-stream", as_attachment=False)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Deletion (web-console only — the /v1 device contract stays append-only
# per the upstream spec's §7 evolution rules)
# ---------------------------------------------------------------------------


@bp.post("/sessions/<session_id>/delete", endpoint="session_delete")
def session_delete(session_id: str):
    resp = _require_auth()
    if resp:
        return resp
    import shutil

    sid = session_id.strip().lower()
    db = get_db()
    store = current_app.config["BLOB_STORE"]
    row = db.execute("SELECT id FROM sessions WHERE id = ?", (sid,)).fetchone()
    if row is None:
        abort(404)

    # blobs first: session NDJSON + the whole captures subtree
    store.session_blob(sid).unlink(missing_ok=True)
    capture_dir = store.root / "captures" / sid
    if capture_dir.is_dir():
        shutil.rmtree(capture_dir, ignore_errors=True)

    db.execute("DELETE FROM captures WHERE session_id = ?", (sid,))
    db.execute("DELETE FROM shots WHERE session_id = ?", (sid,))
    db.execute("DELETE FROM sessions WHERE id = ?", (sid,))
    db.commit()
    current_app.logger.info("session %s deleted via web console", sid)
    flash(f"Session {sid[:8]}… deleted (blob, captures, and shots).")
    return redirect(url_for("webui.dashboard"))


@bp.post(
    "/sessions/<session_id>/captures/<kind>/<int:shot_number>/delete",
    endpoint="capture_delete",
)
def capture_delete(session_id: str, kind: str, shot_number: int):
    resp = _require_auth()
    if resp:
        return resp
    sid = session_id.strip().lower()
    db = get_db()
    store = current_app.config["BLOB_STORE"]
    row = db.execute(
        "SELECT shot_matched FROM captures WHERE session_id = ? AND kind = ? AND shot_number = ?",
        (sid, kind, shot_number),
    ).fetchone()
    if row is None:
        abort(404)

    store.capture_blob(sid, kind, shot_number).unlink(missing_ok=True)
    db.execute(
        "DELETE FROM captures WHERE session_id = ? AND kind = ? AND shot_number = ?",
        (sid, kind, shot_number),
    )
    db.commit()
    current_app.logger.info("capture %s/%s/%d deleted via web console", sid, kind, shot_number)
    flash(f"Capture {kind}/{shot_number} deleted.")
    return redirect(url_for("webui.session_detail", session_id=sid))


def _load(text):
    try:
        return json.loads(text) if text else {}
    except (json.JSONDecodeError, TypeError):
        return {}
