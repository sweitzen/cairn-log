"""
cairn-log :: Photo-to-GPX Synthesizer & Timeline Fusion Stage (`cairn synth`)
=============================================================================

Synthesizes standard GPX 1.1 daily tracks in ``trips/<slug>/gpx/`` from
geotagged photos and optional Google Maps Timeline JSON exports:
  - Collapses colocated photo bursts into Arrival/Departure stops and filters
    isolated GPS teleports.
  - Fuses Timeline breadcrumbs, stationary visits (with a 500 ft broad-park
    roaming guard), and travel-mode activities, optionally clipped via
    ``--clip-to-photos`` or ``--time-window``.
  - Supports offline zero-key ``breadcrumb`` mode and HeiGIT OpenRouteService
    v2 ``routed`` mode (``foot-hiking`` / ``driving-car``) with disk caching
    and USGS 3DEP 10 m DEM elevation enrichment.

Runnable via ``cairn synth`` or ``python -m cairn_log.pipeline.synthesize_gpx``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from cairn_log import USER_AGENT
from cairn_log.adapters.google_timeline import (
    TimelineActivity,
    TimelineDayData,
    TimelineLoadResult,
    TimelinePoint,
    load_google_timeline,
)
from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.geo import (
    FT_PER_M,
    compute_framed_mercator_bounds,
    extract_date_str,
    format_duration,
    haversine_m,
    m_to_mi,
)
from cairn_log.core.media_io import extract_media_item
from cairn_log.core.photo_sources import (
    find_filename_collisions,
    format_source_summary,
    in_date_range,
    scan_media_files,
)
from cairn_log.terrain.dem import (
    bilinear_sample_dem_ft,
    coords_in_us_3dep_bounds,
    fetch_cached_dem_grid,
)


# =============================================================================
# OpenRouteService v2 & Protocol Constants
# =============================================================================

ORS_DIRECTIONS_BASE = "https://api.heigit.org/openrouteservice/v2/directions"
ORS_ELEVATION_LINE_URL = "https://api.heigit.org/openelevationservice/v0/line"
ORS_MAX_BATCH_WAYPOINTS = 45       # Safely under ORS's 50-waypoint free limit
ORS_MIN_REQUEST_INTERVAL_SEC = 1.6  # Polite pacing under 40 req/min free cap


_LAST_ORS_CALL_MONO = 0.0


# =============================================================================
# Data Models
# =============================================================================

@dataclass
class PhotoStop:
    """One or more colocated geotagged photos (and/or Timeline points) collapsed into an anchor."""

    lat: float
    lon: float
    t_arrive_utc: datetime
    t_depart_utc: datetime
    ele_exif_m: float | None = None
    photo_count: int = 1
    filenames: list[str] = field(default_factory=list)
    source: str = "photo"         # "photo", "timeline", or "photo+timeline"
    timeline_count: int = 0
    note: str | None = None

    @property
    def dwell_sec(self) -> float:
        """Elapsed dwell time in seconds between arrival and departure at this stop."""
        return max(0.0, (self.t_depart_utc - self.t_arrive_utc).total_seconds())


@dataclass
class RoutedLeg:
    """Geometry and step metadata connecting two consecutive ``PhotoStop`` anchors."""

    coords: list[tuple[float, float, float | None]]  # (lat, lon, ele_m or None)
    profile: str                                     # "foot-hiking", "driving-car", or "breadcrumb"
    routed: bool                                     # True if snapped via ORS; False if breadcrumb chord
    distance_m: float
    duration_sec: float | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    fallback_reason: str | None = None


@dataclass
class TrackPointRec:
    """Intermediate trackpoint record prior to GPX 1.1 serialization."""

    lat: float
    lon: float
    ele_m: float | None
    time_utc: datetime
    seg_index: int = 0


# =============================================================================
# API Key Resolution & Helpers
# =============================================================================

def resolve_ors_api_key(
    cli_key: str | None,
    cfg: CairnConfig,
) -> str | None:
    """Resolve OpenRouteService API key from CLI, env var, or ``paths.ors_api_key_path``."""
    if cli_key and cli_key.strip():
        return cli_key.strip()

    env_key = os.environ.get("OPENROUTESERVICE_API_KEY") or os.environ.get("ORS_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()

    key_path = cfg.paths.ors_api_key_path
    if key_path and key_path.is_file():
        for raw_line in key_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#"):
                return line
    return None


def _slugify(text: str) -> str:
    """Convert a custom route title into a clean lowercase filename slug."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", text.strip().lower()).strip("-")
    return cleaned or "track"


_extract_date_from_name = extract_date_str
_coords_in_us_3dep_bounds = coords_in_us_3dep_bounds


# =============================================================================
# Stage 1 & 2: Photo Discovery, Teleport Filter & Stop Collapse
# =============================================================================

def discover_geotagged_photos_by_date(cfg: CairnConfig) -> tuple[dict[str, list[dict]], int]:
    """Scan configured photo sources globally and bucket geotagged photos by true local date.

    Uses ``photo_sources.scan_media_files()`` so ``data/photos/sources.yml``
    external directories and legacy local ``data/photos/`` folders behave
    identically. Automatically corrects UTC midnight rollover using
    ``cfg.trip.timezone`` and honors any ``date_range`` in ``sources.yml``.

    Returns:
        Tuple ``(photos_by_date, midnight_reassigned_count)``.
    """
    scan = scan_media_files(cfg.paths.photos_dir, cfg, extensions=cfg.media.image_exts)
    print(f"Photo source : {format_source_summary(scan)}")
    if scan.unmatched_exclude_patterns:
        print(
            f"[WARN] media.exclude_files pattern(s) matched 0 files: "
            f"{', '.join(scan.unmatched_exclude_patterns)}"
        )

    local_tz = cfg.trip.tz
    include_gps_status = cfg.photo_gpx.include_gps_status_photos
    date_range = scan.plan.date_range

    by_date: dict[str, list[dict]] = defaultdict(list)
    reassigned = 0
    skipped_date_range = 0

    for df in scan.media_files:
        item = extract_media_item(df.path, df.parent_folder_name, cfg)
        if item is None or item["kind"] != "photo":
            continue
        if item["is_gps_status"] and not include_gps_status:
            continue
        if item["time_utc"] is None or item["exif_lat"] is None or item["exif_lon"] is None:
            continue

        item["ts"] = item["time_utc"].timestamp()
        item["time_local"] = item["time_utc"].astimezone(local_tz)
        local_date = item["time_local"].strftime("%Y-%m-%d")
        item["local_date"] = local_date

        if not in_date_range(local_date, date_range):
            skipped_date_range += 1
            continue

        by_date[local_date].append(item)

        if df.folder_date and df.folder_date != local_date:
            reassigned += 1

    if skipped_date_range:
        print(f"Date filter  : Skipped {skipped_date_range} geotagged photo(s) outside sources.yml date_range.")

    collisions = find_filename_collisions(by_date)
    if collisions:
        print("[WARN] Same-day duplicate filenames detected across source directories:")
        for c_date, dups in collisions.items():
            for fn, paths in dups:
                print(f"  - {c_date} :: {fn} ({len(paths)} files)")

    for date_str in by_date:
        by_date[date_str].sort(key=lambda x: (x["ts"], x["filename"]))

    return dict(sorted(by_date.items())), reassigned


def filter_gps_teleports(
    photos: list[dict],
    max_speed_mph: float,
) -> tuple[list[dict], list[dict]]:
    """Remove isolated single-frame GPS spikes jumping faster than ``max_speed_mph``.

    Flags frame ``i`` as a teleport when:
      - Both incoming and outgoing legs cover >= 0.25 mi,
      - At least one side requires an impossible jump (> ``max_speed_mph``),
      - The frame forms an extreme out-and-back triangle spike (either BOTH
        sides exceed ``max_speed_mph``, OR ``(d_in + d_out)`` is >= 4x the
        direct bypass ``(i-1 -> i+1)`` and >= 1.0 mi), and
      - The direct bypass ``(i-1 -> i+1)`` is plausible (<= half ``max_speed_mph``
        or <= 0.25 mi).
    """
    if len(photos) < 3 or max_speed_mph <= 0:
        return list(photos), []

    kept: list[dict] = [photos[0]]
    dropped: list[dict] = []

    for i in range(1, len(photos) - 1):
        prev_p = kept[-1]
        cur_p = photos[i]
        next_p = photos[i + 1]

        d_in_mi = m_to_mi(haversine_m(prev_p["exif_lat"], prev_p["exif_lon"], cur_p["exif_lat"], cur_p["exif_lon"]))
        d_out_mi = m_to_mi(haversine_m(cur_p["exif_lat"], cur_p["exif_lon"], next_p["exif_lat"], next_p["exif_lon"]))
        d_byp_mi = m_to_mi(haversine_m(prev_p["exif_lat"], prev_p["exif_lon"], next_p["exif_lat"], next_p["exif_lon"]))

        dt_in_hr = max(1.0, cur_p["ts"] - prev_p["ts"]) / 3600.0
        dt_out_hr = max(1.0, next_p["ts"] - cur_p["ts"]) / 3600.0
        dt_byp_hr = max(1.0, next_p["ts"] - prev_p["ts"]) / 3600.0

        v_in = d_in_mi / dt_in_hr
        v_out = d_out_mi / dt_out_hr
        v_byp = d_byp_mi / dt_byp_hr

        both_fast = (v_in > max_speed_mph) and (v_out > max_speed_mph)
        triangle_spike = (
            max(v_in, v_out) > max_speed_mph
            and (d_in_mi + d_out_mi) >= max(1.0, d_byp_mi * 4.0)
        )
        plausible_bypass = (v_byp <= max_speed_mph * 0.5) or (d_byp_mi <= 0.25)

        if d_in_mi >= 0.25 and d_out_mi >= 0.25 and plausible_bypass and (both_fast or triangle_spike):
            dropped.append(cur_p)
        else:
            kept.append(cur_p)

    kept.append(photos[-1])
    return kept, dropped


