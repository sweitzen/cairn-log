"""
cairn-log :: Shared GPX Loading, Elevation Smoothing & Waypoint Utilities
=========================================================================

Single source of truth for GPX track parsing, rolling-average + hysteresis
deadband elevation smoothing, time interpolation, track slicing, and optional
``waypoints.csv`` loading across ``check``, ``excel``, ``units``, and ``maps``.
"""

from __future__ import annotations

import csv
import math
import re
from bisect import bisect_left
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from cairn_log.core.geo import extract_date_str, haversine_m, m_to_ft, m_to_mi

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig


def pretty_route_title(gpx_filename: str) -> str:
    """Derive a readable route title from an OnX, synthesized photo, or generic GPX filename."""
    stem = Path(gpx_filename).stem
    cleaned = re.sub(r"^(?:(?:onx|photo)[-_])?20\d{2}[-_]?\d{2}[-_]?\d{2}[-_]?", "", stem, flags=re.I)
    words = [w for w in re.split(r"[-_]+", cleaned) if w]
    if not words:
        return stem
    if len(words) == 1 and words[0].lower() == "breadcrumb":
        return "Photo Breadcrumb Track"
    if len(words) == 1 and words[0].lower() == "routed":
        return "Photo Routed Track"
    title_words: list[str] = []
    for w in words:
        lw = w.lower()
        if lw in {"th", "np", "nm", "sp"}:
            title_words.append(lw.upper())
        elif lw == "to":
            title_words.append("to")
        else:
            title_words.append(w.capitalize())
    return " ".join(title_words)


def is_breadcrumb_gpx(gpx: dict) -> bool:
    """Return ``True`` if ``gpx`` was synthesized in point-to-point breadcrumb mode."""
    if gpx.get("gpx_source_mode") == "breadcrumb":
        return True
    name_low = str(gpx.get("name") or "").lower()
    desc_low = str(gpx.get("gpx_description") or "").lower()
    return ("mode=breadcrumb" in desc_low) or (name_low.startswith("photo-") and "breadcrumb" in name_low)


def min_dist_to_track_ft(gpx_pts: list[dict], lat: float, lon: float) -> float:
    """Return the shortest spatial distance (in feet) from ``(lat, lon)`` to a GPX track."""
    cos_lat = math.cos(math.radians(lat))
    best_pt = min(
        gpx_pts,
        key=lambda p: (p["lat"] - lat) ** 2 + ((p["lon"] - lon) * cos_lat) ** 2,
    )
    return m_to_ft(haversine_m(lat, lon, best_pt["lat"], best_pt["lon"]))


