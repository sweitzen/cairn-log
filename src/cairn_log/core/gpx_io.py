"""
cairn-log :: Unified GPX Track Loader, Priority Splicer & Kinematic Enricher
============================================================================

Provides a single canonical GPX 1.1 pipeline shared across ``check``, ``excel``,
``weather``, ``biometrics``, ``energy``, ``units``, ``maps``, and ``journal``:
  - Classifies track sources (``garmin_watch``, ``onx``, ``custom``,
    ``photo_routed``, ``photo_breadcrumb``) and splices temporal dropouts from
    lower-priority backup tracks.
  - Computes smoothed elevation, 2D and 3D distance, moving vs. stopped time,
    rolling grade, and cumulative ascent/descent in one pass.
  - Interpolates photo timestamps onto tracks while recording ``nearest_gap_sec``.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
import csv
from datetime import datetime, timezone
import math
from pathlib import Path
import statistics
import re
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.domain.geo import FT_PER_M, extract_date_str, haversine_ft, haversine_m, m_to_ft, m_to_mi

ACRONYM_TOKENS: frozenset[str] = frozenset({
    "TH", "NP", "NM", "SP", "NF", "BLM", "NWR", "NHS", "NRA", "US", "AZ", "UT", "CO", "CA",
    "TX", "NM", "NV", "OR", "WA", "MT", "WY", "ID", "NE", "NW", "SE", "SW", "NNE", "NNW",
    "SSE", "SSW", "ENE", "ESE", "WNW", "WSW", "II", "III", "IV",
})
LOWERCASE_CONNECTORS: frozenset[str] = frozenset({"to", "via", "and", "of", "the", "at", "in", "on", "by"})
PREFIX_STRIP_RE = re.compile(r"^(?:onx|garmin|synth|photo)[-_]+", re.IGNORECASE)
DATE_STRIP_RE = re.compile(r"^(?:20\d{2}[-_]?\d{2}[-_]?\d{2})[-_]*")
MODE_SUFFIX_RE = re.compile(r"[-_]+(?:routed|breadcrumb)$", re.IGNORECASE)


def pretty_route_title(filename_or_title: str) -> str:
    """Convert a GPX filename or stem into a clean human-readable route title."""
    stem = Path(filename_or_title).stem if filename_or_title.lower().endswith(".gpx") else filename_or_title
    cleaned = PREFIX_STRIP_RE.sub("", stem.strip())
    cleaned = DATE_STRIP_RE.sub("", cleaned)
    # Strip optional HHMM time prefix on multi-activity Garmin exports
    cleaned = re.sub(r"^\d{4}[-_]+", "", cleaned)
    cleaned = MODE_SUFFIX_RE.sub("", cleaned)
    tokens = [tok for tok in re.split(r"[-_\s]+", cleaned) if tok]
    if not tokens:
        return "Route Track"

    words: list[str] = []
    for idx, tok in enumerate(tokens):
        up = tok.upper()
        low = tok.lower()
        if up in ACRONYM_TOKENS:
            words.append(up)
        elif idx > 0 and low in LOWERCASE_CONNECTORS:
            words.append(low)
        else:
            words.append(tok.capitalize())
    return " ".join(words)


def classify_gpx_source_tag(path: Path, gpx_obj: Any = None) -> str:
    """Classify a GPX file (with optional parsed ``gpx_obj``) into a ``gpx.source_priority`` source tag."""
    low_name = path.name.lower()
    creator = str(getattr(gpx_obj, "creator", "") or "").lower() if gpx_obj is not None else ""
    keywords = str(getattr(gpx_obj, "keywords", "") or "").lower() if gpx_obj is not None else ""
    desc = str(getattr(gpx_obj, "description", "") or "").lower() if gpx_obj is not None else ""

    if gpx_obj is None and path.is_file() and not low_name.startswith(("garmin-", "onx-")):
        try:
            with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
                head_xml = handle.read(1024).lower()
            creator = head_xml
            desc = head_xml
        except OSError:
            pass

    if low_name.startswith("garmin-") or "garmin" in creator:
        return "garmin_watch"
    if low_name.startswith("onx-") or "onx" in creator:
        return "onx"
    if (
        low_name.startswith(("photo-", "synth-"))
        or "photo-gpx" in keywords
        or "cairn-log gpx synthesizer" in creator
    ):
        if (
            "breadcrumb" in low_name
            or "breadcrumb" in creator
            or "mode=breadcrumb" in desc
            or "breadcrumb" in keywords
        ):
            return "photo_breadcrumb"
        return "photo_routed"
    return "custom"


def is_breadcrumb_gpx(gpx_dict: dict[str, Any]) -> bool:
    """Return ``True`` if ``gpx_dict`` represents an unrouted point-to-point breadcrumb track."""
    return bool(gpx_dict.get("is_breadcrumb")) or gpx_dict.get("gpx_source_tag") == "photo_breadcrumb"


def format_gpx_provenance(gpx_dict: dict[str, Any]) -> str:
    """Format single-source or spliced multi-source GPX provenance for reports and manifests."""
    primary = str(gpx_dict.get("gpx_source_tag") or "custom")
    spliced = gpx_dict.get("spliced_sources") or []
    prov = gpx_dict.get("source_provenance") or {}
    if not spliced or len(prov) <= 1:
        return primary
    parts = [f"{src} {frac * 100.0:.0f}%" for src, frac in prov.items()]
    return f"{primary} (multi-source spliced: {', '.join(parts)})"


def ensure_kinematic_points(raw_pts: list[dict[str, Any]], cfg: CairnConfig) -> list[dict[str, Any]]:
    """Ensure chronological trackpoints carry ``smooth_ele_ft``, ``step_dist_m``, ``step_dt_sec``, and ``speed_mph``."""
    pts = [dict(p) for p in raw_pts]
    if not pts:
        return []
    pts.sort(key=lambda p: float(p["ts"]))
    half = max(1, cfg.telemetry.ele_smooth_window) // 2
    raw_eles = [p.get("smooth_ele_ft", p.get("ele_ft")) for p in pts]
    for idx, pt in enumerate(pts):
        if pt.get("smooth_ele_ft") is None:
            vals = [float(e) for e in raw_eles[max(0, idx - half) : min(len(pts), idx + half + 1)] if e is not None]
            pt["smooth_ele_ft"] = (sum(vals) / len(vals)) if vals else None
        if idx == 0:
            pt.setdefault("step_dist_m", 0.0)
            pt.setdefault("step_dt_sec", 0.0)
            pt.setdefault("speed_mph", 0.0)
        else:
            prev = pts[idx - 1]
            if "step_dist_m" not in pt:
                pt["step_dist_m"] = haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            if "step_dt_sec" not in pt:
                pt["step_dt_sec"] = max(0.0, float(pt["ts"]) - float(prev["ts"]))
            if "speed_mph" not in pt:
                dt_s = float(pt["step_dt_sec"])
                pt["speed_mph"] = (m_to_mi(float(pt["step_dist_m"])) / (dt_s / 3600.0)) if dt_s > 0.0 else 0.0
    return pts


def _enrich_kinematics(
    raw_pts: list[dict[str, Any]],
    *,
    path: Path,
    route_title: str,
    primary_source_tag: str,
    spliced_sources: list[str],
    waypoints: list[dict[str, Any]],
    cfg: CairnConfig,
) -> dict[str, Any]:
    """Compute smoothed elevations, 2D/3D distances, speeds, grades, and summary totals."""
    local_tz = cfg.trip.tz
    moving_min_mph = cfg.telemetry.moving_speed_min_mph

    raw_pts.sort(key=lambda p: p["ts"])
    deduped_in: list[dict[str, Any]] = []
    for pt in raw_pts:
        if deduped_in and pt["ts"] <= deduped_in[-1]["ts"]:
            continue
        deduped_in.append(pt)

    deduped = ensure_kinematic_points(deduped_in, cfg)
    for pt in deduped:
        pt["time_local"] = pt["time_utc"].astimezone(local_tz)

    cum_m = 0.0
    cum_3d_m = 0.0
    cum_gain_ft = 0.0
    cum_loss_ft = 0.0
    moving_sec = 0.0
    moving_m = 0.0
    max_speed_mph = 0.0
    max_gap_sec = 0.0
    source_counts: dict[str, int] = defaultdict(int)

    for idx, pt in enumerate(deduped):
        src_t = str(pt.get("source_tag") or primary_source_tag)
        pt["source_tag"] = src_t
        source_counts[src_t] += 1

        if idx == 0:
            pt["step_dist_m"] = 0.0
            pt["step_dist_3d_m"] = 0.0
            pt["step_dt_sec"] = 0.0
            pt["speed_mph"] = 0.0
            pt["grade_pct"] = 0.0
            pt["is_moving"] = False
        else:
            prev = deduped[idx - 1]
            d_2d = haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            dt_s = max(0.0, pt["ts"] - prev["ts"])
            max_gap_sec = max(max_gap_sec, dt_s)

            e0_ft = prev.get("smooth_ele_ft")
            e1_ft = pt.get("smooth_ele_ft")
            de_ft = (e1_ft - e0_ft) if (e0_ft is not None and e1_ft is not None) else 0.0
            de_m = de_ft / FT_PER_M
            d_3d = math.hypot(d_2d, de_m)

            cum_m += d_2d
            cum_3d_m += d_3d
            if de_ft > 0.0:
                cum_gain_ft += de_ft
            elif de_ft < 0.0:
                cum_loss_ft += abs(de_ft)

            spd_mph = (m_to_mi(d_2d) / (dt_s / 3600.0)) if dt_s > 0.0 else 0.0
            is_mov = spd_mph >= moving_min_mph and dt_s <= 600.0
            if is_mov:
                moving_sec += dt_s
                moving_m += d_2d
                if spd_mph < 120.0:
                    max_speed_mph = max(max_speed_mph, spd_mph)

            grade_pct = ((de_m / d_2d) * 100.0) if d_2d >= 2.0 else 0.0
            pt["step_dist_m"] = d_2d
            pt["step_dist_3d_m"] = d_3d
            pt["step_dt_sec"] = dt_s
            pt["speed_mph"] = spd_mph
            pt["grade_pct"] = max(-85.0, min(85.0, grade_pct))
            pt["is_moving"] = is_mov

        pt["cum_m"] = cum_m
        pt["cum_3d_m"] = cum_3d_m
        pt["cum_mi"] = m_to_mi(cum_m)
        pt["cum_3d_mi"] = m_to_mi(cum_3d_m)
        pt["cum_gain_ft"] = cum_gain_ft
        pt["cum_loss_ft"] = cum_loss_ft

    n_total = max(1, len(deduped))
    provenance = {src: cnt / n_total for src, cnt in source_counts.items()}

    start_utc = deduped[0]["time_utc"]
    end_utc = deduped[-1]["time_utc"]
    start_local = deduped[0]["time_local"]
    end_local = deduped[-1]["time_local"]
    elapsed_sec = max(0.0, (end_utc - start_utc).total_seconds())
    stopped_sec = max(0.0, elapsed_sec - moving_sec)
    total_mi = m_to_mi(cum_m)
    total_3d_mi = m_to_mi(cum_3d_m)

    valid_eles = [p["smooth_ele_ft"] for p in deduped if p["smooth_ele_ft"] is not None]
    start_ele_ft = valid_eles[0] if valid_eles else 0.0
    end_ele_ft = valid_eles[-1] if valid_eles else 0.0
    min_ele_ft = min(valid_eles) if valid_eles else 0.0
    max_ele_ft = max(valid_eles) if valid_eles else 0.0

    fn_date = extract_date_str(path.name)
    date_local = fn_date or start_local.strftime("%Y-%m-%d")

    return {
        "path": path,
        "filename": path.name,
        "date_local": date_local,
        "route_title": route_title,
        "gpx_source_tag": primary_source_tag,
        "is_breadcrumb": primary_source_tag == "photo_breadcrumb",
        "spliced_sources": spliced_sources,
        "source_provenance": provenance,
        "max_gap_min": max_gap_sec / 60.0,
        "points": deduped,
        "ts_index": [p["ts"] for p in deduped],
        "waypoints": waypoints,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "start_local": start_local,
        "end_local": end_local,
        "elapsed_sec": elapsed_sec,
        "moving_sec": moving_sec,
        "stopped_sec": stopped_sec,
        "total_m": cum_m,
        "total_3d_m": cum_3d_m,
        "total_mi": total_mi,
        "total_3d_mi": total_3d_mi,
        "start_ele_ft": start_ele_ft,
        "end_ele_ft": end_ele_ft,
        "min_ele_ft": min_ele_ft,
        "max_ele_ft": max_ele_ft,
        "total_gain_ft": cum_gain_ft,
        "total_loss_ft": cum_loss_ft,
        "avg_speed_mph": (total_mi / (elapsed_sec / 3600.0)) if elapsed_sec > 0.0 else 0.0,
        "avg_moving_speed_mph": (m_to_mi(moving_m) / (moving_sec / 3600.0)) if moving_sec > 0.0 else 0.0,
        "max_speed_mph": max_speed_mph,
    }


def load_gpx_file(path: Path, cfg: CairnConfig) -> dict[str, Any]:
    """Parse a single GPX 1.1 file and return a kinematically enriched track dictionary."""
    import gpxpy

    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        gpx_obj = gpxpy.parse(handle)

    src_tag = classify_gpx_source_tag(path, gpx_obj)
    raw_pts: list[dict[str, Any]] = []
    seg_counter = 0
    first_trk_name: str | None = None

    for trk in gpx_obj.tracks:
        if not first_trk_name and getattr(trk, "name", None):
            first_trk_name = str(trk.name).strip()
        for seg in trk.segments:
            seg_counter += 1
            for pt in seg.points:
                if pt.time is None:
                    continue
                t_utc = (
                    pt.time.astimezone(timezone.utc)
                    if pt.time.tzinfo is not None
                    else pt.time.replace(tzinfo=timezone.utc)
                )
                ele_m = float(pt.elevation) if pt.elevation is not None else None
                raw_pts.append(
                    {
                        "lat": float(pt.latitude),
                        "lon": float(pt.longitude),
                        "ele_m": ele_m,
                        "ele_ft": m_to_ft(ele_m) if ele_m is not None else None,
                        "time_utc": t_utc,
                        "ts": t_utc.timestamp(),
                        "seg_index": seg_counter,
                        "source_tag": src_tag,
                    }
                )

    if not raw_pts:
        raise ValueError(f"GPX file '{path.name}' contains zero timestamped trackpoints.")

    waypoints: list[dict[str, Any]] = []
    for wpt in getattr(gpx_obj, "waypoints", []) or []:
        w_name = str(getattr(wpt, "name", "") or "").strip()
        if w_name and not w_name.lower().startswith("stop "):
            w_ele_m = float(wpt.elevation) if getattr(wpt, "elevation", None) is not None else None
            waypoints.append(
                {
                    "name": w_name,
                    "lat": float(wpt.latitude),
                    "lon": float(wpt.longitude),
                    "ele_ft": m_to_ft(w_ele_m) if w_ele_m is not None else None,
                    "description": str(getattr(wpt, "description", "") or "").strip(),
                    "source": path.name,
                }
            )

    pretty_from_file = pretty_route_title(path.name)
    if first_trk_name and not re.search(r"(?:photo (?:routed|breadcrumb) track|synthesized route)", first_trk_name, re.IGNORECASE):
        if first_trk_name.lower().endswith(".gpx") or "-" in first_trk_name or "_" in first_trk_name:
            route_title = pretty_route_title(first_trk_name)
        else:
            route_title = first_trk_name
    else:
        route_title = pretty_from_file

    return _enrich_kinematics(
        raw_pts,
        path=path,
        route_title=route_title,
        primary_source_tag=src_tag,
        spliced_sources=[],
        waypoints=waypoints,
        cfg=cfg,
    )


def _rank_source(tag: str, priority: tuple[str, ...]) -> int:
    """Return integer priority rank for ``tag`` (smaller is higher priority)."""
    if tag in priority:
        return priority.index(tag)
    return len(priority) + 1


def load_gpx_dir_resolved(gpx_dir: Path, cfg: CairnConfig) -> list[dict[str, Any]]:
    """Load all daily GPX files in ``gpx_dir``, resolving source priority and splicing temporal gaps."""
    if not gpx_dir.is_dir():
        return []

    by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for gf in sorted(gpx_dir.glob("*.gpx")):
        if gf.name.lower().endswith("_annotated.gpx") or gf.name.lower() == "trip_annotated.gpx":
            continue
        try:
            parsed = load_gpx_file(gf, cfg)
            by_date[parsed["date_local"]].append(parsed)
        except (OSError, ValueError):
            continue

    resolved_days: list[dict[str, Any]] = []
    prio = cfg.gpx.source_priority
    min_gap_s = cfg.gpx.min_gap_to_splice_sec
    buf_s = cfg.gpx.splice_buffer_sec

    for date_str in sorted(by_date.keys()):
        candidates = sorted(
            by_date[date_str],
            key=lambda g: (_rank_source(g["gpx_source_tag"], prio), -len(g["points"]), g["filename"]),
        )
        primary = candidates[0]
        if len(candidates) == 1 or not cfg.gpx.splice_gaps:
            resolved_days.append(primary)
            continue

        merged_pts = [dict(p) for p in primary["points"]]
        spliced_tags: list[str] = []
        merged_wpts = list(primary["waypoints"])
        seen_wpt_names = {w["name"].lower() for w in merged_wpts}

        for backup in candidates[1:]:
            b_tag = backup["gpx_source_tag"]
            if b_tag == "photo_breadcrumb" and primary["gpx_source_tag"] in ("garmin_watch", "onx"):
                continue

            for w in backup["waypoints"]:
                if w["name"].lower() not in seen_wpt_names:
                    merged_wpts.append(w)
                    seen_wpt_names.add(w["name"].lower())

            merged_pts.sort(key=lambda p: p["ts"])
            added_from_backup = False
            b_pts = backup["points"]

            # Leading pre-start gap
            if (merged_pts[0]["ts"] - b_pts[0]["ts"]) >= min_gap_s:
                cutoff = merged_pts[0]["ts"] - buf_s
                lead = [dict(bp) for bp in b_pts if bp["ts"] <= cutoff]
                if lead:
                    merged_pts.extend(lead)
                    added_from_backup = True

            # Internal temporal dropouts
            cur_sorted = sorted(merged_pts, key=lambda p: p["ts"])
            for idx in range(len(cur_sorted) - 1):
                t0 = cur_sorted[idx]["ts"]
                t1 = cur_sorted[idx + 1]["ts"]
                if (t1 - t0) >= min_gap_s:
                    fill = [dict(bp) for bp in b_pts if (t0 + buf_s) <= bp["ts"] <= (t1 - buf_s)]
                    if fill:
                        merged_pts.extend(fill)
                        added_from_backup = True

            # Trailing post-end gap
            cur_end = max(p["ts"] for p in merged_pts)
            if (b_pts[-1]["ts"] - cur_end) >= min_gap_s:
                tail = [dict(bp) for bp in b_pts if bp["ts"] >= (cur_end + buf_s)]
                if tail:
                    merged_pts.extend(tail)
                    added_from_backup = True

            if added_from_backup and b_tag not in spliced_tags:
                spliced_tags.append(b_tag)

        if not spliced_tags:
            resolved_days.append(primary)
        else:
            recomputed = _enrich_kinematics(
                merged_pts,
                path=primary["path"],
                route_title=primary["route_title"],
                primary_source_tag=primary["gpx_source_tag"],
                spliced_sources=spliced_tags,
                waypoints=merged_wpts,
                cfg=cfg,
            )
            recomputed["date_local"] = date_str
            resolved_days.append(recomputed)

    return resolved_days


def interpolate_gpx(gpx_dict: dict[str, Any], ts: float) -> dict[str, Any]:
    """Interpolate ``(lat, lon, ele_ft, cum_mi, phase, nearest_gap_sec)`` at Unix timestamp ``ts``."""
    pts = gpx_dict["points"]
    ts_list = gpx_dict.get("ts_index") or [p["ts"] for p in pts]

    if ts <= ts_list[0]:
        p0 = pts[0]
        return {
            "gpx_lat": p0["lat"],
            "gpx_lon": p0["lon"],
            "ele_ft": p0["smooth_ele_ft"],
            "cum_mi": 0.0,
            "phase": "PRE",
            "nearest_gap_sec": max(0.0, ts_list[0] - ts),
        }

    if ts >= ts_list[-1]:
        p_last = pts[-1]
        return {
            "gpx_lat": p_last["lat"],
            "gpx_lon": p_last["lon"],
            "ele_ft": p_last["smooth_ele_ft"],
            "cum_mi": p_last["cum_mi"],
            "phase": "POST",
            "nearest_gap_sec": max(0.0, ts - ts_list[-1]),
        }

    hi = bisect.bisect_right(ts_list, ts)
    lo = max(0, hi - 1)
    p0 = pts[lo]
    p1 = pts[min(len(pts) - 1, hi)]
    span = max(1e-6, p1["ts"] - p0["ts"])
    frac = max(0.0, min(1.0, (ts - p0["ts"]) / span))

    lat = p0["lat"] + frac * (p1["lat"] - p0["lat"])
    lon = p0["lon"] + frac * (p1["lon"] - p0["lon"])
    e0, e1 = p0["smooth_ele_ft"], p1["smooth_ele_ft"]
    ele_ft = (e0 + frac * (e1 - e0)) if (e0 is not None and e1 is not None) else (e0 if e0 is not None else e1)
    cum_mi = p0["cum_mi"] + frac * (p1["cum_mi"] - p0["cum_mi"])
    return {
        "gpx_lat": lat,
        "gpx_lon": lon,
        "ele_ft": ele_ft,
        "cum_mi": cum_mi,
        "phase": "TRACK",
        "nearest_gap_sec": p1["ts"] - p0["ts"],
    }



def slice_gpx_points_for_unit(gpx_dict: dict[str, Any], unit: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract timestamped trackpoints covering ``unit``'s ``[ts_start, ts_end]`` window with interpolated endpoints."""
    if unit.get("is_offsite") or unit.get("phase_str") in ("PRE", "POST"):
        return []
    items = unit.get("prepared_items") or unit.get("items") or []
    if not items:
        return []
    t0 = float(unit.get("ts_start", items[0]["ts"]))
    t1 = float(unit.get("ts_end", items[-1]["ts"]))
    pts = gpx_dict["points"]
    if not pts or t1 < pts[0]["ts"] or t0 > pts[-1]["ts"]:
        return []

    eff_t0 = max(t0, float(pts[0]["ts"]))
    eff_t1 = min(t1, float(pts[-1]["ts"]))
    start_i = interpolate_gpx(gpx_dict, eff_t0)
    end_i = interpolate_gpx(gpx_dict, eff_t1)
    interior = [
        p if p.get("time_utc") is not None else {**p, "time_utc": datetime.fromtimestamp(float(p["ts"]), tz=timezone.utc)}
        for p in pts
        if eff_t0 < p["ts"] < eff_t1
    ]

    sliced: list[dict[str, Any]] = [{
        "lat": start_i["gpx_lat"], "lon": start_i["gpx_lon"],
        "smooth_ele_ft": start_i["ele_ft"], "cum_mi": start_i["cum_mi"],
        "ts": eff_t0, "time_utc": datetime.fromtimestamp(eff_t0, tz=timezone.utc),
    }]
    sliced.extend(interior)
    if eff_t1 > eff_t0:
        sliced.append({
            "lat": end_i["gpx_lat"], "lon": end_i["gpx_lon"],
            "smooth_ele_ft": end_i["ele_ft"], "cum_mi": end_i["cum_mi"],
            "ts": eff_t1, "time_utc": datetime.fromtimestamp(eff_t1, tz=timezone.utc),
        })
    return sliced