def collapse_photo_stops(
    photos: list[dict],
    stop_radius_ft: float,
    timeline_points: list[TimelinePoint] | None = None,
) -> list[PhotoStop]:
    """Collapse consecutive colocated photos and optional Timeline points into ``PhotoStop`` anchors.

    When a collapsed stop contains **both** photo EXIF points and Google Timeline
    points, photo EXIF coordinates take strict priority for the stop's median
    ``(lat, lon)`` while the combined arrival/departure span preserves true dwell
    time.
    """
    events: list[dict[str, Any]] = []
    for p in photos:
        events.append(
            {
                "is_photo": True,
                "lat": p["exif_lat"],
                "lon": p["exif_lon"],
                "time_utc": p["time_utc"],
                "ts": p["ts"],
                "ele_m": (p["exif_ele_ft"] / FT_PER_M) if p.get("exif_ele_ft") is not None else None,
                "filename": p["filename"],
                "label": None,
            }
        )
    for tp in (timeline_points or []):
        events.append(
            {
                "is_photo": False,
                "lat": tp.lat,
                "lon": tp.lon,
                "time_utc": tp.time_utc,
                "ts": tp.ts,
                "ele_m": tp.ele_m,
                "filename": None,
                "label": tp.label or tp.source,
            }
        )

    if not events:
        return []

    events.sort(key=lambda e: (e["ts"], 0 if e["is_photo"] else 1, e["filename"] or ""))

    radius_m = max(0.0, stop_radius_ft / FT_PER_M)
    groups: list[list[dict[str, Any]]] = []

    for ev in events:
        if not groups or radius_m <= 0.0:
            groups.append([ev])
            continue

        cur = groups[-1]
        photo_members = [x for x in cur if x["is_photo"]]
        ref_members = photo_members if photo_members else cur
        med_lat = statistics.median(x["lat"] for x in ref_members)
        med_lon = statistics.median(x["lon"] for x in ref_members)
        dist_m = haversine_m(med_lat, med_lon, ev["lat"], ev["lon"])
        if dist_m <= radius_m:
            cur.append(ev)
        else:
            groups.append([ev])

    stops: list[PhotoStop] = []
    for grp in groups:
        photo_grp = [x for x in grp if x["is_photo"]]
        tl_grp = [x for x in grp if not x["is_photo"]]

        coord_src = photo_grp if photo_grp else grp
        lats = [x["lat"] for x in coord_src]
        lons = [x["lon"] for x in coord_src]

        photo_eles = [x["ele_m"] for x in photo_grp if x["ele_m"] is not None]
        tl_eles = [x["ele_m"] for x in tl_grp if x["ele_m"] is not None]
        eles_m = photo_eles if photo_eles else tl_eles
        ele_m = statistics.median(eles_m) if eles_m else None

        if photo_grp and tl_grp:
            src_tag = "photo+timeline"
        elif photo_grp:
            src_tag = "photo"
        else:
            src_tag = "timeline"

        tl_labels = [x["label"] for x in tl_grp if x.get("label")]
        note = tl_labels[0] if (not photo_grp and tl_labels) else None

        stops.append(
            PhotoStop(
                lat=statistics.median(lats),
                lon=statistics.median(lons),
                t_arrive_utc=grp[0]["time_utc"],
                t_depart_utc=grp[-1]["time_utc"],
                ele_exif_m=ele_m,
                photo_count=len(photo_grp),
                filenames=[x["filename"] for x in photo_grp if x["filename"]],
                source=src_tag,
                timeline_count=len(tl_grp),
                note=note,
            )
        )
    return stops



# Max roaming radius (meters) before a stationary Timeline visit is treated as a
# broad area/park roam rather than a single stop.
MAX_STATIONARY_VISIT_ROAM_M = 152.4  # 500 ft

# =============================================================================
# Photo + Timeline Fusion & Activity-Mode Inference Helpers
# =============================================================================

def _filter_timeline_point_teleports(
    pts: list[TimelinePoint],
    max_speed_mph: float,
) -> tuple[list[TimelinePoint], int]:
    """Drop isolated single-point Timeline spikes jumping faster than ``max_speed_mph``."""
    if len(pts) < 3 or max_speed_mph <= 0:
        return list(pts), 0

    kept: list[TimelinePoint] = [pts[0]]
    dropped = 0

    for i in range(1, len(pts) - 1):
        prev_p = kept[-1]
        cur_p = pts[i]
        next_p = pts[i + 1]

        d_in_mi = m_to_mi(haversine_m(prev_p.lat, prev_p.lon, cur_p.lat, cur_p.lon))
        d_out_mi = m_to_mi(haversine_m(cur_p.lat, cur_p.lon, next_p.lat, next_p.lon))
        d_byp_mi = m_to_mi(haversine_m(prev_p.lat, prev_p.lon, next_p.lat, next_p.lon))

        dt_in_hr = max(1.0, cur_p.ts - prev_p.ts) / 3600.0
        dt_out_hr = max(1.0, next_p.ts - cur_p.ts) / 3600.0
        dt_byp_hr = max(1.0, next_p.ts - prev_p.ts) / 3600.0

        v_in = d_in_mi / dt_in_hr
        v_out = d_out_mi / dt_out_hr
        v_byp = d_byp_mi / dt_byp_hr

        both_fast = (v_in > max_speed_mph) and (v_out > max_speed_mph)
        triangle_spike = (
            max(v_in, v_out) > max_speed_mph
            and (d_in_mi + d_out_mi) >= max(1.0, d_byp_mi * 4.0)
        )
        plausible_bypass = (v_byp <= max_speed_mph * 0.5) or (d_byp_mi <= 0.25)

        if d_in_mi >= 0.25 and d_out_mi >= 0.25 and plausible_bypass and (both_fast or triangle_spike):
            dropped += 1
        else:
            kept.append(cur_p)

    kept.append(pts[-1])
    return kept, dropped


TIME_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:-|–|to)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$",
    re.IGNORECASE,
)


def parse_local_time_window(
    spec: str,
    date_str: str,
    local_tz: tzinfo,
) -> tuple[datetime, datetime]:
    """Parse a local time window string like ``'08:30-16:30'`` into ``(start_utc, end_utc)``."""
    m = TIME_WINDOW_RE.match(spec or "")
    if not m:
        raise ValueError(
            f"Invalid --time-window value '{spec}'. Expected 'HH:MM-HH:MM' (e.g., '08:30-16:30')."
        )
    h1, m1, s1, h2, m2, s2 = (int(x) if x is not None else 0 for x in m.groups())
    base_day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=local_tz)

    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= s1 <= 59):
        raise ValueError(f"Invalid start time in --time-window '{spec}'.")
    t0_loc = base_day.replace(hour=h1, minute=m1, second=s1)

    if h2 == 24 and m2 == 0 and s2 == 0:
        t1_loc = base_day + timedelta(days=1) - timedelta(seconds=1)
    elif 0 <= h2 <= 23 and 0 <= m2 <= 59 and 0 <= s2 <= 59:
        t1_loc = base_day.replace(hour=h2, minute=m2, second=s2)
    else:
        raise ValueError(f"Invalid end time in --time-window '{spec}'.")

    if t1_loc <= t0_loc:
        raise ValueError(f"--time-window end must be after start: '{spec}'.")
    return t0_loc.astimezone(timezone.utc), t1_loc.astimezone(timezone.utc)


def filter_timeline_activities_to_window(
    activities: list[TimelineActivity] | None,
    window_utc: tuple[datetime, datetime] | None,
) -> list[TimelineActivity]:
    """Return activities overlapping ``window_utc`` (clamped to the window bounds)."""
    if not activities:
        return []
    if window_utc is None:
        return list(activities)
    w0, w1 = window_utc
    kept: list[TimelineActivity] = []
    for act in activities:
        if act.end_utc < w0 or act.start_utc > w1:
            continue
        kept.append(
            TimelineActivity(
                start_utc=max(act.start_utc, w0),
                end_utc=min(act.end_utc, w1),
                activity_type=act.activity_type,
                mapped_profile=act.mapped_profile,
                start_lat=act.start_lat,
                start_lon=act.start_lon,
                end_lat=act.end_lat,
                end_lon=act.end_lon,
                distance_m=act.distance_m,
                probability=act.probability,
            )
        )
    return kept