def load_gpx_file(
    gpx_path: Path,
    cfg: CairnConfig,
    tolerate_errors: bool = False,
) -> dict:
    """Parse one GPX file into sorted trackpoints with cumulative distance, climb/loss, and gap stats."""
    import gpxpy

    local_tz = cfg.trip.tz
    ele_win = cfg.telemetry.ele_smooth_window
    ele_deadband = cfg.telemetry.ele_deadband_ft

    empty_info = {
        "path": gpx_path,
        "name": gpx_path.name,
        "route_title": pretty_route_title(gpx_path.name),
        "gpx_source_mode": "recorded",
        "gpx_description": None,
        "points": [],
        "ts": [],
        "waypoints": [],
        "segments": 0,
        "skipped_no_time": 0,
        "dates_local": [],
        "date_local": None,
        "max_gap_min": 0.0,
        "total_mi": 0.0,
        "start_ele_ft": None,
        "end_ele_ft": None,
        "min_ele_ft": None,
        "max_ele_ft": None,
        "total_gain_ft": 0.0,
        "total_loss_ft": 0.0,
        "start_local": None,
        "end_local": None,
        "error": None,
    }

    try:
        with gpx_path.open("r", encoding="utf-8", errors="replace") as f:
            gpx = gpxpy.parse(f)
    except Exception as exc:
        if tolerate_errors:
            empty_info["error"] = str(exc)
            return empty_info
        raise

    gpx_waypoints: list[dict] = []
    for wpt in gpx.waypoints:
        if wpt.name:
            gpx_waypoints.append(
                {
                    "name": wpt.name.strip(),
                    "lat": wpt.latitude,
                    "lon": wpt.longitude,
                    "ele_ft": m_to_ft(wpt.elevation) if wpt.elevation is not None else None,
                }
            )

    pts: list[dict] = []
    segments = 0
    skipped_no_time = 0
    for track in gpx.tracks:
        for seg in track.segments:
            segments += 1
            for pt in seg.points:
                if pt.time is None:
                    skipped_no_time += 1
                    continue
                dt_utc = (
                    pt.time.astimezone(timezone.utc)
                    if pt.time.tzinfo
                    else pt.time.replace(tzinfo=timezone.utc)
                )
                pts.append(
                    {
                        "time_utc": dt_utc,
                        "ts": dt_utc.timestamp(),
                        "lat": pt.latitude,
                        "lon": pt.longitude,
                        "ele_ft": m_to_ft(pt.elevation) if pt.elevation is not None else None,
                    }
                )

    pts.sort(key=lambda p: p["ts"])

    cum_m = 0.0
    max_gap_sec = 0.0
    dates_seen: set[str] = set()
    for i, pt in enumerate(pts):
        dates_seen.add(pt["time_utc"].astimezone(local_tz).strftime("%Y-%m-%d"))
        if i > 0:
            prev = pts[i - 1]
            cum_m += haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            gap = pt["ts"] - prev["ts"]
            if gap > max_gap_sec:
                max_gap_sec = gap
        pt["cum_mi"] = m_to_mi(cum_m)

    raw_eles = [p["ele_ft"] for p in pts]
    half = ele_win // 2
    smooth_eles: list[float | None] = []
    for i in range(len(pts)):
        lo = max(0, i - half)
        hi = min(len(pts), i + half + 1)
        vals = [e for e in raw_eles[lo:hi] if e is not None]
        smooth_eles.append(sum(vals) / len(vals) if vals else None)

    cum_gain = 0.0
    cum_loss = 0.0
    anchor = next((e for e in smooth_eles if e is not None), None)
    for pt, s_ele in zip(pts, smooth_eles):
        if s_ele is not None and anchor is not None:
            diff = s_ele - anchor
            if diff >= ele_deadband:
                cum_gain += diff
                anchor = s_ele
            elif diff <= -ele_deadband:
                cum_loss += -diff
                anchor = s_ele
        pt["smooth_ele_ft"] = s_ele
        pt["cum_gain_ft"] = cum_gain
        pt["cum_loss_ft"] = cum_loss

    dates_local = sorted(dates_seen)
    if not dates_local:
        fn_date = extract_date_str(gpx_path.name)
        if fn_date:
            dates_local = [fn_date]

    start_ele = next((p["ele_ft"] for p in pts if p["ele_ft"] is not None), None)
    end_ele = next((p["ele_ft"] for p in reversed(pts) if p["ele_ft"] is not None), None)
    all_eles = [p["ele_ft"] for p in pts if p["ele_ft"] is not None]

    meta_blob = " ".join(
        str(x or "")
        for x in (
            getattr(gpx, "description", None),
            getattr(gpx, "keywords", None),
            getattr(gpx, "creator", None),
            gpx_path.name,
        )
    ).lower()
    if "mode=breadcrumb" in meta_blob or "photo-gpx,breadcrumb" in meta_blob or (
        gpx_path.name.lower().startswith("photo-") and "breadcrumb" in gpx_path.name.lower()
    ):
        gpx_source_mode = "breadcrumb"
    elif "mode=routed" in meta_blob or "photo-gpx,routed" in meta_blob or (
        gpx_path.name.lower().startswith("photo-") and "routed" in gpx_path.name.lower()
    ):
        gpx_source_mode = "routed"
    else:
        gpx_source_mode = "recorded"

    return {
        "path": gpx_path,
        "name": gpx_path.name,
        "route_title": pretty_route_title(gpx_path.name),
        "gpx_source_mode": gpx_source_mode,
        "gpx_description": (getattr(gpx, "description", None) or "").strip() or None,
        "points": pts,
        "ts": [p["ts"] for p in pts],
        "waypoints": gpx_waypoints,
        "segments": segments,
        "skipped_no_time": skipped_no_time,
        "dates_local": dates_local,
        "date_local": dates_local[0] if dates_local else None,
        "max_gap_min": max_gap_sec / 60.0,
        "total_mi": pts[-1]["cum_mi"] if pts else 0.0,
        "start_ele_ft": start_ele,
        "end_ele_ft": end_ele,
        "min_ele_ft": min(all_eles) if all_eles else None,
        "max_ele_ft": max(all_eles) if all_eles else None,
        "total_gain_ft": cum_gain,
        "total_loss_ft": cum_loss,
        "start_local": pts[0]["time_utc"].astimezone(local_tz) if pts else None,
        "end_local": pts[-1]["time_utc"].astimezone(local_tz) if pts else None,
        "error": None,
    }