def load_optional_waypoints(waypoints_csv: Path | None) -> list[dict[str, Any]]:
    """Load named landmarks from an optional ``waypoints.csv`` file (``name,lat,lon[,ele_ft]``)."""
    if waypoints_csv is None or not waypoints_csv.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        with waypoints_csv.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                norm = {str(k).strip().lower(): str(v).strip() for k, v in row.items() if k is not None and v is not None}
                name = norm.get("name") or norm.get("title") or norm.get("label") or ""
                lat_s = norm.get("lat") or norm.get("latitude") or ""
                lon_s = norm.get("lon") or norm.get("lng") or norm.get("longitude") or ""
                if not (name and lat_s and lon_s):
                    continue
                try:
                    lat_v, lon_v = float(lat_s), float(lon_s)
                    ele_s = norm.get("ele_ft") or norm.get("elevation_ft") or ""
                    ele_ft = float(ele_s) if ele_s else None
                except ValueError:
                    continue
                if not (math.isfinite(lat_v) and math.isfinite(lon_v) and -90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0):
                    continue
                if ele_ft is not None and not math.isfinite(ele_ft):
                    continue
                out.append({"name": name, "lat": lat_v, "lon": lon_v, "ele_ft": ele_ft, "source": waypoints_csv.name})
    except OSError:
        return []
    return out