def select_timeline_points_for_fusion(
    clean_photos: list[dict],
    day_timeline: TimelineDayData | None,
    cfg: CairnConfig,
    window_utc: tuple[datetime, datetime] | None = None,
) -> tuple[list[TimelinePoint], dict[str, int]]:
    """Select clean Timeline points and genuine visit edges to fuse with ``clean_photos``.

    Applies four safeguards so Timeline enriches unphotographed stretches without
    degrading high-accuracy photo EXIF anchors:
      1. **Broad-visit guard:** Skips injecting a ``visit`` centroid if photos or
         ``timelinePath`` / ``rawSignals`` points during that visit window roam
         more than 500 ft (152 m) away (e.g., an entire National Park logged as
         one visit while you hiked miles away).
      2. **Redundant endpoint thinning:** Skips ``activity_endpoint`` anchors when
         a denser ``timeline_path`` or ``raw_signal`` point already sits within
         60 s of that timestamp.
      3. **Photo-EXIF priority suppression:** Drops any Timeline point within
         ``±photo_gpx.timeline_photo_priority_sec`` of a geotagged photo.
      4. **Timeline teleport filter:** Drops isolated single-point spikes exceeding
         ``photo_gpx.teleport_speed_mph``.

    Returns:
        Tuple ``(selected_points, stats_dict)``.
    """
    stats = {
        "raw_candidates": 0,
        "kept_points": 0,
        "clipped_points": 0,
        "clipped_visits": 0,
        "suppressed_near_photo": 0,
        "visits_added": 0,
        "visits_skipped_roaming": 0,
        "teleports_dropped": 0,
    }
    if day_timeline is None:
        return [], stats

    pg = cfg.photo_gpx
    prio_sec = max(0.0, pg.timeline_photo_priority_sec)
    photo_ts = [p["ts"] for p in clean_photos]

    def _near_any_photo(ts_val: float) -> bool:
        """Return ``True`` if ``ts_val`` falls within ``prio_sec`` of any geotagged photo."""
        if not photo_ts or prio_sec <= 0.0:
            return False
        for pts_val in photo_ts:
            if abs(ts_val - pts_val) <= prio_sec:
                return True
        return False

    # Separate primary breadcrumbs from secondary activity endpoints
    all_primary_pts = [p for p in day_timeline.points if p.source != "activity_endpoint"]
    all_endpoint_pts = [p for p in day_timeline.points if p.source == "activity_endpoint"]

    if window_utc is not None:
        w0_ts, w1_ts = window_utc[0].timestamp(), window_utc[1].timestamp()
        primary_pts = [p for p in all_primary_pts if w0_ts <= p.ts <= w1_ts]
        endpoint_pts = [p for p in all_endpoint_pts if w0_ts <= p.ts <= w1_ts]
        stats["clipped_points"] = (len(all_primary_pts) - len(primary_pts)) + (len(all_endpoint_pts) - len(endpoint_pts))
    else:
        primary_pts = all_primary_pts
        endpoint_pts = all_endpoint_pts

    primary_ts = [p.ts for p in primary_pts]

    candidates: list[TimelinePoint] = list(primary_pts)
    for ep in endpoint_pts:
        if not any(abs(ep.ts - t0) <= 60.0 for t0 in primary_ts):
            candidates.append(ep)

    # Evaluate stationary visits with the broad-roam (National Park) guard
    for v in day_timeline.visits:
        v_t0 = v.start_utc.timestamp()
        v_t1 = v.end_utc.timestamp()

        # Check if photos or moving path points during the visit roamed > 500 ft away
        roamed_far = False
        for p in clean_photos:
            if v_t0 <= p["ts"] <= v_t1:
                if haversine_m(v.lat, v.lon, p["exif_lat"], p["exif_lon"]) > MAX_STATIONARY_VISIT_ROAM_M:
                    roamed_far = True
                    break
        if not roamed_far:
            for tp in all_primary_pts:
                if v_t0 <= tp.ts <= v_t1:
                    if haversine_m(v.lat, v.lon, tp.lat, tp.lon) > MAX_STATIONARY_VISIT_ROAM_M:
                        roamed_far = True
                        break

        if roamed_far:
            stats["visits_skipped_roaming"] += 1
            continue

        # Genuine stationary stay: clamp edges to local date (and optional clip window)
        day_start_loc = datetime.strptime(day_timeline.date_str, "%Y-%m-%d").replace(tzinfo=cfg.trip.tz)
        day_end_loc = day_start_loc + timedelta(days=1) - timedelta(seconds=1)
        eff_lo = day_start_loc.astimezone(timezone.utc)
        eff_hi = day_end_loc.astimezone(timezone.utc)
        if window_utc is not None:
            if v.end_utc < window_utc[0] or v.start_utc > window_utc[1]:
                stats["clipped_visits"] += 1
                continue
            eff_lo = max(eff_lo, window_utc[0])
            eff_hi = min(eff_hi, window_utc[1])

        clamped_start = max(v.start_utc, eff_lo)
        clamped_end = min(v.end_utc, eff_hi)
        if clamped_end < clamped_start:
            stats["clipped_visits"] += 1
            continue

        lbl = v.name or v.semantic_type or "visit"
        candidates.append(
            TimelinePoint(
                lat=v.lat,
                lon=v.lon,
                time_utc=clamped_start,
                source="visit_start",
                label=lbl,
            )
        )
        if (clamped_end - clamped_start).total_seconds() >= pg.min_dwell_sec:
            candidates.append(
                TimelinePoint(
                    lat=v.lat,
                    lon=v.lon,
                    time_utc=clamped_end,
                    source="visit_end",
                    label=lbl,
                )
            )
        stats["visits_added"] += 1

    candidates.sort(key=lambda p: (p.ts, p.source))
    stats["raw_candidates"] = len(candidates)

    # Filter isolated Timeline GPS spikes before suppressing near photos
    clean_tl, dropped_tp = _filter_timeline_point_teleports(candidates, pg.teleport_speed_mph)
    stats["teleports_dropped"] = dropped_tp

    # Apply photo-EXIF priority suppression & deduplicate identical timestamps
    kept: list[TimelinePoint] = []
    for tp in clean_tl:
        if _near_any_photo(tp.ts):
            stats["suppressed_near_photo"] += 1
            continue
        if kept and abs(tp.ts - kept[-1].ts) < 5.0 and haversine_m(tp.lat, tp.lon, kept[-1].lat, kept[-1].lon) < 10.0:
            continue
        kept.append(tp)

    stats["kept_points"] = len(kept)
    return kept, stats


def infer_leg_profile_from_timeline(
    t_start_utc: datetime,
    t_end_utc: datetime,
    activities: list[TimelineActivity] | None,
) -> str | None:
    """Return dominant Timeline routing hint (``'foot-hiking'``, ``'driving-car'``, ``'flying'``) for a leg.

    Computes temporal overlap between ``[t_start_utc, t_end_utc]`` and all
    ``TimelineActivity`` entries carrying a mapped profile. Returns the winning
    profile when it accounts for >= 35% of the leg duration, else ``None``.
    """
    if not activities:
        return None
    leg_t0 = t_start_utc.timestamp()
    leg_t1 = t_end_utc.timestamp()
    leg_dur = max(1.0, leg_t1 - leg_t0)

    overlap_by_prof: dict[str, float] = defaultdict(float)
    for act in activities:
        if act.mapped_profile is None:
            continue
        ov = min(leg_t1, act.end_utc.timestamp()) - max(leg_t0, act.start_utc.timestamp())
        if ov > 0.0:
            overlap_by_prof[act.mapped_profile] += ov

    if not overlap_by_prof:
        return None

    best_prof, best_ov = max(overlap_by_prof.items(), key=lambda kv: kv[1])
    if best_ov >= max(1.0, leg_dur * 0.35):
        return best_prof
    return None

# =============================================================================
# Stage 3 & 4: Per-Leg Profile Classifier & OpenRouteService v2 Client
# =============================================================================

def classify_leg_profile(
    stop_a: PhotoStop,
    stop_b: PhotoStop,
    cfg: CairnConfig,
    timeline_activities: list[TimelineActivity] | None = None,
) -> tuple[str, float, float]:
    """Choose ``('foot-hiking' | 'driving-car' | 'breadcrumb', straight_mi, implied_mph)`` for leg ``A -> B``."""
    pg = cfg.photo_gpx
    straight_mi = m_to_mi(haversine_m(stop_a.lat, stop_a.lon, stop_b.lat, stop_b.lon))
    dt_sec = max(1.0, (stop_b.t_arrive_utc - stop_a.t_depart_utc).total_seconds())
    implied_mph = straight_mi / (dt_sec / 3600.0)

    if pg.profile == "hike":
        return "foot-hiking", straight_mi, implied_mph
    if pg.profile == "drive":
        return "driving-car", straight_mi, implied_mph

    # Optional Google Timeline activity hint under profile == "auto"
    if pg.timeline_use_activity_profiles and timeline_activities:
        tl_hint = infer_leg_profile_from_timeline(stop_a.t_depart_utc, stop_b.t_arrive_utc, timeline_activities)
        if tl_hint == "flying" and straight_mi >= 10.0:
            return "breadcrumb", straight_mi, implied_mph
        if tl_hint == "driving-car" and straight_mi >= 0.15:
            return "driving-car", straight_mi, implied_mph
        if tl_hint == "foot-hiking" and implied_mph < 12.0 and straight_mi < 15.0:
            return "foot-hiking", straight_mi, implied_mph

    if implied_mph >= pg.drive_speed_threshold_mph or straight_mi >= pg.drive_dist_threshold_mi:
        return "driving-car", straight_mi, implied_mph
    return "foot-hiking", straight_mi, implied_mph


def _ors_post_json(
    url: str,
    payload: dict[str, Any],
    api_key: str,
    timeout_sec: float = 25.0,
    retries: int = 2,
) -> dict[str, Any] | None:
    """Execute a rate-limited HTTPS POST to OpenRouteService API v2 with retry backoff."""
    global _LAST_ORS_CALL_MONO

    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": api_key,
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/geo+json, application/json",
        "User-Agent": USER_AGENT,
    }

    for attempt in range(retries + 1):
        elapsed = time.monotonic() - _LAST_ORS_CALL_MONO
        if elapsed < ORS_MIN_REQUEST_INTERVAL_SEC:
            time.sleep(ORS_MIN_REQUEST_INTERVAL_SEC - elapsed)
        _LAST_ORS_CALL_MONO = time.monotonic()

        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else None
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise PermissionError(
                    f"OpenRouteService (api.heigit.org) returned HTTP {exc.code} "
                    "(invalid API key or daily quota exceeded). "
                    "Verify your key/quota in credentials/ors_api_key.txt or https://account.heigit.org/."
                ) from exc
            if exc.code in (400, 404):
                return None
            if attempt < retries and exc.code in (429, 500, 502, 503, 504):
                wait = (2.5 if exc.code == 429 else 1.0) * (attempt + 1)
                time.sleep(wait)
                continue
            return None
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            return None
    return None


def _leg_cache_path(
    cache_dir: Path,
    profile: str,
    stop_a: PhotoStop,
    stop_b: PhotoStop,
    snap_radius_m: int,
) -> Path:
    """Return deterministic disk cache path for a single ORS leg."""
    key = (
        f"ors_v2|{profile}|r={snap_radius_m}|"
        f"{stop_a.lat:.6f},{stop_a.lon:.6f}->{stop_b.lat:.6f},{stop_b.lon:.6f}"
    )
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:18]
    return cache_dir / profile / f"{digest}.json"


