"""Analytics for the session viewer and club-distance tables.

Turns raw shot_detected entries (which may use any field spelling — §7 says
unknown fields pass through) into chart-ready structures. Pure functions;
templates and the small JS chart layer render them.
"""

import math

# Field spellings seen across OpenFlight clients, tried in order. The first
# four keys match the real shot_detected schema (openflight 0.2.x, verified
# against live session logs); the rest are tolerant fallbacks (§7).
FIELD_CANDIDATES = {
    "carry_yd": ["estimated_carry_yards", "carry_yd", "carry_yards", "carry_distance_yd", "carry"],
    "total_yd": ["total_yd", "total_yards", "total_distance_yd", "total"],
    "ball_speed_mph": ["ball_speed_mph", "ball_speed", "ballSpeedMph"],
    "club_speed_mph": ["club_speed_mph", "club_speed", "clubSpeedMph", "swing_speed_mph"],
    "smash": ["smash_factor", "smash", "smashFactor"],
    "launch_angle_deg": ["launch_angle_vertical", "launch_angle_deg", "launch_angle", "vertical_angle_deg"],
    "azimuth_deg": ["launch_angle_horizontal", "azimuth_deg", "azimuth",
                    "horizontal_angle_deg", "side_angle_deg"],
    "spin_rate_rpm": ["spin_rpm", "spin_rate_rpm", "spin_rate"],
}

# Display metadata: (label, unit, decimals)
METRIC_META = {
    "carry_yd": ("Carry", "yd", 1),
    "total_yd": ("Total", "yd", 1),
    "ball_speed_mph": ("Ball speed", "mph", 1),
    "club_speed_mph": ("Club speed", "mph", 1),
    "smash": ("Smash", "", 2),
    "launch_angle_deg": ("Launch", "°", 1),
    "azimuth_deg": ("Azimuth", "°", 1),
    "spin_rate_rpm": ("Spin", "rpm", 0),
}

# The KPI tile set, in display order.
TILE_METRICS = ["carry_yd", "ball_speed_mph", "smash", "launch_angle_deg", "spin_rate_rpm"]

# Fields the per-club summary cards show: club summary rows are keyed
# flat like carry_avg / ball_speed_mph_avg for templates.
CLUB_TABLE_METRICS = ["carry_yd", "total_yd", "ball_speed_mph", "club_speed_mph",
                      "smash", "launch_angle_deg", "spin_rate_rpm"]


