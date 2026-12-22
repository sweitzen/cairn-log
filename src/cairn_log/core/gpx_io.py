"""
cairn-log :: Shared GPX Loading, Multi-Source Resolution & Waypoint Utilities
=============================================================================

Single source of truth for GPX track parsing, multi-source priority resolution
and gap splicing (``garmin_fenix`` -> ``onx`` -> ``gps_logger`` -> ``timeline``
-> ``routed``), rolling-average + hysteresis deadband elevation smoothing, time
interpolation, track slicing, and optional ``waypoints.csv`` loading across
``check``, ``excel``, ``units``, ``weather``, ``biometrics``, and ``maps``.
"""

from __future__ import annotations

import csv
import math
import re
from bisect import bisect_left
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

from cairn_log.core.geo import extract_date_str, haversine_m, m_to_ft, m_to_mi

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig


def pretty_route_title(gpx_filename: str) -> str:
    """Derive a readable route title from an OnX, Fenix, GPS Logger, synthesized photo, or generic GPX filename."""
    stem = Path(gpx_filename).stem
    cleaned = re.sub(
        r"^(?:(?:onx|photo|fenix|garmin|gpslogger|synth)[-_])?20\d{2}[-_]?\d{2}[-_]?\d{2}[-_]?",
        "",
        stem,
        flags=re.I,
    )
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


def detect_gpx_source_tag(gpx_path: Path, gpx: object | None = None) -> tuple[str, str]:
    """Classify a GPX file into ``(gpx_source_tag, gpx_source_mode)``."""
    name_low = gpx_path.name.lower()
    desc_low = str(getattr(gpx, "description", None) or "").lower()
    kw_low = str(getattr(gpx, "keywords", None) or "").lower()
    creator_low = str(getattr(gpx, "creator", None) or "").lower()
    meta_blob = " ".join((desc_low, kw_low, creator_low, name_low))

    if "mode=breadcrumb" in meta_blob or "photo-gpx,breadcrumb" in meta_blob or (
        name_low.startswith("photo-") and "breadcrumb" in name_low
    ):
        source_mode = "breadcrumb"
    elif "mode=routed" in meta_blob or "photo-gpx,routed" in meta_blob or (
        name_low.startswith("photo-") and "routed" in name_low
    ):
        source_mode = "routed"
    else:
        source_mode = "recorded"

    if (
        name_low.startswith(("fenix-", "fenix_", "garmin-", "garmin_"))
        or "garmin" in creator_low
        or "fenix" in creator_low
        or "garmin_fenix" in kw_low
    ):
        source_tag = "garmin_fenix"
    elif name_low.startswith(("onx-", "onx_")) or "onx" in creator_low:
        source_tag = "onx"
    elif (
        name_low.startswith(("gpslogger-", "gpslogger_", "gps_logger-"))
        or "gpslogger" in creator_low
        or "gps logger" in creator_low
    ):
        source_tag = "gps_logger"
    elif (
        name_low.startswith(("timeline-", "synth-timeline-"))
        or ("timeline" in meta_blob and source_mode != "recorded")
        or ("timeline_pts=" in desc_low and "timeline_pts=0" not in desc_low and source_mode == "breadcrumb")
    ):
        source_tag = "timeline"
    elif source_mode == "routed":
        source_tag = "routed"
    elif source_mode == "breadcrumb":
        source_tag = "breadcrumb"
    else:
        source_tag = "recorded"

    return source_tag, source_mode


def gpx_source_rank(source_tag: str, priority: Sequence[str]) -> tuple[int, str]:
    """Return a sort key ranking ``source_tag`` according to ``gpx.source_priority``."""
    low = source_tag.strip().lower()
    prio_list = [p.strip().lower() for p in priority]
    if low in prio_list:
        return (prio_list.index(low), low)
    if low == "recorded":
        for idx, p in enumerate(prio_list):
            if p in ("timeline", "routed", "breadcrumb"):
                return (idx, low)
    return (len(prio_list), low)


def format_gpx_provenance(gpx: dict) -> str:
    """Format a compact provenance label such as ``92% garmin_fenix + 8% onx``."""
    prov = gpx.get("source_provenance")
    if not isinstance(prov, dict) or not prov:
        return str(gpx.get("gpx_source_tag") or "recorded")
    ordered = sorted(prov.items(), key=lambda kv: (-kv[1], kv[0]))
    if len(ordered) == 1:
        return ordered[0][0]
    return " + ".join(f"{int(round(frac * 100))}% {src}" for src, frac in ordered if frac > 0)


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


def _compute_track_stats(
    pts: list[dict],
    local_tz,
    ele_win: int,
    ele_deadband: float,
    fallback_filename: str,
) -> dict:
    """Sort ``pts`` chronologically and compute cumulative distance, smoothed elevation, gain/loss, and gaps."""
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
        fn_date = extract_date_str(fallback_filename)
        if fn_date:
            dates_local = [fn_date]

    start_ele = next((p["ele_ft"] for p in pts if p["ele_ft"] is not None), None)
    end_ele = next((p["ele_ft"] for p in reversed(pts) if p["ele_ft"] is not None), None)
    all_eles = [p["ele_ft"] for p in pts if p["ele_ft"] is not None]

    return {
        "points": pts,
        "ts": [p["ts"] for p in pts],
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
    }