def _load_cached_ors_leg(cache_path: Path, profile: str) -> RoutedLeg | None:
    """Load a previously cached single-leg ORS result from disk, if present."""
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        coords = [
            (float(c[0]), float(c[1]), float(c[2]) if c[2] is not None else None)
            for c in data["coords"]
        ]
        return RoutedLeg(
            coords=coords,
            profile=profile,
            routed=bool(data.get("routed", True)),
            distance_m=float(data.get("distance_m", 0.0)),
            duration_sec=float(data["duration_sec"]) if data.get("duration_sec") is not None else None,
            steps=list(data.get("steps") or []),
            fallback_reason=data.get("fallback_reason"),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_cached_ors_leg(cache_path: Path, leg: RoutedLeg) -> None:
    """Persist a single-leg ORS routing result to disk cache."""
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "coords": [[lat, lon, ele] for lat, lon, ele in leg.coords],
            "profile": leg.profile,
            "routed": leg.routed,
            "distance_m": leg.distance_m,
            "duration_sec": leg.duration_sec,
            "steps": leg.steps,
            "fallback_reason": leg.fallback_reason,
        }
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


def _parse_ors_geojson_legs(
    resp: dict[str, Any],
    expected_legs: int,
    profile: str,
) -> list[RoutedLeg] | None:
    """Unpack an ORS GeoJSON directions response into one ``RoutedLeg`` per waypoint pair."""
    features = resp.get("features") or []
    if not features:
        return None
    feat = features[0]
    raw_coords = (feat.get("geometry") or {}).get("coordinates") or []
    segments = (feat.get("properties") or {}).get("segments") or []
    if not raw_coords or len(segments) != expected_legs:
        return None

    all_pts: list[tuple[float, float, float | None]] = []
    for c in raw_coords:
        if len(c) < 2:
            continue
        lon = float(c[0])
        lat = float(c[1])
        ele = float(c[2]) if len(c) >= 3 and c[2] is not None else None
        all_pts.append((lat, lon, ele))

    legs: list[RoutedLeg] = []
    for seg in segments:
        raw_steps = seg.get("steps") or []
        wp_indices = [
            (int(st["way_points"][0]), int(st["way_points"][1]))
            for st in raw_steps
            if isinstance(st.get("way_points"), list) and len(st["way_points"]) == 2
        ]
        if wp_indices:
            seg_start = wp_indices[0][0]
            seg_end = wp_indices[-1][1]
        elif expected_legs == 1:
            seg_start, seg_end = 0, len(all_pts) - 1
        else:
            return None

        seg_start = max(0, min(len(all_pts) - 1, seg_start))
        seg_end = max(seg_start, min(len(all_pts) - 1, seg_end))
        leg_coords = all_pts[seg_start : seg_end + 1]
        if len(leg_coords) < 2:
            return None

        rel_steps: list[dict[str, Any]] = []
        for st in raw_steps:
            wps = st.get("way_points")
            if isinstance(wps, list) and len(wps) == 2:
                i0 = max(0, int(wps[0]) - seg_start)
                i1 = min(len(leg_coords) - 1, int(wps[1]) - seg_start)
                if i1 > i0:
                    rel_steps.append(
                        {
                            "i0": i0,
                            "i1": i1,
                            "distance_m": float(st.get("distance") or 0.0),
                            "duration_sec": float(st.get("duration") or 0.0),
                        }
                    )

        dist_m = float(seg.get("distance") or 0.0)
        if dist_m <= 0.0:
            dist_m = sum(
                haversine_m(leg_coords[j][0], leg_coords[j][1], leg_coords[j + 1][0], leg_coords[j + 1][1])
                for j in range(len(leg_coords) - 1)
            )
        dur_val = seg.get("duration")
        legs.append(
            RoutedLeg(
                coords=leg_coords,
                profile=profile,
                routed=True,
                distance_m=dist_m,
                duration_sec=float(dur_val) if dur_val is not None else None,
                steps=rel_steps,
            )
        )
    return legs


def _make_breadcrumb_leg(
    stop_a: PhotoStop,
    stop_b: PhotoStop,
    reason: str | None = None,
) -> RoutedLeg:
    """Create a direct two-point breadcrumb leg between ``stop_a`` and ``stop_b``."""
    dist_m = haversine_m(stop_a.lat, stop_a.lon, stop_b.lat, stop_b.lon)
    return RoutedLeg(
        coords=[
            (stop_a.lat, stop_a.lon, stop_a.ele_exif_m),
            (stop_b.lat, stop_b.lon, stop_b.ele_exif_m),
        ],
        profile="breadcrumb",
        routed=False,
        distance_m=dist_m,
        duration_sec=None,
        steps=[],
        fallback_reason=reason,
    )


def _request_ors_batch(
    stops_slice: list[PhotoStop],
    profile: str,
    snap_radius_m: int,
    api_key: str,
) -> list[RoutedLeg] | None:
    """Send one batched ORS Directions GeoJSON call for ``stops_slice``."""
    payload = {
        "coordinates": [[s.lon, s.lat] for s in stops_slice],
        "elevation": True,
        "instructions": True,
        "radiuses": [snap_radius_m] * len(stops_slice),
    }
    resp = _ors_post_json(f"{ORS_DIRECTIONS_BASE}/{profile}/geojson", payload, api_key)
    if not resp:
        return None
    return _parse_ors_geojson_legs(resp, expected_legs=len(stops_slice) - 1, profile=profile)


def route_stops_ors(
    stops: list[PhotoStop],
    cfg: CairnConfig,
    api_key: str | None,
    offline: bool = False,
    timeline_activities: list[TimelineActivity] | None = None,
) -> list[RoutedLeg]:
    """Route consecutive ``PhotoStop`` pairs via OpenRouteService with caching & detour guards."""
    pg = cfg.photo_gpx
    n_legs = max(0, len(stops) - 1)
    if n_legs == 0:
        return []

    leg_specs: list[tuple[str, float, float, int]] = []
    results: list[RoutedLeg | None] = [None] * n_legs

    for i in range(n_legs):
        prof, straight_mi, implied_mph = classify_leg_profile(
            stops[i], stops[i + 1], cfg, timeline_activities=timeline_activities
        )
        snap_r = pg.snap_radius_drive_m if prof == "driving-car" else pg.snap_radius_hike_m
        leg_specs.append((prof, straight_mi, implied_mph, snap_r))

        if prof == "breadcrumb":
            results[i] = _make_breadcrumb_leg(stops[i], stops[i + 1], reason="Timeline air/non-road leg")
            continue

        cpath = _leg_cache_path(pg.cache_dir, prof, stops[i], stops[i + 1], snap_r)
        cached = _load_cached_ors_leg(cpath, prof)
        if cached is not None:
            results[i] = cached

    if not offline and api_key:
        idx = 0
        while idx < n_legs:
            if results[idx] is not None:
                idx += 1
                continue

            prof = leg_specs[idx][0]
            snap_r = leg_specs[idx][3]
            end = idx + 1
            while (
                end < n_legs
                and results[end] is None
                and leg_specs[end][0] == prof
                and (end - idx + 1) < ORS_MAX_BATCH_WAYPOINTS
            ):
                end += 1

            batch_stops = stops[idx : end + 1]
            batch_legs = _request_ors_batch(batch_stops, prof, snap_r, api_key)

            if batch_legs is not None and len(batch_legs) == (end - idx):
                for offset, leg in enumerate(batch_legs):
                    k = idx + offset
                    results[k] = leg
                    cpath = _leg_cache_path(pg.cache_dir, prof, stops[k], stops[k + 1], snap_r)
                    _save_cached_ors_leg(cpath, leg)
            else:
                for k in range(idx, end):
                    single = _request_ors_batch([stops[k], stops[k + 1]], prof, snap_r, api_key)
                    if single and len(single) == 1:
                        results[k] = single[0]
                        cpath = _leg_cache_path(pg.cache_dir, prof, stops[k], stops[k + 1], snap_r)
                        _save_cached_ors_leg(cpath, single[0])
            idx = end

    final_legs: list[RoutedLeg] = []
    for i in range(n_legs):
        prof, straight_mi, implied_mph, _snap_r = leg_specs[i]
        leg = results[i]

        def _is_wild_detour(candidate: RoutedLeg | None) -> bool:
            """Return ``True`` if ``candidate`` exceeds the straight-line detour guard."""
            if candidate is None or not candidate.routed:
                return False
            if straight_mi < 0.05:
                return False
            return (m_to_mi(candidate.distance_m) / straight_mi) > pg.max_detour_ratio

        failed_or_detour = (leg is None) or _is_wild_detour(leg)
        if failed_or_detour and pg.profile == "auto" and prof == "foot-hiking" and implied_mph >= 4.0:
            drv_cpath = _leg_cache_path(pg.cache_dir, "driving-car", stops[i], stops[i + 1], pg.snap_radius_drive_m)
            retry_leg = _load_cached_ors_leg(drv_cpath, "driving-car")
            if retry_leg is None and not offline and api_key:
                single = _request_ors_batch([stops[i], stops[i + 1]], "driving-car", pg.snap_radius_drive_m, api_key)
                if single and len(single) == 1:
                    retry_leg = single[0]
                    _save_cached_ors_leg(drv_cpath, retry_leg)
            if retry_leg is not None and not _is_wild_detour(retry_leg):
                leg = retry_leg
                failed_or_detour = False

        if failed_or_detour or leg is None:
            if leg is not None and (not leg.routed) and leg.fallback_reason:
                final_legs.append(leg)
                continue
            if leg is not None and _is_wild_detour(leg):
                ratio = m_to_mi(leg.distance_m) / max(1e-6, straight_mi)
                reason = f"detour {ratio:.1f}x > {pg.max_detour_ratio:.1f}x"
            elif offline:
                reason = "not in offline cache"
            else:
                reason = f"no OSM {prof} route found"
            final_legs.append(_make_breadcrumb_leg(stops[i], stops[i + 1], reason=reason))
        else:
            final_legs.append(leg)

    return final_legs