def estimate_best_clock_offset_sec(
    geotagged_items: list[dict[str, Any]],
    gpx: dict[str, Any],
) -> tuple[int, float]:
    """Grid-search camera clock offsets in ``[-600, +600]`` seconds minimizing median spatial error."""
    if not geotagged_items:
        return 0, 0.0

    def _median_err_ft(offset_s: int) -> float:
        """Compute median photo-to-GPX spatial error (ft) at ``offset_s`` seconds."""
        return statistics.median(
            haversine_ft(float(it["exif_lat"]), float(it["exif_lon"]), pos["gpx_lat"], pos["gpx_lon"])
            for it in geotagged_items
            for pos in (interpolate_gpx(gpx, float(it["ts"]) + offset_s),)
        )

    best_offset = 0
    best_med = _median_err_ft(0)
    for cand in range(-600, 601, 15):
        if cand == 0:
            continue
        med = _median_err_ft(cand)
        if med + 1e-6 < best_med or (abs(med - best_med) <= 1e-6 and abs(cand) < abs(best_offset)):
            best_med = med
            best_offset = cand
    return best_offset, best_med


def evaluate_photo_gpx_alignment(
    target_dates: list[str],
    gpx_by_date: dict[str, dict[str, Any]],
    items_by_date: dict[str, list[dict[str, Any]]],
    *,
    outlier_ft: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute per-day photo-to-GPX spatial error summaries, clock-skew hints, and outlier records."""
    day_rows: list[dict[str, Any]] = []
    outliers: list[dict[str, Any]] = []

    for d_str in target_dates:
        gpx = gpx_by_date.get(d_str)
        day_items = items_by_date.get(d_str, [])
        geo_items = [it for it in day_items if it.get("exif_lat") is not None and it.get("exif_lon") is not None]
        if gpx is None:
            day_rows.append({
                "date_str": d_str, "gpx_filename": None,
                "media_count": len(day_items), "geotagged_count": len(geo_items),
                "median_err_ft": None, "max_err_ft": None, "outlier_count": None,
                "best_offset_sec": 0, "best_median_ft": 0.0,
            })
            continue

        errs: list[float] = []
        day_outliers = 0
        for it in geo_items:
            interp = interpolate_gpx(gpx, float(it["ts"]))
            err = haversine_ft(float(it["exif_lat"]), float(it["exif_lon"]), interp["gpx_lat"], interp["gpx_lon"])
            errs.append(err)
            if err > outlier_ft:
                day_outliers += 1
                outliers.append({
                    "date_str": d_str, "filename": str(it["filename"]),
                    "time_local": it["time_local"], "error_ft": err,
                    "phase": str(interp["phase"]), "nearest_gap_sec": float(interp["nearest_gap_sec"]),
                })

        best_off, best_med = estimate_best_clock_offset_sec(geo_items, gpx)
        day_rows.append({
            "date_str": d_str, "gpx_filename": str(gpx["filename"]),
            "media_count": len(day_items), "geotagged_count": len(geo_items),
            "median_err_ft": statistics.median(errs) if errs else None,
            "max_err_ft": max(errs) if errs else None,
            "outlier_count": day_outliers,
            "best_offset_sec": best_off, "best_median_ft": best_med,
        })

    return day_rows, outliers