def load_gpx_file(
    gpx_path: Path,
    cfg: CairnConfig,
    tolerate_errors: bool = False,
) -> dict:
    """Parse one GPX file into sorted trackpoints with cumulative distance, climb/loss, source tag, and gap stats."""
    import gpxpy

    local_tz = cfg.trip.tz
    ele_win = cfg.telemetry.ele_smooth_window
    ele_deadband = cfg.telemetry.ele_deadband_ft

    empty_info = {
        "path": gpx_path,
        "name": gpx_path.name,
        "route_title": pretty_route_title(gpx_path.name),
        "gpx_source_mode": "recorded",
        "gpx_source_tag": "recorded",
        "source_provenance": {"recorded": 1.0},
        "merged_files": [gpx_path.name],
        "spliced_sources": [],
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

    source_tag, source_mode = detect_gpx_source_tag(gpx_path, gpx)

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
                        "source_tag": source_tag,
                    }
                )

    stats = _compute_track_stats(pts, local_tz, ele_win, ele_deadband, gpx_path.name)
    return {
        "path": gpx_path,
        "name": gpx_path.name,
        "route_title": pretty_route_title(gpx_path.name),
        "gpx_source_mode": source_mode,
        "gpx_source_tag": source_tag,
        "source_provenance": {source_tag: 1.0},
        "merged_files": [gpx_path.name],
        "spliced_sources": [],
        "gpx_description": (getattr(gpx, "description", None) or "").strip() or None,
        "waypoints": gpx_waypoints,
        "segments": segments,
        "skipped_no_time": skipped_no_time,
        "error": None,
        **stats,
    }


def _find_splice_windows(primary_pts: list[dict], gap_sec: float) -> list[tuple[float, float]]:
    """Return ``(win_start_ts, win_end_ts)`` intervals representing leading, internal, and trailing gaps."""
    if not primary_pts:
        return [(-float("inf"), float("inf"))]
    windows: list[tuple[float, float]] = [
        (-float("inf"), primary_pts[0]["ts"] - 1.0),
    ]
    for prev, curr in zip(primary_pts, primary_pts[1:]):
        if (curr["ts"] - prev["ts"]) >= gap_sec:
            windows.append((prev["ts"] + 1.0, curr["ts"] - 1.0))
    windows.append((primary_pts[-1]["ts"] + 1.0, float("inf")))
    return windows


def resolve_day_gpx_tracks(tracks: Sequence[dict], cfg: CairnConfig) -> list[dict]:
    """Resolve competing same-day GPX tracks via ``cfg.gpx.source_priority`` and optional gap splicing."""
    valid = [t for t in tracks if not t.get("error") and t.get("date_local")]
    if not valid:
        return []

    by_date: dict[str, list[dict]] = {}
    for trk in valid:
        by_date.setdefault(trk["date_local"], []).append(trk)

    prio = cfg.gpx.source_priority
    do_splice = cfg.gpx.splice_gaps
    gap_sec = cfg.gpx.gap_splice_min * 60.0
    local_tz = cfg.trip.tz
    ele_win = cfg.telemetry.ele_smooth_window
    ele_deadband = cfg.telemetry.ele_deadband_ft

    resolved_days: list[dict] = []
    for d_key in sorted(by_date.keys()):
        candidates = sorted(
            by_date[d_key],
            key=lambda t: (
                gpx_source_rank(t.get("gpx_source_tag") or "recorded", prio),
                -len(t.get("points") or []),
                str(t.get("name") or ""),
            ),
        )
        primary = candidates[0]
        if len(candidates) == 1 or not do_splice:
            resolved_days.append(primary)
            continue

        combined_pts: list[dict] = [dict(p) for p in primary["points"]]
        merged_files = list(primary.get("merged_files") or [primary["name"]])
        spliced_sources: list[str] = []
        seen_wpt_names = {w["name"] for w in primary.get("waypoints") or []}
        combined_wpts = list(primary.get("waypoints") or [])

        for fallback in candidates[1:]:
            fb_pts = fallback.get("points") or []
            if not fb_pts:
                continue
            windows = _find_splice_windows(combined_pts, gap_sec)
            added_from_fb: list[dict] = []

            for w_lo, w_hi in windows:
                seg_pts = [p for p in fb_pts if w_lo <= p["ts"] <= w_hi]
                if not seg_pts:
                    continue
                if math.isinf(w_lo):
                    if combined_pts and (combined_pts[0]["ts"] - seg_pts[0]["ts"]) < gap_sec:
                        continue
                elif math.isinf(w_hi):
                    if combined_pts and (seg_pts[-1]["ts"] - combined_pts[-1]["ts"]) < gap_sec:
                        continue
                for sp in seg_pts:
                    added_from_fb.append(dict(sp))

            if added_from_fb:
                combined_pts.extend(added_from_fb)
                combined_pts.sort(key=lambda p: p["ts"])
                fb_name = fallback["name"]
                if fb_name not in merged_files:
                    merged_files.append(fb_name)
                fb_tag = str(fallback.get("gpx_source_tag") or "recorded")
                if fb_tag not in spliced_sources:
                    spliced_sources.append(fb_tag)
                for w in fallback.get("waypoints") or []:
                    if w["name"] not in seen_wpt_names:
                        seen_wpt_names.add(w["name"])
                        combined_wpts.append(w)

        if not spliced_sources:
            resolved_days.append(primary)
            continue

        stats = _compute_track_stats(combined_pts, local_tz, ele_win, ele_deadband, primary["name"])
        src_counts = Counter(p.get("source_tag") or primary.get("gpx_source_tag") or "recorded" for p in stats["points"])
        tot_pts = max(1, len(stats["points"]))
        provenance = {src: cnt / tot_pts for src, cnt in src_counts.items()}

        merged_track = dict(primary)
        merged_track.update(stats)
        merged_track["waypoints"] = combined_wpts
        merged_track["source_provenance"] = provenance
        merged_track["merged_files"] = merged_files
        merged_track["spliced_sources"] = spliced_sources
        resolved_days.append(merged_track)

    return resolved_days