# =============================================================================
# Stage 5: 3-Tier Elevation Enrichment (3DEP DEM -> ORS -> EXIF)
# =============================================================================

_bilinear_sample_dem_ft = bilinear_sample_dem_ft


def _enrich_elevations_3dep(
    pts: list[TrackPointRec],
    cfg: CairnConfig,
    offline: bool = False,
) -> int:
    """Populate ``ele_m`` from cached chunked USGS 3DEP 10m DEMs (zero GDAL)."""
    if not pts or not coords_in_us_3dep_bounds([(p.lat, p.lon) for p in pts]):
        return 0

    chunks: list[list[TrackPointRec]] = []
    cur_chunk: list[TrackPointRec] = []
    min_lat = max_lat = min_lon = max_lon = 0.0

    for pt in pts:
        if not cur_chunk:
            cur_chunk = [pt]
            min_lat = max_lat = pt.lat
            min_lon = max_lon = pt.lon
            continue
        cand_min_lat = min(min_lat, pt.lat)
        cand_max_lat = max(max_lat, pt.lat)
        cand_min_lon = min(min_lon, pt.lon)
        cand_max_lon = max(max_lon, pt.lon)
        diag_mi = m_to_mi(haversine_m(cand_min_lat, cand_min_lon, cand_max_lat, cand_max_lon))
        if diag_mi > 12.0 and len(chunks) < 18:
            chunks.append(cur_chunk)
            cur_chunk = [pt]
            min_lat = max_lat = pt.lat
            min_lon = max_lon = pt.lon
        else:
            cur_chunk.append(pt)
            min_lat, max_lat = cand_min_lat, cand_max_lat
            min_lon, max_lon = cand_min_lon, cand_max_lon
    if cur_chunk:
        chunks.append(cur_chunk)

    filled = 0
    for chunk in chunks:
        lonlats = [(p.lon, p.lat) for p in chunk]
        bounds = compute_framed_mercator_bounds(lonlats, aspect_w_over_h=1.5, pad_frac=0.12, min_span_mi=0.35)
        dem_ft = fetch_cached_dem_grid(
            bounds,
            panel_w_px=420,
            panel_h_px=280,
            cache_dir=cfg.maps.tile_cache_dir,
            offline=offline,
            max_dim=420,
        )
        if dem_ft is None:
            continue
        for pt in chunk:
            val_m = _bilinear_sample_dem_ft(dem_ft, bounds, pt.lat, pt.lon)
            if val_m is not None:
                pt.ele_m = val_m
                filled += 1
    return filled


def _enrich_elevations_ors(
    pts: list[TrackPointRec],
    cfg: CairnConfig,
    api_key: str | None,
    offline: bool = False,
) -> int:
    """Populate missing ``ele_m`` values via HeiGIT ``openelevationservice/v0/line`` (cached on disk)."""
    missing_indices = [i for i, p in enumerate(pts) if p.ele_m is None]
    if not missing_indices:
        return 0

    filled = 0
    cache_root = cfg.photo_gpx.cache_dir / "elevation"

    for start in range(0, len(missing_indices), 200):
        batch_idx = missing_indices[start : start + 200]
        coords = [[round(pts[i].lon, 6), round(pts[i].lat, 6)] for i in batch_idx]
        coords_req = [coords[0], coords[0]] if len(coords) == 1 else coords

        digest = hashlib.sha1(json.dumps(coords_req).encode("utf-8")).hexdigest()[:18]
        cpath = cache_root / f"{digest}.json"

        eles: list[float] | None = None
        if cpath.is_file():
            try:
                eles = json.loads(cpath.read_text(encoding="utf-8"))
            except Exception:
                eles = None

        if eles is None and not offline and api_key:
            payload = {
                "format_in": "polyline",
                "format_out": "polyline",
                "geometry": coords_req,
            }
            resp = _ors_post_json(ORS_ELEVATION_LINE_URL, payload, api_key)
            raw_geom = (resp or {}).get("geometry")
            if isinstance(raw_geom, list) and len(raw_geom) >= len(batch_idx):
                parsed = [float(c[2]) for c in raw_geom[: len(batch_idx)] if len(c) >= 3 and c[2] is not None]
                if len(parsed) == len(batch_idx):
                    eles = parsed
                    try:
                        cpath.parent.mkdir(parents=True, exist_ok=True)
                        cpath.write_text(json.dumps(eles), encoding="utf-8")
                    except OSError:
                        pass

        if eles and len(eles) == len(batch_idx):
            for i, ele_m in zip(batch_idx, eles):
                pts[i].ele_m = ele_m
                filled += 1

    return filled


def _fill_linear_missing_elevations(pts: list[TrackPointRec]) -> None:
    """Linearly interpolate any remaining ``None`` elevations between valid neighbors."""
    valid_indices = [i for i, p in enumerate(pts) if p.ele_m is not None]
    if not valid_indices or len(valid_indices) == len(pts):
        return

    first_i, last_i = valid_indices[0], valid_indices[-1]
    for i in range(0, first_i):
        pts[i].ele_m = pts[first_i].ele_m
    for i in range(last_i + 1, len(pts)):
        pts[i].ele_m = pts[last_i].ele_m

    for a_pos in range(len(valid_indices) - 1):
        i0 = valid_indices[a_pos]
        i1 = valid_indices[a_pos + 1]
        if i1 - i0 <= 1:
            continue
        e0 = pts[i0].ele_m
        e1 = pts[i1].ele_m
        if e0 is None or e1 is None:
            continue
        cum = [0.0]
        for k in range(i0, i1):
            cum.append(cum[-1] + haversine_m(pts[k].lat, pts[k].lon, pts[k + 1].lat, pts[k + 1].lon))
        total_d = cum[-1]
        for k in range(i0 + 1, i1):
            frac = (cum[k - i0] / total_d) if total_d > 0.0 else ((k - i0) / (i1 - i0))
            pts[k].ele_m = e0 + frac * (e1 - e0)


def enrich_track_elevations(
    pts: list[TrackPointRec],
    cfg: CairnConfig,
    api_key: str | None,
    offline: bool = False,
) -> str:
    """Apply configured 3-tier elevation enrichment (``auto``, ``3dep``, ``ors``, ``exif``, ``none``)."""
    src_mode = cfg.photo_gpx.elevation_source
    if src_mode == "none":
        for p in pts:
            p.ele_m = None
        return "none"

    if src_mode == "exif":
        _fill_linear_missing_elevations(pts)
        return "exif"

    if src_mode == "3dep":
        n_3dep = _enrich_elevations_3dep(pts, cfg, offline=offline)
        _fill_linear_missing_elevations(pts)
        return "3dep" if n_3dep > 0 else "exif"

    if src_mode == "ors":
        already = sum(1 for p in pts if p.ele_m is not None)
        n_ors = _enrich_elevations_ors(pts, cfg, api_key, offline=offline)
        _fill_linear_missing_elevations(pts)
        return "ors" if (already > 0 or n_ors > 0) else "exif"

    preexisting = [p.ele_m for p in pts]
    n_3dep = _enrich_elevations_3dep(pts, cfg, offline=offline)
    if n_3dep >= max(1, int(len(pts) * 0.6)):
        _fill_linear_missing_elevations(pts)
        return "3dep"

    for p, prev_e in zip(pts, preexisting):
        if p.ele_m is None and prev_e is not None:
            p.ele_m = prev_e

    n_ors = _enrich_elevations_ors(pts, cfg, api_key, offline=offline)
    _fill_linear_missing_elevations(pts)
    if n_3dep > 0:
        return "3dep+ors" if n_ors > 0 else "3dep+exif"
    if n_ors > 0 or any(e is not None for e in preexisting):
        return "ors" if (cfg.photo_gpx.mode == "routed" or n_ors > 0) else "exif"
    return "none"


# =============================================================================
# Stage 6: Monotonic Sub-Second Timestamp Interpolation (Tobler & ORS Duration)
# =============================================================================

def _tobler_speed_mps(grade: float) -> float:
    """Return Tobler's Hiking Function walking speed (m/s) for slope ``grade = dz / dx``."""
    g = max(-0.65, min(0.65, grade))
    kmh = 6.0 * math.exp(-3.5 * abs(g + 0.05))
    return max(0.15, kmh / 3.6)