def _number(value) -> float | None:
    """Best-effort float: numbers, numeric strings, but not bools/None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (ValueError, TypeError):
        return None


def extract_metrics(entry: dict) -> dict:
    """Pull the recognized metrics out of one shot_detected entry (or row data)."""
    out = {}
    for metric, candidates in FIELD_CANDIDATES.items():
        for key in candidates:
            value = _number(entry.get(key))
            if value is not None:
                out[metric] = value
                break
    club = entry.get("club") or entry.get("club_name") or entry.get("clubName")
    if isinstance(club, str) and club.strip():
        out["club"] = club.strip()
    return out


def lateral_yd(carry: float, azimuth_deg: float | None) -> float:
    """Landing offset from the target line: carry × tan(azimuth)."""
    if azimuth_deg is None:
        return 0.0
    return carry * math.tan(math.radians(azimuth_deg))


def _stdev(nums: list[float]) -> float:
    if len(nums) < 2:
        return 0.0
    mean = sum(nums) / len(nums)
    return math.sqrt(sum((x - mean) ** 2 for x in nums) / (len(nums) - 1))


def club_summary(shot_rows: list[dict]) -> list[dict]:
    """Group shots by club: per-metric average with spread (gapping-style).

    Flat keys for templates: carry_avg / carry_stdev / carry_min / carry_max,
    ball_speed_mph_avg, club_speed_mph_avg, smash_avg, spin_avg, total_avg …
    Ordered longest club first (by avg carry, then avg ball speed).
    """
    by_club: dict[str, dict[str, list[float]]] = {}
    for row in shot_rows:
        metrics = extract_metrics(row["data"])
        club = metrics.get("club")
        if not club:
            continue
        bucket = by_club.setdefault(club, {})
        for metric, value in metrics.items():
            if metric == "club":
                continue
            bucket.setdefault(metric, []).append(value)

    rows = []
    for club, bucket in by_club.items():
        row = {"club": club, "n": max(len(v) for v in bucket.values()) or 0}
        for metric in CLUB_TABLE_METRICS:
            nums = bucket.get(metric) or []
            if nums:
                row[f"{metric}_avg"] = sum(nums) / len(nums)
                row[f"{metric}_stdev"] = _stdev(nums)
                row[f"{metric}_min"] = min(nums)
                row[f"{metric}_max"] = max(nums)
            else:
                row[f"{metric}_avg"] = row[f"{metric}_stdev"] = None
                row[f"{metric}_min"] = row[f"{metric}_max"] = None
        rows.append(row)
    rows.sort(key=lambda r: (
        r["carry_yd_avg"] if r["carry_yd_avg"] is not None else -1,
        r["ball_speed_mph_avg"] if r["ball_speed_mph_avg"] is not None else -1,
    ), reverse=True)
    return rows


def assign_club_slots(club_rows: list[dict]) -> dict[str, int]:
    """Fixed-order categorical slots for clubs (longest club first).

    Slot 0 renders --viz-club-0 (blue); order is stable across pages so a
    club never changes hue between the dashboard and a session page.
    """
    return {r["club"]: i for i, r in enumerate(club_rows)}


def session_analytics(shot_rows: list[dict]) -> dict:
    """Chart-ready structures for one session.

    `shot_rows` are the webui-parsed shots: {"shot_number": int, "data": dict}.
    Returns points (map + tooltips), per-metric-per-club series, summary stats,
    and the per-club summary; every structure skips shots missing a metric.
    """
    shots = []
    for row in shot_rows:
        data = row["data"]
        metrics = extract_metrics(data)
        carry = metrics.get("carry_yd")
        shots.append({
            "n": row["shot_number"],
            "club": metrics.get("club"),
            "metrics": metrics,
            "carry": carry,
            "lateral": lateral_yd(carry, metrics.get("azimuth_deg")) if carry is not None else None,
        })

    # per-club slots & summary for this session
    clubs = (
        club_summary([{"data": s["metrics"] | {"club": s["club"]}} for s in shots if s["club"]])
        if any(s["club"] for s in shots) else []
    )
    slots = assign_club_slots(clubs)

    # per-metric stats (whole session)
    series, stats = {}, {}
    for metric in METRIC_META:
        values = [(s["n"], s["metrics"][metric]) for s in shots if metric in s["metrics"]]
        if values:
            series[metric] = {"ns": [n for n, _ in values], "values": [v for _, v in values]}
            nums = [v for _, v in values]
            stats[metric] = {
                "n": len(nums), "mean": sum(nums) / len(nums),
                "min": min(nums), "max": max(nums), "stdev": _stdev(nums),
            }

    # per-metric-per-club trend lines (only for session-level metrics)
    series_by_club = {}
    for metric in ("carry_yd", "ball_speed_mph", "club_speed_mph", "smash",
                   "launch_angle_deg", "spin_rate_rpm"):
        groups = {}
        for s in shots:
            if metric in s["metrics"]:
                groups.setdefault(s["club"], []).append((s["n"], s["metrics"][metric]))
        if not groups:
            continue
        has_clubs = any(c for c in groups)
        series_by_club[metric] = [
            {"club": club, "slot": slots.get(club, 0),
             "ns": [n for n, _ in pairs], "values": [v for _, v in pairs]}
            for club, pairs in groups.items()
        ] if has_clubs else [
            {"club": None, "slot": 0,
             "ns": [n for n, _ in groups[None]], "values": [v for _, v in groups[None]]},
        ]

    points = [
        {"n": s["n"], "carry": s["carry"], "lateral": s["lateral"],
         "club": s["club"], "slot": slots.get(s["club"], 0),
         "ball_speed": s["metrics"].get("ball_speed_mph"),
         "launch": s["metrics"].get("launch_angle_deg"),
         "spin": s["metrics"].get("spin_rate_rpm"), "smash": s["metrics"].get("smash")}
        for s in shots if s["carry"] is not None
    ]
    return {"shots": shots, "clubs": clubs, "slots": slots,
            "series": series, "stats": stats, "series_by_club": series_by_club,
            "points": points}


def fmt(value: float | None, metric: str) -> str:
    """Metric-formatted value, e.g. 168.0 → '168.0 yd'."""
    if value is None:
        return "—"
    label, unit, decimals = METRIC_META[metric]
    text = f"{value:.{decimals}f}"
    return f"{text} {unit}" if unit else text
