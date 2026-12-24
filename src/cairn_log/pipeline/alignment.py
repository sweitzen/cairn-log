"""
cairn-log :: Photo-vs-GPX Alignment & Clock Drift Diagnostics (`alignment.py`)
==============================================================================

Implements ``cairn check``, comparing geotagged photo EXIF timestamps and GPS
coordinates against daily GPX tracks to quantify camera clock skew, spatial
interpolation error, and outlier frames (with ``--day`` filtering support).
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
import statistics
from typing import Any

from cairn_log.config import CairnConfig, save_resolved_config
from cairn_log.core.gpx_io import interpolate_gpx, load_gpx_dir_resolved
from cairn_log.core.media_io import extract_media_item
from cairn_log.core.photo_sources import find_filename_collisions, in_date_range, scan_media_files
from cairn_log.core.trip_plan import select_date_strings
from cairn_log.domain.geo import haversine_ft


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn check``."""
    parser.add_argument("--photos-dir", type=Path, default=None, help="Override photos directory or sources.yml path.")
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override GPX directory.")
    parser.add_argument("--out", type=Path, default=None, help="Optional Markdown alignment report output file path.")
    parser.add_argument("--day", nargs="+", default=None, help="Filter diagnostics to specific day number(s) or YYYY-MM-DD date(s).")
    parser.add_argument("--all", action="store_true", help="Inspect all discovered dates.")
    parser.add_argument("--outlier-ft", type=float, default=None, help="Spatial error threshold in feet for flagging outliers.")


def _estimate_best_clock_offset_sec(
    geotagged_items: list[dict[str, Any]],
    gpx: dict[str, Any],
) -> tuple[int, float]:
    """Grid-search camera clock offsets in ``[-600, +600]`` seconds minimizing median spatial error."""
    if not geotagged_items:
        return 0, 0.0
    best_offset = 0
    best_med = float("inf")
    for cand in range(-600, 601, 15):
        errs: list[float] = []
        for it in geotagged_items:
            pos = interpolate_gpx(gpx, float(it["ts"]) + cand)
            errs.append(haversine_ft(float(it["exif_lat"]), float(it["exif_lon"]), pos["gpx_lat"], pos["gpx_lon"]))
        med = statistics.median(errs)
        if med < best_med:
            best_med = med
            best_offset = cand
    return best_offset, best_med


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn check`` photo-to-GPX alignment diagnostics."""
    active_cfg = cfg
    if args.photos_dir is not None:
        active_cfg = replace(active_cfg, paths=replace(active_cfg.paths, photos_dir=Path(args.photos_dir).resolve()))
    if args.gpx_dir is not None:
        active_cfg = replace(active_cfg, paths=replace(active_cfg.paths, gpx_dir=Path(args.gpx_dir).resolve()))

    outlier_ft = float(args.outlier_ft) if args.outlier_ft is not None else active_cfg.telemetry.outlier_threshold_ft
    tracks = load_gpx_dir_resolved(active_cfg.paths.gpx_dir, active_cfg)
    gpx_by_date = {str(t["date_local"]): t for t in tracks}

    scan = scan_media_files(active_cfg.paths.photos_dir, active_cfg)
    items_by_date: dict[str, list[dict[str, Any]]] = {}
    for mf in scan.media_files:
        item = extract_media_item(mf.path, mf.parent_folder_name, active_cfg)
        if item is not None and item.get("time_utc") is not None:
            t_utc = item["time_utc"]
            item["ts"] = float(t_utc.timestamp())
            item["time_local"] = t_utc.astimezone(active_cfg.trip.tz)
            d_str = item["time_local"].strftime("%Y-%m-%d")
            if in_date_range(d_str, scan.plan.date_range):
                items_by_date.setdefault(d_str, []).append(item)

    all_dates = sorted(set(gpx_by_date.keys()) | set(items_by_date.keys()))
    if not all_dates:
        print("No GPX tracks or media files discovered.")
        return 0

    target_dates = select_date_strings(all_dates, args.day, bool(args.all), active_cfg)
    collisions = find_filename_collisions({d: items_by_date.get(d, []) for d in target_dates})

    slug_label = active_cfg.trip_slug or "trip"
    md_lines: list[str] = [
        f"# Photo-vs-GPX Alignment Check — `{slug_label}`",
        "",
        "| Date | GPX Track | Media | Geotagged | Median Error (ft) | Max Error (ft) | Outliers | Clock Skew Hint |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    outlier_details: list[str] = []

    for d_str in target_dates:
        gpx = gpx_by_date.get(d_str)
        day_items = sorted(items_by_date.get(d_str, []), key=lambda x: float(x["ts"]))
        geo_items = [it for it in day_items if it.get("exif_lat") is not None and it.get("exif_lon") is not None]

        if gpx is None:
            md_lines.append(f"| {d_str} | *missing* | {len(day_items)} | {len(geo_items)} | — | — | — | — |")
            continue

        errs: list[float] = []
        day_outliers = 0
        for it in geo_items:
            interp = interpolate_gpx(gpx, float(it["ts"]))
            err = haversine_ft(float(it["exif_lat"]), float(it["exif_lon"]), interp["gpx_lat"], interp["gpx_lon"])
            errs.append(err)
            if err > outlier_ft:
                day_outliers += 1
                gap_s = float(interp["nearest_gap_sec"])
                outlier_details.append(
                    f"- `{d_str}` `{it['filename']}` ({it['time_local']:%H:%M:%S}): "
                    f"offset **{err:,.0f} ft** ({interp['phase']}, nearest GPX gap {gap_s:.0f}s)"
                )

        med_s = f"{statistics.median(errs):,.0f}" if errs else "—"
        max_s = f"{max(errs):,.0f}" if errs else "—"
        best_off, best_med = _estimate_best_clock_offset_sec(geo_items, gpx)
        skew_s = f"{best_off:+d}s ({best_med:,.0f} ft)" if geo_items and abs(best_off) >= 30 else "0s (aligned)"
        md_lines.append(
            f"| {d_str} | `{gpx['filename']}` | {len(day_items)} | {len(geo_items)} | "
            f"{med_s} | {max_s} | {day_outliers} | {skew_s} |"
        )

    if collisions:
        md_lines.extend(["", "## Same-Date Filename Collisions", ""])
        for d_str, dups in sorted(collisions.items()):
            for fname, paths in dups:
                joined = ", ".join(str(p) for p in paths)
                md_lines.append(f"- `{d_str}` `{fname}`: {joined}")

    if outlier_details:
        md_lines.extend(["", f"## Spatial Outliers (> {outlier_ft:,.0f} ft)", "", *outlier_details])

    report_text = "\n".join(md_lines) + "\n"
    print(report_text.rstrip())

    if args.out is not None:
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report_text, encoding="utf-8")
        print(f"\nWrote alignment report: {out_path}")

    save_resolved_config(active_cfg, "check")
    return 0