def interpolate_leg_timestamps(
    leg: RoutedLeg,
    t_start_utc: datetime,
    t_end_utc: datetime,
) -> list[datetime]:
    """Assign realistic, monotonic timestamps to every vertex in ``leg.coords``."""
    n = len(leg.coords)
    if n == 0:
        return []
    if n == 1:
        return [t_start_utc]
    if n == 2:
        return [t_start_utc, t_end_utc]

    t0 = t_start_utc.timestamp()
    t1 = max(t0 + 0.01 * (n - 1), t_end_utc.timestamp())
    span_sec = t1 - t0

    seg_d = [
        haversine_m(leg.coords[i][0], leg.coords[i][1], leg.coords[i + 1][0], leg.coords[i + 1][1])
        for i in range(n - 1)
    ]

    seg_w = [0.0] * (n - 1)
    used_ors_steps = False

    if leg.profile == "driving-car" and leg.steps:
        for st in leg.steps:
            i0, i1 = int(st["i0"]), int(st["i1"])
            dur = float(st.get("duration_sec") or 0.0)
            if i1 <= i0 or dur <= 0.0:
                continue
            step_len = sum(seg_d[i0:i1])
            count = i1 - i0
            for k in range(i0, i1):
                frac = (seg_d[k] / step_len) if step_len > 0.0 else (1.0 / count)
                seg_w[k] = max(seg_w[k], dur * frac)
        used_ors_steps = sum(seg_w) > 0.0

    if not used_ors_steps:
        for i in range(n - 1):
            d_m = seg_d[i]
            if leg.profile == "foot-hiking":
                e0, e1 = leg.coords[i][2], leg.coords[i + 1][2]
                grade = ((e1 - e0) / max(1.0, d_m)) if (e0 is not None and e1 is not None and d_m >= 1.0) else 0.0
                spd = _tobler_speed_mps(grade)
                seg_w[i] = max(0.05, d_m / spd)
            else:
                seg_w[i] = max(0.05, d_m)

    total_w = sum(seg_w)
    if total_w <= 0.0:
        seg_w = [1.0] * (n - 1)
        total_w = float(n - 1)

    cum_w = 0.0
    out_times = [datetime.fromtimestamp(t0, tz=timezone.utc)]
    for i in range(n - 1):
        cum_w += seg_w[i]
        ts = t0 + (cum_w / total_w) * span_sec
        out_times.append(datetime.fromtimestamp(ts, tz=timezone.utc))
    out_times[-1] = datetime.fromtimestamp(t1, tz=timezone.utc)
    return out_times


def enforce_strict_monotonic_timestamps(pts: list[TrackPointRec], min_step_sec: float = 0.01) -> None:
    """Guarantee every consecutive trackpoint timestamp increases by >= ``min_step_sec``."""
    if len(pts) < 2:
        return
    prev_ts = pts[0].time_utc.timestamp()
    for pt in pts[1:]:
        cur_ts = pt.time_utc.timestamp()
        if cur_ts <= prev_ts:
            cur_ts = prev_ts + min_step_sec
            pt.time_utc = datetime.fromtimestamp(cur_ts, tz=timezone.utc)
        prev_ts = cur_ts


def assemble_day_trackpoints(
    stops: list[PhotoStop],
    legs: list[RoutedLeg] | None,
    cfg: CairnConfig,
) -> list[TrackPointRec]:
    """Combine stops and optional routed legs into a flat, monotonically timestamped track."""
    if not stops:
        return []

    min_dwell = cfg.photo_gpx.min_dwell_sec
    pts: list[TrackPointRec] = []

    if len(stops) == 1:
        s = stops[0]
        pts.append(TrackPointRec(s.lat, s.lon, s.ele_exif_m, s.t_arrive_utc))
        if s.dwell_sec >= min_dwell:
            pts.append(TrackPointRec(s.lat, s.lon, s.ele_exif_m, s.t_depart_utc))
        enforce_strict_monotonic_timestamps(pts)
        return pts

    if legs is None:
        for s in stops:
            pts.append(TrackPointRec(s.lat, s.lon, s.ele_exif_m, s.t_arrive_utc))
            if s.dwell_sec >= min_dwell:
                pts.append(TrackPointRec(s.lat, s.lon, s.ele_exif_m, s.t_depart_utc))
        enforce_strict_monotonic_timestamps(pts)
        return pts

    for i, stop in enumerate(stops):
        if i == 0 and stop.dwell_sec >= min_dwell:
            pts.append(TrackPointRec(stop.lat, stop.lon, stop.ele_exif_m, stop.t_arrive_utc))
        if i < len(legs):
            leg = legs[i]
            next_stop = stops[i + 1]
            leg_times = interpolate_leg_timestamps(leg, stop.t_depart_utc, next_stop.t_arrive_utc)

            for v_idx, ((lat, lon, ele_m), t_utc) in enumerate(zip(leg.coords, leg_times)):
                if v_idx == 0 and pts and (
                    haversine_m(pts[-1].lat, pts[-1].lon, lat, lon) < 1.0
                    and abs((t_utc - pts[-1].time_utc).total_seconds()) < min_dwell
                ):
                    continue
                pts.append(TrackPointRec(lat, lon, ele_m, t_utc))

            if next_stop.dwell_sec >= min_dwell:
                end_ele = leg.coords[-1][2] if leg.coords[-1][2] is not None else next_stop.ele_exif_m
                pts.append(TrackPointRec(next_stop.lat, next_stop.lon, end_ele, next_stop.t_depart_utc))

    enforce_strict_monotonic_timestamps(pts)
    return pts


# =============================================================================
# Stage 7: Overwrite Safeguards & GPX 1.1 Serialization
# =============================================================================

def inspect_existing_gpx_for_date(
    out_dir: Path,
    date_str: str,
    cfg: CairnConfig,
) -> tuple[list[Path], list[Path]]:
    """Return ``(recorded_gpx_files, photo_gpx_files)`` already covering ``date_str``."""
    if not out_dir.exists():
        return [], []

    recorded: list[Path] = []
    synthetic: list[Path] = []

    for gf in sorted(out_dir.glob("*.gpx")):
        fn_date = _extract_date_from_name(gf.name)
        matches_date = (fn_date == date_str)
        if not matches_date and fn_date is None:
            try:
                import gpxpy

                with gf.open("r", encoding="utf-8", errors="replace") as f:
                    parsed = gpxpy.parse(f)
                for trk in parsed.tracks:
                    for seg in trk.segments:
                        for pt in seg.points:
                            if pt.time is not None:
                                dt_utc = (
                                    pt.time.astimezone(timezone.utc)
                                    if pt.time.tzinfo
                                    else pt.time.replace(tzinfo=timezone.utc)
                                )
                                if dt_utc.astimezone(cfg.trip.tz).strftime("%Y-%m-%d") == date_str:
                                    matches_date = True
                                break
                        if matches_date:
                            break
                    if matches_date:
                        break
            except (OSError, ValueError):
                continue

        if matches_date:
            if gf.name.lower().startswith("photo-"):
                synthetic.append(gf)
            else:
                recorded.append(gf)

    return recorded, synthetic


def write_synthesized_gpx(
    date_str: str,
    pts: list[TrackPointRec],
    stops: list[PhotoStop],
    out_path: Path,
    mode: str,
    profile_summary: str,
    ele_summary: str,
    fallback_legs: int,
    cfg: CairnConfig,
    custom_title: str | None = None,
    used_timeline: bool = False,
) -> Path:
    """Serialize synthesized trackpoints and provenance metadata into valid GPX 1.1."""
    import gpxpy.gpx

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "cairn-log photos_to_gpx.py"

    display_title = custom_title or (
        f"{date_str} Photo Routed Track" if mode == "routed" else f"{date_str} Photo Breadcrumb Track"
    )
    gpx.name = display_title
    n_photo_stops = sum(1 for s in stops if s.source == "photo")
    n_fused_stops = sum(1 for s in stops if s.source == "photo+timeline")
    n_tl_stops = sum(1 for s in stops if s.source == "timeline")
    if used_timeline:
        src_phrase = "geotagged photos + Google Timeline" if (n_photo_stops + n_fused_stops) > 0 else "Google Timeline"
        stop_detail = f"{len(stops)} [photo={n_photo_stops}, fused={n_fused_stops}, timeline={n_tl_stops}]"
    else:
        src_phrase = "geotagged photos"
        stop_detail = str(len(stops))

    gpx.description = (
        f"Synthesized from {src_phrase} (mode={mode}; profile={profile_summary}; "
        f"elevation={ele_summary}; stops={stop_detail}; fallback_legs={fallback_legs})"
    )
    gpx.keywords = f"cairn-log,photo-gpx,{mode}" + (",google-timeline" if used_timeline else "")

    trk = gpxpy.gpx.GPXTrack(name=display_title, description=gpx.description)
    seg = gpxpy.gpx.GPXTrackSegment()
    for pt in pts:
        seg.points.append(
            gpxpy.gpx.GPXTrackPoint(
                latitude=round(pt.lat, 7),
                longitude=round(pt.lon, 7),
                elevation=round(pt.ele_m, 2) if pt.ele_m is not None else None,
                time=pt.time_utc,
            )
        )
    trk.segments.append(seg)
    gpx.tracks.append(trk)

    if cfg.photo_gpx.include_stop_waypoints:
        tz_lbl = cfg.trip.tz_label
        for idx, s in enumerate(stops, start=1):
            t0_loc = s.t_arrive_utc.astimezone(cfg.trip.tz)
            t1_loc = s.t_depart_utc.astimezone(cfg.trip.tz)
            time_note = (
                f"{t0_loc:%H:%M}–{t1_loc:%H:%M} {tz_lbl}"
                if s.dwell_sec >= 60.0
                else f"{t0_loc:%H:%M} {tz_lbl}"
            )
            if s.filenames:
                wpt_desc = f"{s.photo_count} photo(s)"
                if s.timeline_count:
                    wpt_desc += f" + {s.timeline_count} Timeline pt(s)"
                wpt_desc += f" | {time_note} | {s.filenames[0]}"
            else:
                lbl_note = f" | {s.note}" if s.note else ""
                wpt_desc = f"Timeline stop ({s.timeline_count} pt(s)) | {time_note}{lbl_note}"
            gpx.waypoints.append(
                gpxpy.gpx.GPXWaypoint(
                    latitude=round(s.lat, 7),
                    longitude=round(s.lon, 7),
                    elevation=round(s.ele_exif_m, 2) if s.ele_exif_m is not None else None,
                    name=f"Stop {idx:02d}",
                    description=wpt_desc,
                )
            )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(gpx.to_xml(version="1.1"), encoding="utf-8")
    return out_path


# =============================================================================
# CLI & Orchestration Entry Point
# =============================================================================