def load_gpx_dir_resolved(
    gpx_dir: Path,
    cfg: CairnConfig,
    tolerate_errors: bool = False,
) -> list[dict]:
    """Load all ``*.gpx`` files in ``gpx_dir`` and resolve same-day tracks by priority & gap splicing."""
    if not gpx_dir.is_dir():
        return []
    raw_tracks = [load_gpx_file(gf, cfg, tolerate_errors=tolerate_errors) for gf in sorted(gpx_dir.glob("*.gpx"))]
    return resolve_day_gpx_tracks(raw_tracks, cfg)


def interpolate_gpx(gpx: dict, target_ts: float) -> dict:
    """Interpolate trail position, mileage, elevation, and climb/loss at ``target_ts``."""
    pts = gpx["points"]
    ts_list = gpx["ts"]

    if target_ts <= ts_list[0]:
        p = pts[0]
        return {
            "phase": "PRE",
            "lat": p["lat"],
            "lon": p["lon"],
            "ele_ft": p["ele_ft"],
            "cum_mi": 0.0,
            "cum_gain_ft": 0.0,
            "cum_loss_ft": 0.0,
        }
    if target_ts >= ts_list[-1]:
        p = pts[-1]
        return {
            "phase": "POST",
            "lat": p["lat"],
            "lon": p["lon"],
            "ele_ft": p["ele_ft"],
            "cum_mi": p["cum_mi"],
            "cum_gain_ft": p["cum_gain_ft"],
            "cum_loss_ft": p["cum_loss_ft"],
        }

    idx = bisect_left(ts_list, target_ts)
    p0, p1 = pts[idx - 1], pts[idx]
    span = p1["ts"] - p0["ts"]
    frac = (target_ts - p0["ts"]) / span if span > 0 else 0.0

    ele = None
    if p0["ele_ft"] is not None and p1["ele_ft"] is not None:
        ele = p0["ele_ft"] + frac * (p1["ele_ft"] - p0["ele_ft"])
    elif p0["ele_ft"] is not None:
        ele = p0["ele_ft"]
    elif p1["ele_ft"] is not None:
        ele = p1["ele_ft"]

    return {
        "phase": "TRAIL",
        "lat": p0["lat"] + frac * (p1["lat"] - p0["lat"]),
        "lon": p0["lon"] + frac * (p1["lon"] - p0["lon"]),
        "ele_ft": ele,
        "cum_mi": p0["cum_mi"] + frac * (p1["cum_mi"] - p0["cum_mi"]),
        "cum_gain_ft": p0["cum_gain_ft"] + frac * (p1["cum_gain_ft"] - p0["cum_gain_ft"]),
        "cum_loss_ft": p0["cum_loss_ft"] + frac * (p1["cum_loss_ft"] - p0["cum_loss_ft"]),
    }


def interpolate_gpx_strict(gpx: dict, target_ts: float) -> dict | None:
    """Linearly interpolate GPX position & elevation ONLY when ``target_ts`` lies inside the track window."""
    if not gpx["ts"] or target_ts < gpx["ts"][0] or target_ts > gpx["ts"][-1]:
        return None
    return interpolate_gpx(gpx, target_ts)


def slice_gpx_points_for_unit(gpx: dict, unit: dict) -> list[dict]:
    """Return GPX polyline points spanning a story unit's exact ``[t0, t1]`` window."""
    pts = gpx["points"]
    if not pts:
        return []

    t0 = max(unit["items"][0]["ts"], pts[0]["ts"])
    t1 = min(unit["items"][-1]["ts"], pts[-1]["ts"])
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
