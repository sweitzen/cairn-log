"""
cairn-log :: GPX Route Synthesis Stage (`pipeline/synthesize_gpx.py`)
=====================================================================

Implements ``cairn synth``, orchestrating daily GPX 1.1 track synthesis
(``synth-YYYYMMDD-synthesized-route.gpx``) from geotagged photo EXIF anchors
and optional Google Maps Timeline exports via ``cairn_log.core.route_synth``.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import timezone
from pathlib import Path
from typing import Any

from cairn_log.adapters.google_timeline import TimelineDayData, load_google_timeline
from cairn_log.config import CairnConfig, resolve_cli_path, save_resolved_config
from cairn_log.core.day_selectors import select_date_strings
from cairn_log.core.gpx_io import classify_gpx_source_tag, is_annotated_gpx_filename, load_gpx_file
from cairn_log.core.photo_sources import in_date_range
from cairn_log.core.route_synth import (
    cluster_day_anchors_to_stops,
    enrich_track_elevations,
    filter_day_timeline_points,
    interpolate_leg_timestamps,
    resolve_ors_key_for_config,
    route_day_stops,
    write_synthesized_gpx,
)
from cairn_log.core.trip_plan import scan_localized_media
from cairn_log.domain.geo import extract_date_str, ft_to_m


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


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn synth`` across selected trip dates."""
    active_cfg = cfg.with_paths(
        photos_dir=resolve_cli_path(args.photos_dir),
    )

    pg_updates: dict[str, Any] = {}
    if args.mode is not None:
        pg_updates["mode"] = str(args.mode)
    if args.profile is not None:
        pg_updates["profile"] = str(args.profile)
    if args.raw_signals is not None:
        pg_updates["timeline_include_raw_signals"] = bool(args.raw_signals)
    if pg_updates:
        active_cfg = replace(active_cfg, photo_gpx=replace(active_cfg.photo_gpx, **pg_updates))

    out_dir = resolve_cli_path(args.out_dir) or active_cfg.photo_gpx.output_dir

    recorded_dates: set[str] = set()
    if out_dir.is_dir():
        for existing_gpx in sorted(out_dir.glob("*.gpx")):
            if is_annotated_gpx_filename(existing_gpx.name):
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

    tl_path = resolve_cli_path(args.timeline) or active_cfg.paths.timeline_json
    tl_days: dict[str, TimelineDayData] = {}
    if tl_path is not None and tl_path.is_file():
        tl_res = load_google_timeline(
            tl_path,
            local_tz=active_cfg.trip.tz,
            include_raw_signals=active_cfg.photo_gpx.timeline_include_raw_signals,
            max_accuracy_m=active_cfg.photo_gpx.timeline_max_accuracy_m,
        )
        explicit_iso_days = {
            str(tok).strip()
            for tok in (args.day or ())
            if extract_date_str(str(tok).strip()) == str(tok).strip()
        }
        tl_days = dict(tl_res.days_by_date)
        for d_str, t_day in tl_days.items():
            is_explicit_iso = d_str in explicit_iso_days
            if not is_explicit_iso and not in_date_range(d_str, scan.plan.date_range):
                continue
            if (
                anchors_by_date
                and d_str not in anchors_by_date
                and not (is_explicit_iso or active_cfg.photo_gpx.timeline_allow_photo_free_days)
            ):
                continue
            filtered_tl = filter_day_timeline_points(t_day, photo_ts_by_date.get(d_str, []), active_cfg)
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
    api_key = resolve_ors_key_for_config(args.api_key, active_cfg) if want_ors_key else None
    route_api_key = None if route_offline else api_key
    written = 0

    for d_str in target_dates:
        if d_str in recorded_dates and not args.force:
            print(f"  [{d_str}] Skipping: authentic recorded GPX track already exists (pass --force to synthesize anyway).")
            continue
        day_anchors = anchors_by_date.get(d_str, [])
        if not day_anchors:
            continue
        stops = cluster_day_anchors_to_stops(day_anchors, active_cfg)
        tl_acts = tl_days[d_str].activities if d_str in tl_days else None
        legs = route_day_stops(stops, active_cfg, route_api_key, offline=route_offline, timeline_activities=tl_acts)
        pts = interpolate_leg_timestamps(stops, legs, teleport_speed_mph=active_cfg.photo_gpx.teleport_speed_mph)
        enrich_track_elevations(pts, active_cfg, api_key, offline=bool(args.offline))

        compact = d_str.replace("-", "")
        out_gpx = out_dir / f"synth-{compact}-synthesized-route.gpx"
        routed_n = sum(1 for lg in legs if lg.routed)
        write_synthesized_gpx(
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
        print(
            f"  [{d_str}] Wrote {out_gpx.name} "
            f"({len(stops)} stop(s), {len(pts)} trackpoint(s), {routed_n}/{len(legs)} ORS legs)"
        )

    out_dir_resolved = out_dir.resolve()
    in_trip_workspace = (
        active_cfg.trip_root is None
        or out_dir_resolved.is_relative_to(active_cfg.trip_root.resolve())
        or out_dir_resolved.is_relative_to(active_cfg.paths.output_dir.resolve())
    )
    if written > 0 and in_trip_workspace:
        save_resolved_config(active_cfg, "synth")
    print(f"Synthesized {written} daily GPX file(s) in {out_dir}.")
    return 0