def select_photo_dates(
    all_dates: list[str],
    day_args: list[str] | None,
    run_all: bool,
    cfg: CairnConfig,
) -> list[str]:
    """Resolve ``--day`` / ``--all`` / ``trip.default_days`` selectors against discovered photo dates."""
    if run_all:
        return all_dates

    selectors = day_args if day_args else cfg.trip.default_days
    if selectors is None:
        return all_dates

    by_num = {str(idx): d for idx, d in enumerate(all_dates, start=1)}
    date_set = set(all_dates)
    selected: list[str] = []
    seen: set[str] = set()

    for sel in selectors:
        s = sel.strip()
        key = s.lstrip("0") or "0"
        match = s if s in date_set else by_num.get(key)
        if not match:
            avail = ", ".join(f"{i} ({d})" for i, d in enumerate(all_dates, start=1))
            raise ValueError(f"Unknown day selector '{sel}'. Available photo dates: {avail}")
        if match not in seen:
            selected.append(match)
            seen.add(match)
    return selected


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``synth`` subcommand arguments onto ``parser``."""
    parser.add_argument(
        "--photos-dir",
        type=Path,
        default=None,
        help="Override paths.photos_dir (directory or path to a sources.yml manifest).",
    )
    tl_group = parser.add_mutually_exclusive_group()
    tl_group.add_argument(
        "--timeline",
        type=Path,
        default=None,
        help="Path to exported Google Timeline JSON (Android Timeline.json, iOS location-history.json, or Takeout).",
    )
    tl_group.add_argument(
        "--no-timeline",
        action="store_true",
        help="Disable Google Timeline fusion even if a Timeline.json file exists.",
    )
    parser.add_argument(
        "--timeline-max-accuracy",
        type=float,
        default=None,
        help="Override photo_gpx.timeline_max_accuracy_m (meters; default 100).",
    )
    parser.add_argument(
        "--no-raw-signals",
        action="store_true",
        help="Ignore Android rawSignals pings and use only semanticSegments (visit, timelinePath, activity).",
    )
    clip_group = parser.add_mutually_exclusive_group()
    clip_group.add_argument(
        "--clip-to-photos",
        nargs="?",
        const=30.0,
        default=None,
        type=float,
        metavar="MIN",
        help="Clip Google Timeline points/visits to [first_photo - MIN, last_photo + MIN] (default: 30 min).",
    )
    clip_group.add_argument(
        "--no-clip-to-photos",
        action="store_true",
        help="Disable photo-window Timeline clipping even if configured in config.yml/trip.yml.",
    )
    parser.add_argument(
        "--time-window",
        type=str,
        default=None,
        metavar="HH:MM-HH:MM",
        help="Clip Google Timeline to an explicit local time window (e.g., '08:30-16:30'; overrides --clip-to-photos).",
    )
    parser.add_argument(
        "--day",
        nargs="+",
        help="Day number(s) (e.g., 1 2) or ISO date(s) (e.g., 2026-11-22) to generate.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Generate GPX files for all discovered geotagged photo dates.",
    )
    parser.add_argument(
        "--mode",
        choices=("breadcrumb", "routed"),
        default=None,
        help="Override photo_gpx.mode (breadcrumb = offline point-to-point; routed = ORS v2).",
    )
    parser.add_argument(
        "--profile",
        choices=("auto", "hike", "drive"),
        default=None,
        help="Override photo_gpx.profile for routed mode (auto, hike, drive).",
    )
    parser.add_argument(
        "--elevation",
        choices=("auto", "3dep", "ors", "exif", "none"),
        default=None,
        help="Override photo_gpx.elevation_source (auto, 3dep, ors, exif, none).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Override photo_gpx.output_dir (default: active trip's gpx/ folder).",
    )
    parser.add_argument(
        "--title",
        type=str,
        default=None,
        help="Optional route title / filename slug suffix (e.g., 'chiricahua-national-monument').",
    )
    parser.add_argument(
        "--waypoints",
        action="store_true",
        help="Embed Stop 01..NN <wpt> markers inside generated GPX files.",
    )
    parser.add_argument(
        "--ors-key",
        type=str,
        default=None,
        help="Explicit OpenRouteService API key (otherwise reads OPENROUTESERVICE_API_KEY or credentials/ors_api_key.txt).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing photo-YYYYMMDD-*.gpx files (or bypass recorded-GPX date guard).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use cached ORS routes & 3DEP DEMs only (never make network requests).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview detected stops, inferred profiles, and target paths without writing files or calling ORS.",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI options for photo-to-GPX synthesis."""
    parser = argparse.ArgumentParser(
        description=(
            "Synthesize daily GPX 1.1 tracks from geotagged photos in breadcrumb "
            "(offline zero-key) or OpenRouteService routed mode with elevation."
        )
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Execute photo-to-GPX synthesis using parsed CLI args and optional pre-loaded config."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))

    from dataclasses import replace

    cfg = replace(
        cfg,
        paths=replace(
            cfg.paths,
            photos_dir=args.photos_dir if args.photos_dir is not None else cfg.paths.photos_dir,
            timeline_json=(
                None
                if args.no_timeline
                else (args.timeline if args.timeline is not None else cfg.paths.timeline_json)
            ),
        ),
        photo_gpx=replace(
            cfg.photo_gpx,
            mode=args.mode if args.mode is not None else cfg.photo_gpx.mode,
            profile=args.profile if args.profile is not None else cfg.photo_gpx.profile,
            elevation_source=args.elevation if args.elevation is not None else cfg.photo_gpx.elevation_source,
            output_dir=args.out_dir if args.out_dir is not None else cfg.photo_gpx.output_dir,
            include_stop_waypoints=True if args.waypoints else cfg.photo_gpx.include_stop_waypoints,
            timeline_max_accuracy_m=(
                args.timeline_max_accuracy
                if args.timeline_max_accuracy is not None
                else cfg.photo_gpx.timeline_max_accuracy_m
            ),
            timeline_include_raw_signals=(
                False if args.no_raw_signals else cfg.photo_gpx.timeline_include_raw_signals
            ),
            timeline_clip_to_photos_min=(
                None
                if args.no_clip_to_photos
                else (
                    args.clip_to_photos
                    if args.clip_to_photos is not None
                    else cfg.photo_gpx.timeline_clip_to_photos_min
                )
            ),
        ),
    )
    if cfg.photo_gpx.timeline_clip_to_photos_min is not None and cfg.photo_gpx.timeline_clip_to_photos_min < 0.0:
        raise ValueError("--clip-to-photos minutes must be >= 0.")

    pg = cfg.photo_gpx
    api_key = resolve_ors_api_key(args.ors_key, cfg)

    if pg.mode == "routed" and not api_key and not args.dry_run and not args.offline:
        raise ValueError(
            "OpenRouteService API key is required for --mode routed.\n\n"
            "One-time free setup (no credit card required; 2,000 routes/day):\n"
            "  1. Sign up free at https://account.heigit.org/ and generate a Basic API key.\n"
            f"  2. Save the key to: {cfg.paths.ors_api_key_path or 'credentials/ors_api_key.txt'}\n"
            "     (or set the OPENROUTESERVICE_API_KEY environment variable, or pass --ors-key).\n"
            "  (Tip: Run with --mode breadcrumb for zero-key offline tracks, or --dry-run to preview.)"
        )

    print("=" * 96)
    print(
        f"CAIRN-LOG :: PHOTO-TO-GPX SYNTHESIZER  "
        f"(mode={pg.mode}, profile={pg.profile}, ele={pg.elevation_source}, "
        f"out={pg.output_dir}, dry_run={args.dry_run})"
    )
    print("=" * 96)

    # Resolve optional Google Timeline JSON path (explicit --timeline must exist)
    timeline_path: Path | None = None
    if args.timeline is not None:
        if not args.timeline.exists():
            raise FileNotFoundError(f"Google Timeline JSON not found: {args.timeline.resolve()}")
        timeline_path = args.timeline
    elif (not args.no_timeline) and cfg.paths.timeline_json is not None and cfg.paths.timeline_json.exists():
        timeline_path = cfg.paths.timeline_json

    try:
        photos_by_date, reassigned = discover_geotagged_photos_by_date(cfg)
    except FileNotFoundError:
        if timeline_path is None:
            raise
        photos_by_date, reassigned = {}, 0

    if reassigned:
        print(
            f"Global {cfg.trip.tz_label} re-bucketing reassigned {reassigned} midnight-rollover photo(s)."
        )

    # Determine initial target dates (allow explicit ISO dates from --day even on photo-free Timeline days)
    explicit_iso_days = {
        s.strip() for s in (args.day or []) if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", s.strip())
    }
    photo_dates = sorted(photos_by_date.keys())

    timeline_res: TimelineLoadResult | None = None
    if timeline_path is not None:
        if pg.timeline_allow_photo_free_days and not photo_dates and not explicit_iso_days:
            pre_filter: set[str] | None = None
        elif photo_dates or explicit_iso_days:
            # Filter huge multi-year Timeline.json strictly to candidate trip dates
            pre_filter = set(photo_dates) | explicit_iso_days
        else:
            pre_filter = None

        timeline_res = load_google_timeline(
            timeline_path,
            local_tz=cfg.trip.tz,
            target_dates=pre_filter,
            include_raw_signals=pg.timeline_include_raw_signals,
            max_accuracy_m=pg.timeline_max_accuracy_m,
        )
        fmt_str = ", ".join(timeline_res.formats_detected) or "unknown"
        drop_note = (
            f"; filtered {timeline_res.raw_dropped_accuracy + timeline_res.raw_dropped_source} coarse/cell raw fix(es)"
            if (timeline_res.raw_dropped_accuracy + timeline_res.raw_dropped_source) > 0
            else ""
        )
        print(
            f"Timeline     : {timeline_res.source_path} ({fmt_str} | "
            f"{len(timeline_res.days_by_date)} matched date(s), "
            f"{timeline_res.total_points_kept} breadcrumb/raw pt(s), "
            f"{timeline_res.total_visits_kept} visit(s), "
            f"{timeline_res.total_activities_kept} activit(ies){drop_note})"
        )

    candidate_dates_set = set(photo_dates)
    if timeline_res is not None:
        if pg.timeline_allow_photo_free_days or not photo_dates:
            candidate_dates_set |= set(timeline_res.days_by_date.keys())
        elif explicit_iso_days:
            candidate_dates_set |= (explicit_iso_days & set(timeline_res.days_by_date.keys()))

    all_dates = sorted(candidate_dates_set)
    if not all_dates:
        print(f"No geotagged, timestamped photos found under {cfg.paths.photos_dir.resolve()}.")
        return 1

    target_dates = select_photo_dates(all_dates, args.day, args.all, cfg)
    if not target_dates:
        print("No matching photo dates selected.")
        return 1

    written_count = 0
    skipped_count = 0

    for date_str in target_dates:
        raw_photos = photos_by_date.get(date_str, [])
        clean_photos, teleports = filter_gps_teleports(raw_photos, pg.teleport_speed_mph)

        day_tl: TimelineDayData | None = (
            timeline_res.days_by_date.get(date_str) if timeline_res is not None else None
        )

        # Resolve optional Timeline clip window (--time-window overrides --clip-to-photos)
        tl_window_utc: tuple[datetime, datetime] | None = None
        tl_window_label: str | None = None
        if day_tl is not None:
            if args.time_window:
                tl_window_utc = parse_local_time_window(args.time_window, date_str, cfg.trip.tz)
                w0_l = tl_window_utc[0].astimezone(cfg.trip.tz)
                w1_l = tl_window_utc[1].astimezone(cfg.trip.tz)
                tl_window_label = f"{w0_l:%H:%M}–{w1_l:%H:%M} {cfg.trip.tz_label} (--time-window)"
            elif pg.timeline_clip_to_photos_min is not None and clean_photos:
                pad_delta = timedelta(minutes=pg.timeline_clip_to_photos_min)
                day_lo_utc = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=cfg.trip.tz).astimezone(timezone.utc)
                day_hi_utc = (
                    datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=cfg.trip.tz)
                    + timedelta(days=1)
                    - timedelta(seconds=1)
                ).astimezone(timezone.utc)
                w0_u = max(day_lo_utc, clean_photos[0]["time_utc"] - pad_delta)
                w1_u = min(day_hi_utc, clean_photos[-1]["time_utc"] + pad_delta)
                tl_window_utc = (w0_u, w1_u)
                w0_l = w0_u.astimezone(cfg.trip.tz)
                w1_l = w1_u.astimezone(cfg.trip.tz)
                tl_window_label = f"{w0_l:%H:%M}–{w1_l:%H:%M} {cfg.trip.tz_label} (photos ±{pg.timeline_clip_to_photos_min:g}m)"

        tl_pts, tl_stats = select_timeline_points_for_fusion(
            clean_photos, day_tl, cfg, window_utc=tl_window_utc
        )
        day_activities = (
            filter_timeline_activities_to_window(day_tl.activities, tl_window_utc)
            if day_tl is not None
            else None
        )
        used_timeline = bool(tl_pts) or bool(day_activities)

        stops = collapse_photo_stops(clean_photos, pg.stop_radius_ft, timeline_points=tl_pts)
        if not stops:
            print(f"\nDATE {date_str}  |  [SKIP] No usable photo or Timeline coordinates found.")
            skipped_count += 1
            continue

        compact_date = date_str.replace("-", "")
        slug = _slugify(args.title) if args.title else pg.mode
        out_path = pg.output_dir / f"photo-{compact_date}-{slug}.gpx"

        recorded_existing, photo_existing = inspect_existing_gpx_for_date(pg.output_dir, date_str, cfg)

        n_legs = max(0, len(stops) - 1)
        leg_profiles = [
            classify_leg_profile(stops[i], stops[i + 1], cfg, timeline_activities=day_activities)[0]
            for i in range(n_legs)
        ]
        n_hike_legs = sum(1 for p in leg_profiles if p == "foot-hiking")
        n_drive_legs = sum(1 for p in leg_profiles if p == "driving-car")
        n_air_legs = sum(1 for p in leg_profiles if p == "breadcrumb")
        straight_total_mi = sum(
            m_to_mi(haversine_m(stops[i].lat, stops[i].lon, stops[i + 1].lat, stops[i + 1].lon))
            for i in range(n_legs)
        )

        t0_loc = stops[0].t_arrive_utc.astimezone(cfg.trip.tz)
        t1_loc = stops[-1].t_depart_utc.astimezone(cfg.trip.tz)
        dur_str = format_duration((stops[-1].t_depart_utc - stops[0].t_arrive_utc).total_seconds())

        n_p_only = sum(1 for s in stops if s.source == "photo")
        n_fused = sum(1 for s in stops if s.source == "photo+timeline")
        n_t_only = sum(1 for s in stops if s.source == "timeline")
        tl_hdr = (
            f" + {len(tl_pts)} Timeline pt(s) -> {len(stops)} stop(s) "
            f"[photo={n_p_only}, fused={n_fused}, timeline={n_t_only}]"
            if used_timeline
            else f" -> {len(stops)} stop(s)"
        )

        print(
            f"\nDATE {date_str}  |  {len(raw_photos)} geotagged photo(s){tl_hdr}  |  "
            f"{t0_loc:%H:%M}–{t1_loc:%H:%M} {cfg.trip.tz_label} ({dur_str})"
        )
        if teleports:
            print(f"  [FILTER] Dropped {len(teleports)} single-frame GPS teleport glitch(es): {[p['filename'] for p in teleports]}")
        if day_tl is not None:
            tl_notes = [
                f"kept={tl_stats['kept_points']} pt(s)",
                f"suppressed_near_photo={tl_stats['suppressed_near_photo']}",
                f"visits_used={tl_stats['visits_added']}",
                f"activities={len(day_activities or [])}",
            ]
            if tl_window_label:
                tl_notes.append(f"window={tl_window_label}")
            if tl_stats["clipped_points"] or tl_stats["clipped_visits"]:
                tl_notes.append(
                    f"clipped={tl_stats['clipped_points']} pt(s)/{tl_stats['clipped_visits']} visit(s)"
                )
            if tl_stats["visits_skipped_roaming"]:
                tl_notes.append(f"broad_visits_skipped={tl_stats['visits_skipped_roaming']}")
            if tl_stats["teleports_dropped"]:
                tl_notes.append(f"tl_spikes_dropped={tl_stats['teleports_dropped']}")
            print(f"  Timeline : {', '.join(tl_notes)}")
        if pg.mode == "routed" and n_legs > 0:
            air_s = f", air/chord={n_air_legs}" if n_air_legs else ""
            print(
                f"  Legs     : {n_legs} total (hike={n_hike_legs}, drive={n_drive_legs}{air_s}; "
                f"straight-line={straight_total_mi:.2f} mi)"
            )
        else:
            print(f"  Breadcr. : {n_legs} point-to-point chord(s), straight-line={straight_total_mi:.2f} mi")

        if recorded_existing and not args.force:
            names = ", ".join(p.name for p in recorded_existing)
            print(
                f"  [SKIP] Recorded GPX already exists for {date_str}: {names} "
                "(pass --force to generate alongside it)."
            )
            skipped_count += 1
            continue

        if photo_existing and not args.force:
            names = ", ".join(p.name for p in photo_existing)
            print(
                f"  [SKIP] Photo-derived GPX already exists for {date_str}: {names} "
                "(pass --force to replace)."
            )
            skipped_count += 1
            continue

        if args.dry_run:
            print(f"  [DRY-RUN] Would write -> {out_path}")
            continue

        fallback_legs = 0
        if pg.mode == "routed" and len(stops) >= 2:
            legs = route_stops_ors(
                stops,
                cfg,
                api_key=api_key,
                offline=args.offline,
                timeline_activities=day_activities,
            )
            fallback_legs = sum(1 for lg in legs if not lg.routed)
            for idx_lg, lg in enumerate(legs, start=1):
                if not lg.routed and lg.fallback_reason:
                    print(f"  [FALLBACK] Leg {idx_lg:02d} degraded to breadcrumb ({lg.fallback_reason})")
            used_profs = sorted({lg.profile for lg in legs if lg.routed})
            profile_summary = "+".join(used_profs) if used_profs else "breadcrumb-fallback"
            track_pts = assemble_day_trackpoints(stops, legs, cfg)
        else:
            profile_summary = "breadcrumb"
            track_pts = assemble_day_trackpoints(stops, None, cfg)

        ele_used = enrich_track_elevations(track_pts, cfg, api_key=api_key, offline=args.offline)

        if args.force and photo_existing:
            for stale in photo_existing:
                if stale.resolve() != out_path.resolve():
                    stale.unlink(missing_ok=True)
                    print(f"  [CLEAN] Removed stale {stale.name}")

        write_synthesized_gpx(
            date_str=date_str,
            pts=track_pts,
            stops=stops,
            out_path=out_path,
            mode=pg.mode,
            profile_summary=profile_summary,
            ele_summary=ele_used,
            fallback_legs=fallback_legs,
            cfg=cfg,
            custom_title=args.title,
            used_timeline=used_timeline,
        )

        gen_mi = sum(
            m_to_mi(haversine_m(track_pts[j].lat, track_pts[j].lon, track_pts[j + 1].lat, track_pts[j + 1].lon))
            for j in range(len(track_pts) - 1)
        )
        written_count += 1
        print(
            f"  [OK] Wrote {out_path}  "
            f"[{len(track_pts):,} pts, {gen_mi:.2f} mi, profile={profile_summary}, ele={ele_used}]"
        )

    if (not args.dry_run) and written_count > 0:
        snap = save_resolved_config(cfg, command_name="synth")
        print(f"Config snap  : {snap}")

    print("\n" + "=" * 96)
    if args.dry_run:
        print("SUMMARY: Dry-run complete (zero files written).")
    else:
        print(f"SUMMARY: {written_count} GPX file(s) written, {skipped_count} skipped.")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.synthesize_gpx``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
