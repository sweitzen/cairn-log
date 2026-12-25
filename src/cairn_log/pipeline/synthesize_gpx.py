"""
cairn-log :: GPX Route Synthesis Stage (`pipeline/synthesize_gpx.py`)
=====================================================================

Implements ``cairn synth``, reconstructing daily GPX 1.1 tracks
(``synth-YYYYMMDD-synthesized-route.gpx``) from geotagged photo EXIF anchors,
optional Google Maps Timeline breadcrumbs/visits, OpenRouteService v2 trail/road
routing, and 3-tier USGS 3DEP / ORS / EXIF elevation enrichment.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

from cairn_log.adapters.google_timeline import TimelineDayData, load_google_timeline
from cairn_log.config import CairnConfig, save_resolved_config
from cairn_log.core.gpx_io import classify_gpx_source_tag, load_gpx_file
from cairn_log.core.photo_sources import in_date_range
from cairn_log.core.trip_plan import scan_localized_media, select_date_strings
from cairn_log.domain.geo import ft_to_m, haversine_ft, haversine_m, m_to_mi
from cairn_log.services.ors_routing import (
    PhotoStop,
    RoutedLeg,
    TrackPointRec,
    enrich_track_elevations,
    resolve_ors_api_key,
    route_stops_ors,
)


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI arguments for ``cairn synth``."""
    parser.add_argument("--photos-dir", type=Path, default=None, help="Override photos directory or sources.yml path.")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory for synthesized GPX files.")
    parser.add_argument("--day", nargs="+", default=None, help="Specific day number(s) or YYYY-MM-DD date(s) to synthesize.")
    parser.add_argument("--all", action="store_true", help="Synthesize tracks for all discovered photo/Timeline dates.")
    parser.add_argument("--timeline", type=Path, default=None, help="Google Maps Timeline JSON path.")
    parser.add_argument("--api-key", default=None, help="OpenRouteService v2 API key override.")
    parser.add_argument(
        "--mode",
        choices=("breadcrumb", "routed"),
        default=None,
        help="Synthesis geometry mode (breadcrumb straight legs vs. routed ORS trail/road legs).",
    )
    parser.add_argument(
        "--profile",
        choices=("auto", "hike", "drive"),
        default=None,
        help="Routing profile override (default: config photo_gpx.profile).",
    )
    parser.add_argument(
        "--raw-signals",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include or omit Google Timeline rawSignals GPS breadcrumbs.",
    )
    parser.add_argument("--offline", action="store_true", help="Disable live ORS/USGS HTTP calls (use cache + straight legs).")
    parser.add_argument("--force", action="store_true", help="Synthesize even when an authentic recorded GPX exists for a date.")


