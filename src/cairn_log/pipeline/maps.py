"""
cairn-log :: Topographic Map Cards & Annotated GPX Stage (`pipeline/maps.py`)
=============================================================================

Implements ``cairn maps``, rendering annotated USGS / Esri / OpenTopoMap
overview and per-unit topographic map JPEGs with 3DEP 10 m DEM contours, GNIS
place labels, 3-tier camera field-of-view wedges, elevation profile strips,
and optional onX Backcountry annotated GPX 1.1 exports.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig, resolve_cli_path, save_resolved_config
from cairn_log.core.descriptions import StoryUnitDescription, load_descriptions_map
from cairn_log.core.gpx_alignment import load_optional_waypoints
from cairn_log.core.day_selectors import select_target_days, validate_unit_selectors
from cairn_log.core.trip_plan import (
    build_trip_plan,
    prepare_unit_for_mapping,
    sync_day_plan_with_output,
)
from cairn_log.domain.constants import normalize_static_basemap
from cairn_log.renderers.annotated_gpx import (
    archive_source_gpx,
    build_gpx_objects_for_day,
    write_annotated_gpx_file,
)


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn maps``."""
    parser.add_argument("--day", nargs="+", default=None, help="Specific day number(s) or YYYY-MM-DD date(s) to render.")
    parser.add_argument("--all", action="store_true", help="Render maps for all discovered trip days.")
    parser.add_argument("--unit", nargs="+", default=None, help="Render only specific Story Unit IDs (e.g. Day01_02).")
    parser.add_argument("--out-dir", type=Path, default=None, help="Override base output directory.")
    parser.add_argument(
        "--basemap",
        default=None,
        help="Basemap preset override (esri_topo_hybrid, usgs_imagery_topo, usgs_topo, esri_hybrid, opentopomap/opentopo, offline_grid).",
    )
    parser.add_argument(
        "--contour-mode",
        choices=("auto", "index", "full", "off"),
        default=None,
        help="DEM contour density mode override.",
    )
    parser.add_argument(
        "--overview",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Render or skip DayXX_overview_map.jpg cards.",
    )
    parser.add_argument(
        "--elevation-profile",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include or omit the lower elevation profile strip on map cards.",
    )
    parser.add_argument(
        "--directions",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable caption-parsed camera viewing direction wedges.",
    )
    parser.add_argument(
        "--features",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Show or hide USGS GNIS summits, canyons, springs, and landmarks.",
    )
    parser.add_argument(
        "--sync-output",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Sync unit items against culled/split folders in output/<date>/<unit>/.",
    )
    parser.add_argument(
        "--export-gpx",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Export annotated onX Backcountry GPX 1.1 files alongside map cards.",
    )
    parser.add_argument("--gpx-only", action="store_true", help="Export annotated GPX 1.1 files without rendering JPEG map cards.")
    parser.add_argument(
        "--archive-gpx",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Copy each day's source GPX file into output/<date>/_maps/.",
    )
    parser.add_argument("--offline", action="store_true", help="Disable network tile/DEM/GNIS fetches (use local cache + graticule fallback).")


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn maps`` map card rendering and optional annotated GPX export."""
    active_cfg = cfg.with_paths(
        output_dir=resolve_cli_path(args.out_dir),
    )

    mp_updates: dict[str, Any] = {}
    if args.basemap is not None:
        mp_updates["basemap"] = normalize_static_basemap(str(args.basemap))
    if args.contour_mode is not None:
        mp_updates["contour_mode"] = str(args.contour_mode)
    if args.overview is not None:
        mp_updates["include_day_overview"] = bool(args.overview)
    if args.elevation_profile is not None:
        mp_updates["include_elevation_profile"] = bool(args.elevation_profile)
    if args.directions is not None:
        mp_updates["parse_caption_directions"] = bool(args.directions)
    if args.features is not None:
        mp_updates["show_gnis_features"] = bool(args.features)
    if args.sync_output is not None:
        mp_updates["sync_units_from_output"] = bool(args.sync_output)
    if args.archive_gpx is not None:
        mp_updates["archive_source_gpx"] = bool(args.archive_gpx)
    if mp_updates:
        active_cfg = replace(active_cfg, maps=replace(active_cfg.maps, **mp_updates))

    do_export_gpx = bool(args.gpx_only) or (
        active_cfg.annotated_gpx.enabled if args.export_gpx is None else bool(args.export_gpx)
    )

    day_plans, _ = build_trip_plan(active_cfg)
    if not day_plans:
        print("No GPX + media days discovered for map generation.")
        return 0

    targets = select_target_days(day_plans, args.day, bool(args.all), active_cfg)
    shared_waypoints = load_optional_waypoints(active_cfg.paths.waypoints_csv)
    synced_targets = [
        sync_day_plan_with_output(dp, shared_waypoints, active_cfg)[0]
        if active_cfg.maps.sync_units_from_output
        else dp
        for dp in targets
    ]
    available_units = [str(u["unit_id"]) for dp in synced_targets for u in dp["units"]]
    want_units = validate_unit_selectors(args.unit, available_units)

    preset = None
    render_day_overview_fn = None
    render_unit_fn = None
    if not args.gpx_only:
        from cairn_log.renderers.map_cards import render_day_overview_map, render_unit_map
        from cairn_log.services.tiles import resolve_basemap_preset

        preset = resolve_basemap_preset(active_cfg.maps.basemap)
        render_day_overview_fn = render_day_overview_map
        render_unit_fn = render_unit_map

    desc_warns: list[str] = []
    desc_by_unit: dict[str, StoryUnitDescription] = (
        load_descriptions_map(active_cfg.paths.descriptions_dir, warnings_out=desc_warns)
        if active_cfg.maps.use_descriptions
        else {}
    )

    all_gpx_tracks: list[Any] = []
    for dw in desc_warns:
        print(f"  [WARN] {dw}")
    all_gpx_wpts: list[Any] = []
    rendered_cards = 0

    for dp in synced_targets:
        date_str = dp["date_str"]
        day_num = dp["day_num"]
        units = [u for u in dp["units"] if want_units is None or str(u["unit_id"]).lower() in want_units]
        if want_units is not None and not units:
            continue
        day_waypoints = shared_waypoints + list(dp["gpx"].get("waypoints") or [])

        prepared = [
            prepare_unit_for_mapping(u, date_str, desc_by_unit.get(u["unit_id"].lower()), active_cfg)
            for u in units
        ]
        maps_dir = active_cfg.paths.output_dir / date_str / active_cfg.maps.output_subdir

        if active_cfg.maps.archive_source_gpx and dp["gpx"].get("path"):
            archive_source_gpx(Path(dp["gpx"]["path"]), maps_dir)

        if do_export_gpx:
            d_tracks, d_wpts = build_gpx_objects_for_day(dp, prepared, active_cfg)
            gpx_out = maps_dir / f"Day{day_num:02d}_annotated.gpx"
            write_annotated_gpx_file(d_tracks, d_wpts, gpx_out, name=f"Day {day_num:02d} ({date_str})")
            all_gpx_tracks.extend(d_tracks)
            all_gpx_wpts.extend(d_wpts)
            print(f"  [Day {day_num:02d}] Wrote annotated GPX: {gpx_out.name}")

        if args.gpx_only:
            continue

        if active_cfg.maps.include_day_overview and want_units is None and preset is not None and render_day_overview_fn is not None:
            maps_dir.mkdir(parents=True, exist_ok=True)
            ov_out = maps_dir / f"Day{day_num:02d}_overview_map.jpg"
            render_day_overview_fn(dp, prepared, day_waypoints, preset, ov_out, active_cfg, offline=bool(args.offline))
            rendered_cards += 1
            print(f"  [Day {day_num:02d}] Rendered {ov_out.name}")

        for prep_u in prepared:
            uid = prep_u["unit_id"]
            if prep_u["kept_count"] == 0:
                continue
            if preset is None or render_unit_fn is None:
                continue
            maps_dir.mkdir(parents=True, exist_ok=True)
            u_out = maps_dir / f"{uid}_map.jpg"
            n_clusters, n_wedges = render_unit_fn(
                dp, prep_u, day_waypoints, preset, u_out, active_cfg, offline=bool(args.offline)
            )
            rendered_cards += 1
            print(f"  [{uid}] Rendered {u_out.name} ({n_clusters} pin cluster(s), {n_wedges} FOV wedge(s))")

    if do_export_gpx and active_cfg.annotated_gpx.combine_trip_file and all_gpx_tracks:
        comb_out = active_cfg.paths.output_dir / "trip_annotated.gpx"
        write_annotated_gpx_file(
            all_gpx_tracks,
            all_gpx_wpts,
            comb_out,
            name=f"{active_cfg.trip_slug or 'trip'} Annotated Route",
        )
        print(f"  Wrote combined annotated GPX: {comb_out}")

    save_resolved_config(active_cfg, "maps")
    if not args.gpx_only:
        print(f"Rendered {rendered_cards} topographic map card(s).")
    return 0
