"""
cairn-log :: Layer 3 GPX Route Synthesis & Track Serialization (`route_synth.py`)
=================================================================================

Consolidates photo/Timeline anchor clustering, Timeline breadcrumb filtering,
OpenRouteService v2 routing & elevation orchestration, distance-pro-rated leg
timestamp interpolation (with teleport segment splitting), and outbound GPX 1.1
XML serialization for synthesized routes and Garmin ``.FIT`` sessions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
import re
from typing import Any

from cairn_log.adapters.garmin_fit import GarminFitParseResult
from cairn_log.adapters.google_timeline import TimelineDayData
from cairn_log.config import CairnConfig
from cairn_log.domain.geo import haversine_ft, haversine_m, m_to_mi
from cairn_log.domain.telemetry_models import BioActivityRecordRow, TimelineActivity, utc_ms_to_dt
from cairn_log.services.elevation import (
    TrackPointRec,
    enrich_track_elevations as svc_enrich_track_elevations,
)
from cairn_log.services.ors_routing import (
    PhotoStop,
    RoutedLeg,
    resolve_ors_api_key,
    route_stops_ors,
)


def clamp_monotonic_utc(
    dt_utc: datetime,
    prev_utc: datetime | None,
    *,
    step_ms: int = 10,
) -> datetime:
    """Ensure ``dt_utc`` strictly advances past ``prev_utc`` by at least ``step_ms`` milliseconds."""
    norm = dt_utc.astimezone(timezone.utc) if dt_utc.tzinfo is not None else dt_utc.replace(tzinfo=timezone.utc)
    if prev_utc is not None and norm <= prev_utc:
        return prev_utc + timedelta(milliseconds=step_ms)
    return norm


def resolve_ors_key_for_config(cli_key: str | None, cfg: CairnConfig) -> str | None:
    """Resolve the OpenRouteService API key from CLI flag, environment, or ``cfg.paths.ors_api_key_path``."""
    return resolve_ors_api_key(cli_key, key_path=cfg.paths.ors_api_key_path)


def cluster_day_anchors_to_stops(
    anchors: list[dict[str, Any]],
    cfg: CairnConfig,
) -> list[PhotoStop]:
    """Collapse colocated photo and Timeline anchors within ``stop_radius_ft`` and ``min_dwell_sec``."""
    ordered = sorted(anchors, key=lambda a: float(a["ts"]))
    radius_ft = cfg.photo_gpx.stop_radius_ft
    gap_sec = max(cfg.photo_gpx.min_dwell_sec, 60.0)
    stops: list[PhotoStop] = []

    for anc in ordered:
        lat = float(anc["lat"])
        lon = float(anc["lon"])
        t_utc = anc["time_utc"]
        ele_m = anc.get("ele_m")
        fn = anc.get("filename")
        src = str(anc.get("source", "photo"))

        if stops:
            prev = stops[-1]
            dt_sec = (t_utc - prev.t_depart_utc).total_seconds()
            dist_ft = haversine_ft(prev.lat, prev.lon, lat, lon)
            if dt_sec <= gap_sec and dist_ft <= radius_ft:
                total_w = prev.photo_count + prev.timeline_count + 1
                prev.lat = (prev.lat * (total_w - 1) + lat) / total_w
                prev.lon = (prev.lon * (total_w - 1) + lon) / total_w
                prev.t_depart_utc = max(prev.t_depart_utc, t_utc)
                if prev.ele_exif_m is None and ele_m is not None:
                    prev.ele_exif_m = float(ele_m)
                if src == "photo":
                    prev.photo_count += 1
                    if fn:
                        prev.filenames.append(str(fn))
                else:
                    prev.timeline_count += 1
                continue

        stops.append(
            PhotoStop(
                lat=lat,
                lon=lon,
                t_arrive_utc=t_utc,
                t_depart_utc=t_utc,
                ele_exif_m=float(ele_m) if ele_m is not None else None,
                photo_count=1 if src == "photo" else 0,
                filenames=[str(fn)] if fn else [],
                source=src,
                timeline_count=0 if src == "photo" else 1,
            )
        )
    return stops


def filter_day_timeline_points(
    t_day: TimelineDayData,
    day_photo_timestamps: list[float],
    cfg: CairnConfig,
) -> list[dict[str, Any]]:
    """Filter daily Timeline points by ``timeline_clip_to_photos_min`` and ``timeline_photo_priority_sec``."""
    clip_min = cfg.photo_gpx.timeline_clip_to_photos_min
    prio_sec = cfg.photo_gpx.timeline_photo_priority_sec

    clip_lo: float | None = None
    clip_hi: float | None = None
    if day_photo_timestamps and clip_min is not None and clip_min >= 0.0:
        pad_sec = clip_min * 60.0
        clip_lo = min(day_photo_timestamps) - pad_sec
        clip_hi = max(day_photo_timestamps) + pad_sec

    accepted: list[dict[str, Any]] = []
    for tp in t_day.points:
        if clip_lo is not None and clip_hi is not None and not (clip_lo <= tp.ts <= clip_hi):
            continue
        if day_photo_timestamps and prio_sec > 0.0 and any(abs(tp.ts - p_ts) <= prio_sec for p_ts in day_photo_timestamps):
            continue
        accepted.append({
            "lat": tp.lat,
            "lon": tp.lon,
            "ele_m": tp.ele_m,
            "ts": tp.ts,
            "time_utc": tp.time_utc,
            "filename": None,
            "source": tp.source,
        })
    return accepted


def route_day_stops(
    stops: list[PhotoStop],
    cfg: CairnConfig,
    api_key: str | None,
    *,
    offline: bool = False,
    timeline_activities: list[TimelineActivity] | None = None,
) -> list[RoutedLeg]:
    """Route consecutive ``PhotoStop`` anchors using ``cfg.photo_gpx`` parameters."""
    pg = cfg.photo_gpx
    return route_stops_ors(
        stops,
        cache_dir=pg.cache_dir,
        api_key=api_key,
        offline=offline,
        profile=pg.profile,
        snap_radius_hike_m=pg.snap_radius_hike_m,
        snap_radius_drive_m=pg.snap_radius_drive_m,
        max_detour_ratio=pg.max_detour_ratio,
        drive_speed_threshold_mph=pg.drive_speed_threshold_mph,
        drive_dist_threshold_mi=pg.drive_dist_threshold_mi,
        use_timeline_profiles=pg.timeline_use_activity_profiles,
        timeline_activities=timeline_activities,
    )


def enrich_track_elevations(
    pts: list[TrackPointRec],
    cfg: CairnConfig,
    api_key: str | None,
    *,
    offline: bool = False,
) -> str:
    """Enrich ``pts`` elevations across USGS 3DEP, ORS Elevation, and EXIF linear fill."""
    return svc_enrich_track_elevations(
        pts,
        api_key=api_key,
        offline=offline,
        elevation_source=cfg.photo_gpx.elevation_source,
        dem_cache_dir=cfg.maps.tile_cache_dir,
        ors_cache_dir=cfg.photo_gpx.cache_dir,
        routed_mode=(cfg.photo_gpx.mode == "routed"),
    )


def interpolate_leg_timestamps(
    stops: list[PhotoStop],
    legs: list[RoutedLeg],
    *,
    teleport_speed_mph: float = 85.0,
) -> list[TrackPointRec]:
    """Distribute monotonic UTC timestamps pro-rata by leg distance, breaking segments on teleport jumps."""
    if not stops:
        return []
    if len(stops) == 1:
        s0 = stops[0]
        return [
            TrackPointRec(s0.lat, s0.lon, s0.ele_exif_m, s0.t_arrive_utc, 0),
            TrackPointRec(s0.lat + 1e-5, s0.lon + 1e-5, s0.ele_exif_m, s0.t_depart_utc + timedelta(seconds=1), 0),
        ]

    records: list[TrackPointRec] = []
    seg_idx = 0
    for idx, leg in enumerate(legs):
        sa = stops[idx]
        sb = stops[idx + 1]
        t0 = sa.t_depart_utc
        raw_dt_sec = max(1.0, (sb.t_arrive_utc - t0).total_seconds())
        straight_mi = m_to_mi(haversine_m(sa.lat, sa.lon, sb.lat, sb.lon))
        implied_mph = straight_mi / (raw_dt_sec / 3600.0)

        if teleport_speed_mph > 0.0 and implied_mph > teleport_speed_mph:
            if not records:
                records.append(TrackPointRec(sa.lat, sa.lon, sa.ele_exif_m, sa.t_arrive_utc, seg_idx))
                if sa.dwell_sec > 0:
                    dep_t = max(sa.t_depart_utc, records[-1].time_utc + timedelta(milliseconds=250))
                    records.append(TrackPointRec(sa.lat, sa.lon, sa.ele_exif_m, dep_t, seg_idx))
            seg_idx += 1
            pt_time = max(sb.t_arrive_utc, records[-1].time_utc + timedelta(milliseconds=250))
            records.append(TrackPointRec(sb.lat, sb.lon, sb.ele_exif_m, pt_time, seg_idx))
            continue

        t1 = max(t0 + timedelta(seconds=max(1, len(leg.coords))), sb.t_arrive_utc)
        span_sec = (t1 - t0).total_seconds()

        coords = leg.coords or [(sa.lat, sa.lon, sa.ele_exif_m), (sb.lat, sb.lon, sb.ele_exif_m)]
        cum_d: list[float] = [0.0]
        for k in range(1, len(coords)):
            d_m = haversine_m(coords[k - 1][0], coords[k - 1][1], coords[k][0], coords[k][1])
            cum_d.append(cum_d[-1] + d_m)
        tot_d = cum_d[-1]

        if idx == 0 and sa.dwell_sec > 0:
            records.append(TrackPointRec(sa.lat, sa.lon, sa.ele_exif_m, sa.t_arrive_utc, seg_idx))

        for k, (lat, lon, ele_m) in enumerate(coords):
            if idx > 0 and k == 0 and sa.dwell_sec <= 0 and records and records[-1].seg_index == seg_idx:
                continue
            frac = (cum_d[k] / tot_d) if tot_d > 0.0 else (k / float(max(1, len(coords) - 1)))
            pt_time = t0 + timedelta(seconds=span_sec * frac)
            if records and pt_time <= records[-1].time_utc:
                pt_time = records[-1].time_utc + timedelta(milliseconds=250)
            pt_ele = ele_m
            if pt_ele is None and k == 0:
                pt_ele = sa.ele_exif_m
            elif pt_ele is None and k == len(coords) - 1:
                pt_ele = sb.ele_exif_m
            records.append(TrackPointRec(lat, lon, pt_ele, pt_time, seg_idx))

    return records


def write_synthesized_gpx(
    date_str: str,
    points: list[TrackPointRec],
    stops: list[PhotoStop],
    out_path: Path,
    *,
    routed_count: int,
    leg_count: int,
    mode: str,
    include_stop_waypoints: bool = False,
) -> Path:
    """Serialize ``TrackPointRec`` vertices (and optional stop waypoints) into a GPX 1.1 file."""
    import gpxpy.gpx

    gpx = gpxpy.gpx.GPX()
    gpx.creator = (
        "cairn-log GPX Synthesizer (ORS + USGS 3DEP)"
        if mode == "routed" and routed_count > 0
        else "cairn-log GPX Synthesizer (photo breadcrumb)"
    )
    gpx.description = f"Synthesized route for {date_str} (mode={mode}, {routed_count}/{leg_count} routed legs)"

    if include_stop_waypoints:
        for idx, st in enumerate(stops, start=1):
            desc_parts = [f"{st.photo_count} photo(s)" if st.photo_count else f"{st.timeline_count} timeline pt(s)"]
            if st.filenames:
                desc_parts.append(", ".join(st.filenames[:4]))
            gpx.waypoints.append(
                gpxpy.gpx.GPXWaypoint(
                    latitude=round(st.lat, 7),
                    longitude=round(st.lon, 7),
                    elevation=round(st.ele_exif_m, 2) if st.ele_exif_m is not None else None,
                    name=f"Stop {idx:02d}",
                    description=" | ".join(desc_parts),
                )
            )

    trk = gpxpy.gpx.GPXTrack(name=f"{date_str} Synthesized Route")
    segments_by_idx: dict[int, Any] = {}
    for pt in points:
        seg = segments_by_idx.get(pt.seg_index)
        if seg is None:
            seg = gpxpy.gpx.GPXTrackSegment()
            segments_by_idx[pt.seg_index] = seg
            trk.segments.append(seg)
        seg.points.append(
            gpxpy.gpx.GPXTrackPoint(
                latitude=round(pt.lat, 7),
                longitude=round(pt.lon, 7),
                elevation=round(pt.ele_m, 2) if pt.ele_m is not None else None,
                time=pt.time_utc.astimezone(timezone.utc),
            )
        )
    gpx.tracks.append(trk)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(gpx.to_xml(version="1.1"), encoding="utf-8")
    return out_path


def export_garmin_track_to_gpx(
    parsed: GarminFitParseResult,
    out_dir: Path,
    local_tz: tzinfo = timezone.utc,
) -> Path | None:
    """Serialize GPS-bearing Garmin ``activity_records`` into GPX 1.1 with one ``<trkseg>`` per session."""
    by_act: dict[str, list[BioActivityRecordRow]] = {}
    for rec in parsed.activity_records:
        if rec.lat is not None and rec.lon is not None:
            by_act.setdefault(rec.activity_id, []).append(rec)

    ordered_groups = sorted(
        (grp for grp in by_act.values() if len(grp) >= 2),
        key=lambda grp: grp[0].ts_ms,
    )
    if not ordered_groups:
        return None

    import gpxpy.gpx

    first_act_id = ordered_groups[0][0].activity_id
    act_by_id = {a.activity_id: a for a in parsed.activities}
    first_act = act_by_id.get(first_act_id) or (parsed.activities[0] if parsed.activities else None)
    sport = "activity"
    if first_act is not None and first_act.sport:
        sport = re.sub(r"[^a-z0-9]+", "-", first_act.sport.lower()).strip("-") or "activity"

    first_local = utc_ms_to_dt(ordered_groups[0][0].ts_ms).astimezone(local_tz)
    compact_date = first_local.strftime("%Y%m%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"garmin-{compact_date}-{sport}.gpx"
    if out_path.exists():
        t_tok = first_local.strftime("%H%M")
        out_path = out_dir / f"garmin-{compact_date}-{t_tok}-{sport}.gpx"

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "Garmin Watch (cairn-log FIT export)"
    gpx.name = f"{first_local:%Y-%m-%d} Garmin {sport.title()}"
    trk = gpxpy.gpx.GPXTrack(name=gpx.name)
    prev_dt: datetime | None = None
    for grp in ordered_groups:
        seg = gpxpy.gpx.GPXTrackSegment()
        for rec in grp:
            dt_u = clamp_monotonic_utc(utc_ms_to_dt(rec.ts_ms), prev_dt)
            prev_dt = dt_u
            seg.points.append(
                gpxpy.gpx.GPXTrackPoint(
                    latitude=round(float(rec.lat), 7),
                    longitude=round(float(rec.lon), 7),
                    elevation=round(float(rec.ele_m), 2) if rec.ele_m is not None else None,
                    time=dt_u,
                )
            )
        trk.segments.append(seg)
    gpx.tracks.append(trk)
    out_path.write_text(gpx.to_xml(version="1.1"), encoding="utf-8")
    return out_path


__all__ = [
    "PhotoStop",
    "RoutedLeg",
    "TrackPointRec",
    "clamp_monotonic_utc",
    "cluster_day_anchors_to_stops",
    "enrich_track_elevations",
    "export_garmin_track_to_gpx",
    "filter_day_timeline_points",
    "interpolate_leg_timestamps",
    "resolve_ors_key_for_config",
    "route_day_stops",
    "write_synthesized_gpx",
]