def _cluster_day_anchors_to_stops(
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


def _interpolate_leg_timestamps(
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


def _write_synthesized_gpx(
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
    out_path.write_text(gpx.to_xml(), encoding="utf-8")
    return out_path


def _filter_day_timeline_points(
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
        accepted.append(
            {
                "lat": tp.lat,
                "lon": tp.lon,
                "ele_m": tp.ele_m,
                "ts": tp.ts,
                "time_utc": tp.time_utc,
                "filename": None,
                "source": tp.source,
            }
        )
    return accepted


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn synth`` across selected trip dates."""
    active_cfg = cfg
    if args.photos_dir is not None:
        active_cfg = replace(active_cfg, paths=replace(active_cfg.paths, photos_dir=Path(args.photos_dir).resolve()))

    pg_updates: dict[str, Any] = {}
    if args.mode is not None:
        pg_updates["mode"] = str(args.mode)
    if args.profile is not None:
        pg_updates["profile"] = str(args.profile)
    if args.raw_signals is not None:
        pg_updates["timeline_include_raw_signals"] = bool(args.raw_signals)
    if pg_updates:
        active_cfg = replace(active_cfg, photo_gpx=replace(active_cfg.photo_gpx, **pg_updates))

    out_dir = Path(args.out_dir).resolve() if args.out_dir else active_cfg.photo_gpx.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    recorded_dates: set[str] = set()
    for existing_gpx in sorted(out_dir.glob("*.gpx")):
        low_n = existing_gpx.name.lower()
        if low_n.endswith("_annotated.gpx") or low_n == "trip_annotated.gpx":
            continue
        tag = classify_gpx_source_tag(existing_gpx)
        if tag not in ("photo_routed", "photo_breadcrumb"):
            try:
                parsed = load_gpx_file(existing_gpx, active_cfg)
                if parsed:
                    recorded_dates.add(str(parsed["date_local"]))
            except (OSError, ValueError):
                continue

    localized = scan_localized_media(active_cfg.paths.photos_dir, active_cfg)
    scan = localized.scan
    anchors_by_date: dict[str, list[dict[str, Any]]] = {}
    photo_ts_by_date: dict[str, list[float]] = {}
    for d_str, day_items in localized.items_by_date.items():
        for item in day_items:
            if item.get("exif_lat") is None or item.get("exif_lon") is None:
                continue
            if item.get("is_gps_status") and not active_cfg.photo_gpx.include_gps_status_photos:
                continue
            t_utc = item["time_utc"]
            ele_ft = item.get("exif_ele_ft")
            ts_val = float(item["ts"])
            photo_ts_by_date.setdefault(d_str, []).append(ts_val)
            anchors_by_date.setdefault(d_str, []).append({
                "lat": float(item["exif_lat"]),
                "lon": float(item["exif_lon"]),
                "ele_m": ft_to_m(float(ele_ft)) if ele_ft is not None else None,
                "ts": ts_val,
                "time_utc": t_utc.astimezone(timezone.utc),
                "filename": item["filename"],
                "source": "photo",
            })

    tl_path = Path(args.timeline).resolve() if args.timeline else active_cfg.paths.timeline_json
    tl_days: dict[str, TimelineDayData] = {}
    if tl_path is not None and tl_path.is_file():
        tl_res = load_google_timeline(
            tl_path,
            local_tz=active_cfg.trip.tz,
            include_raw_signals=active_cfg.photo_gpx.timeline_include_raw_signals,
            max_accuracy_m=active_cfg.photo_gpx.timeline_max_accuracy_m,
        )
        tl_days = dict(tl_res.days_by_date)
        for d_str, t_day in tl_days.items():
            if not args.day and not in_date_range(d_str, scan.plan.date_range):
                continue
            if anchors_by_date and d_str not in anchors_by_date and not (args.day or active_cfg.photo_gpx.timeline_allow_photo_free_days):
                continue
            filtered_tl = _filter_day_timeline_points(
                t_day,
                photo_ts_by_date.get(d_str, []),
                active_cfg,
            )
            if filtered_tl:
                anchors_by_date.setdefault(d_str, []).extend(filtered_tl)

    all_dates = sorted(anchors_by_date.keys())
    if not all_dates:
        print("No geotagged photos or Timeline anchors found to synthesize GPX tracks.")
        return 0

    target_dates = select_date_strings(all_dates, args.day, bool(args.all), active_cfg)
    route_offline = bool(args.offline or active_cfg.photo_gpx.mode == "breadcrumb")
    want_ors_key = (not args.offline) and (
        active_cfg.photo_gpx.mode == "routed" or active_cfg.photo_gpx.elevation_source in ("auto", "ors")
    )
    api_key = resolve_ors_api_key(args.api_key, active_cfg) if want_ors_key else None
    route_api_key = None if route_offline else api_key
    written = 0

    for d_str in target_dates:
        if d_str in recorded_dates and not args.force:
            print(f"  [{d_str}] Skipping: authentic recorded GPX track already exists (pass --force to synthesize anyway).")
            continue
        day_anchors = anchors_by_date.get(d_str, [])
        if not day_anchors:
            continue
        stops = _cluster_day_anchors_to_stops(day_anchors, active_cfg)
        tl_acts = tl_days[d_str].activities if d_str in tl_days else None
        legs = route_stops_ors(stops, active_cfg, route_api_key, offline=route_offline, timeline_activities=tl_acts)
        pts = _interpolate_leg_timestamps(
            stops,
            legs,
            teleport_speed_mph=active_cfg.photo_gpx.teleport_speed_mph,
        )
        enrich_track_elevations(pts, active_cfg, api_key, offline=bool(args.offline))

        compact = d_str.replace("-", "")
        out_gpx = out_dir / f"synth-{compact}-synthesized-route.gpx"
        routed_n = sum(1 for lg in legs if lg.routed)
        _write_synthesized_gpx(
            d_str,
            pts,
            stops,
            out_gpx,
            routed_count=routed_n,
            leg_count=len(legs),
            mode=active_cfg.photo_gpx.mode,
            include_stop_waypoints=active_cfg.photo_gpx.include_stop_waypoints,
        )
        written += 1
        print(f"  [{d_str}] Wrote {out_gpx.name} ({len(stops)} stop(s), {len(pts)} trackpoint(s), {routed_n}/{len(legs)} ORS legs)")

    save_resolved_config(active_cfg, "synth")
    print(f"Synthesized {written} daily GPX file(s) in {out_dir}.")
    return 0