def interpolate_gpx(gpx: dict, target_ts: float) -> dict:
    """Interpolate trail position, mileage, elevation, and climb/loss at ``target_ts``."""
    pts = gpx["points"]
    ts_list = gpx["ts"]

    if target_ts <= ts_list[0]:
        p = pts[0]
        return {
            "phase": "PRE" if target_ts < ts_list[0] else "TRAIL",
            "lat": p["lat"],
            "lon": p["lon"],
            "ele_ft": p["ele_ft"],
            "cum_mi": 0.0,
            "cum_gain_ft": 0.0,
            "cum_loss_ft": 0.0,
            "nearest_gap_sec": abs(target_ts - p["ts"]),
        }
    if target_ts >= ts_list[-1]:
        p = pts[-1]
        return {
            "phase": "POST" if target_ts > ts_list[-1] else "TRAIL",
            "lat": p["lat"],
            "lon": p["lon"],
            "ele_ft": p["ele_ft"],
            "cum_mi": p["cum_mi"],
            "cum_gain_ft": p["cum_gain_ft"],
            "cum_loss_ft": p["cum_loss_ft"],
            "nearest_gap_sec": abs(target_ts - p["ts"]),
        }

    idx = bisect_left(ts_list, target_ts)
    p1, p2 = pts[idx - 1], pts[idx]
    span = p2["ts"] - p1["ts"]
    frac = (target_ts - p1["ts"]) / span if span > 0 else 0.0

    ele = None
    if p1["ele_ft"] is not None and p2["ele_ft"] is not None:
        ele = p1["ele_ft"] + frac * (p2["ele_ft"] - p1["ele_ft"])

    return {
        "phase": "TRAIL",
        "lat": p1["lat"] + frac * (p2["lat"] - p1["lat"]),
        "lon": p1["lon"] + frac * (p2["lon"] - p1["lon"]),
        "ele_ft": ele,
        "cum_mi": p1["cum_mi"] + frac * (p2["cum_mi"] - p1["cum_mi"]),
        "cum_gain_ft": p1["cum_gain_ft"] + frac * (p2["cum_gain_ft"] - p1["cum_gain_ft"]),
        "cum_loss_ft": p1["cum_loss_ft"] + frac * (p2["cum_loss_ft"] - p1["cum_loss_ft"]),
        "nearest_gap_sec": min(target_ts - p1["ts"], p2["ts"] - target_ts),
    }


def interpolate_gpx_strict(gpx: dict, target_ts: float) -> dict | None:
    """Linearly interpolate a GPX track only when ``target_ts`` lies inside ``[t0, t1]``."""
    ts_list = gpx["ts"]
    if not ts_list or target_ts < ts_list[0] or target_ts > ts_list[-1]:
        return None
    return interpolate_gpx(gpx, target_ts)


def slice_gpx_points_for_unit(gpx: dict, unit: dict) -> list[dict]:
    """Return GPX trackpoints strictly spanning ``unit`` with interpolated endpoints."""
    if unit.get("is_offsite") or unit.get("is_stationary"):
        return []

    pts = gpx["points"]
    if not pts:
        return []

    t0 = max(pts[0]["ts"], unit["ts_start"])
    t1 = min(pts[-1]["ts"], unit["ts_end"])
    if t1 <= t0:
        return []

    start_interp = interpolate_gpx(gpx, t0)
    end_interp = interpolate_gpx(gpx, t1)

    sliced: list[dict] = [
        {
            "ts": t0,
            "time_utc": datetime.fromtimestamp(t0, tz=timezone.utc),
            "lat": start_interp["lat"],
            "lon": start_interp["lon"],
            "ele_ft": start_interp["ele_ft"],
            "cum_mi": start_interp["cum_mi"],
        }
    ]
    for p in pts:
        if t0 < p["ts"] < t1:
            sliced.append(p)
    sliced.append(
        {
            "ts": t1,
            "time_utc": datetime.fromtimestamp(t1, tz=timezone.utc),
            "lat": end_interp["lat"],
            "lon": end_interp["lon"],
            "ele_ft": end_interp["ele_ft"],
            "cum_mi": end_interp["cum_mi"],
        }
    )
    return sliced


def load_optional_waypoints(csv_path: Path | None) -> list[dict]:
    """Load optional named waypoints from a CSV file (``Latitude,Longitude,Waypoint_Name``)."""
    if csv_path is None or not csv_path.exists():
        return []

    waypoints: list[dict] = []
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                lat = float(row.get("Latitude") or row.get("lat") or "")
                lon = float(row.get("Longitude") or row.get("lon") or "")
                name = (row.get("Waypoint_Name") or row.get("Name") or "").strip()
                if name:
                    waypoints.append({"name": name, "lat": lat, "lon": lon})
            except ValueError:
                continue
    return waypoints


def nearest_waypoint(lat: float | None, lon: float | None, waypoints: list[dict]) -> tuple[str, float] | None:
    """Return ``(waypoint_name, distance_mi)`` for the closest named waypoint, if any."""
    if lat is None or lon is None or not waypoints:
        return None
    best_name = None
    best_m = float("inf")
    for w in waypoints:
        d = haversine_m(lat, lon, w["lat"], w["lon"])
        if d < best_m:
            best_m = d
            best_name = w["name"]
    return (best_name, m_to_mi(best_m)) if best_name else None
