"""
cairn-log :: Multi-Day Photo EXIF & GPX Track Alignment Diagnostic
==================================================================

Strictly read-only pre-flight diagnostic comparing photo EXIF timestamps,
timezone offsets, and embedded GPS coordinates against time-matched GPX tracks.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config
from cairn_log.core.geo import haversine_m, m_to_ft
from cairn_log.core.gpx_io import (
    format_gpx_provenance,
    interpolate_gpx_strict,
    load_gpx_file,
    min_dist_to_track_ft,
    resolve_day_gpx_tracks,
)
from cairn_log.core.media_io import HEIF_ENABLED, extract_media_item
from cairn_log.core.photo_sources import (
    find_filename_collisions,
    format_source_summary,
    in_date_range,
    scan_media_files,
)


def evaluate_alignment(photos: list[dict], gpx: dict, cfg: CairnConfig) -> dict:
    """Evaluate temporal and spatial alignment between a day's photos and one GPX track."""
    gpx_pts = gpx["points"]
    gpx_ts = gpx["ts"]
    outlier_thresh = cfg.alignment.outlier_threshold_ft
    local_tz = cfg.trip.tz

    before, inside, after, no_time = [], [], [], []
    paired_errs: list[float] = []
    track_dists: list[float] = []
    ele_diffs: list[float] = []
    outliers: list[dict] = []

    for p in photos:
        if p["time_utc"] is None:
            no_time.append(p)
            continue

        ts = p["time_utc"].timestamp()
        if ts < gpx_ts[0]:
            before.append(p)
        elif ts > gpx_ts[-1]:
            after.append(p)
        else:
            match = interpolate_gpx_strict(gpx, ts)
            inside.append(p)
            if p["exif_lat"] is not None and match is not None:
                err_ft = m_to_ft(haversine_m(p["exif_lat"], p["exif_lon"], match["lat"], match["lon"]))
                off_ft = min_dist_to_track_ft(gpx_pts, p["exif_lat"], p["exif_lon"])
                paired_errs.append(err_ft)
                track_dists.append(off_ft)
                if p["exif_ele_ft"] is not None and match["ele_ft"] is not None:
                    ele_diffs.append(p["exif_ele_ft"] - match["ele_ft"])
                if err_ft > outlier_thresh:
                    outliers.append(
                        {
                            "filename": p["filename"],
                            "time_local": p["time_utc"].astimezone(local_tz),
                            "camera": p["camera"],
                            "err_ft": err_ft,
                            "off_ft": off_ft,
                            "gpx_gap_sec": match["nearest_gap_sec"],
                        }
                    )

    shift_results: dict[int, tuple[int, float]] = {}
    geotagged = [p for p in photos if p["time_utc"] and p["exif_lat"] is not None]
    for shift_hr in (-2, -1, 0, 1, 2):
        shift_sec = shift_hr * 3600
        errs = []
        for p in geotagged:
            m = interpolate_gpx_strict(gpx, p["time_utc"].timestamp() + shift_sec)
            if m:
                errs.append(m_to_ft(haversine_m(p["exif_lat"], p["exif_lon"], m["lat"], m["lon"])))
        if errs:
            shift_results[shift_hr] = (len(errs), statistics.median(errs))

    best_shift = 0
    if shift_results:
        cur_n, cur_med = shift_results.get(0, (0, float("inf")))
        for hr, (n, med) in shift_results.items():
            if hr != 0 and n >= max(3, cur_n * 0.5) and med < cur_med * 0.5:
                if med < shift_results.get(best_shift, (0, float("inf")))[1]:
                    best_shift = hr

    return {
        "before": before,
        "inside": inside,
        "after": after,
        "no_time": no_time,
        "paired_errs": paired_errs,
        "track_dists": track_dists,
        "ele_diffs": ele_diffs,
        "outliers": outliers,
        "shift_results": shift_results,
        "best_shift": best_shift,
    }


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``check`` subcommand arguments onto ``parser``."""
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override paths.gpx_dir.")
    parser.add_argument("--photos-dir", type=Path, default=None, help="Override paths.photos_dir.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI arguments for alignment check."""
    parser = argparse.ArgumentParser(
        description="Read-only pre-flight check verifying photo EXIF vs. GPX track alignment."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Execute read-only EXIF vs. GPX alignment diagnostics across all trip days."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))

    gpx_dir = getattr(args, "gpx_dir", None) or cfg.paths.gpx_dir
    photos_root = getattr(args, "photos_dir", None) or cfg.paths.photos_dir
    local_tz = cfg.trip.tz
    tz_lbl = cfg.trip.tz_label

    if not gpx_dir.exists():
        raise FileNotFoundError(f"GPX directory not found: {gpx_dir.resolve()}")

    print("=" * 96)
    print(
        f"CAIRN-LOG :: MULTI-DAY METADATA & GPX ALIGNMENT CHECK  "
        f"(TZ={cfg.trip.timezone_name} [{tz_lbl}], HEIC={'ON' if HEIF_ENABLED else 'OFF'})"
    )
    print("=" * 96)

    gpx_files = sorted(gpx_dir.glob("*.gpx"))
    gpx_by_date: dict[str, list[dict]] = defaultdict(list)

    loaded_gpx = []
    for gf in gpx_files:
        g = load_gpx_file(gf, cfg, tolerate_errors=True)
        loaded_gpx.append(g)
        for d in g["dates_local"]:
            gpx_by_date[d].append(g)

    scan = scan_media_files(photos_root, cfg, extensions=cfg.media.image_exts)
    date_range = scan.plan.date_range

    photos_by_date: dict[str, list[dict]] = defaultdict(list)
    folders_by_date: dict[str, set[str]] = defaultdict(set)
    rollovers_by_date: dict[str, int] = defaultdict(int)
    skipped_date_range = 0

    for df in scan.media_files:
        meta = extract_media_item(df.path, df.parent_folder_name, cfg, fallback_filename_time=False)
        if meta is None:
            continue
        meta["folder_date"] = df.folder_date
        if meta["time_utc"] is not None:
            local_date = meta["time_utc"].astimezone(local_tz).strftime("%Y-%m-%d")
        else:
            local_date = df.folder_date or "<NO DATE>"

        if local_date != "<NO DATE>" and not in_date_range(local_date, date_range):
            skipped_date_range += 1
            continue

        photos_by_date[local_date].append(meta)
        folders_by_date[local_date].add(df.parent_folder_name)
        if df.folder_date and local_date != "<NO DATE>" and df.folder_date != local_date:
            rollovers_by_date[local_date] += 1

    for d_key in photos_by_date:
        photos_by_date[d_key].sort(
            key=lambda m: (
                m["time_utc"] is None,
                m["time_utc"] or datetime.max.replace(tzinfo=timezone.utc),
                m["filename"],
            )
        )

    photo_dates = {d for d in photos_by_date if d != "<NO DATE>"}
    print(f"\nPhoto source : {format_source_summary(scan)}")
    if scan.unmatched_exclude_patterns:
        print(
            f"[WARN] media.exclude_files pattern(s) matched 0 files: "
            f"{', '.join(scan.unmatched_exclude_patterns)}"
        )
    print(f"Discovered   : {len(photo_dates)} photo date(s) and {len(gpx_files)} GPX file(s).")
    multi_src_days = [d for d, gl in sorted(gpx_by_date.items()) if len(gl) > 1]
    if multi_src_days:
        resolved_preview = {g["date_local"]: g for g in resolve_day_gpx_tracks(loaded_gpx, cfg)}
        for md in multi_src_days:
            rg = resolved_preview.get(md)
            if rg:
                print(f"GPX priority : {md} -> primary `{rg['name']}` ({format_gpx_provenance(rg)})")
    if skipped_date_range:
        print(f"Date filter  : Skipped {skipped_date_range} photo(s) outside sources.yml date_range.")
    if scan.other_exts:
        print(f"Non-images   : {dict(scan.other_exts)} (ignored by alignment check; videos handled by `units`)")
    if scan.skipped_subdirs:
        preview = scan.skipped_subdirs[:8]
        extra = f" (+{len(scan.skipped_subdirs) - 8} more)" if len(scan.skipped_subdirs) > 8 else ""
        print(f"Skipped dirs : {preview}{extra}")

    collisions = find_filename_collisions(photos_by_date)
    if collisions:
        print("\n[!] SAME-DAY FILENAME COLLISIONS ACROSS SOURCE DIRECTORIES (will block `units`):")
        for c_date, dups in collisions.items():
            for fn, paths in dups:
                print(f"    - {c_date} :: {fn} -> {', '.join(str(p) for p in paths)}")

    orphan_gpx = [
        g for g in loaded_gpx
        if g["error"] or not any(d in photo_dates for d in g["dates_local"])
    ]
    if orphan_gpx:
        print("\n[!] GPX FILES WITHOUT MATCHING PHOTOS (OR WITH PARSE ERRORS):")
        for g in orphan_gpx:
            reason = f"ERROR: {g['error']}" if g["error"] else f"dates={g['dates_local'] or 'none'}"
            print(f"    - {g['name']} ({reason})")

    summary_rows = []
    detailed_sections = []

    for day_key in sorted(photos_by_date.keys()):
        photos = photos_by_date[day_key]
        matched_gpx = gpx_by_date.get(day_key, [])
        src_folders = sorted(folders_by_date.get(day_key, set()))
        folder_disp = ", ".join(src_folders[:3]) + (f" (+{len(src_folders) - 3} more)" if len(src_folders) > 3 else "")

        cameras = Counter(p["camera"] for p in photos)
        tzs = Counter(p["tz_offset_str"] or "missing" for p in photos)
        n_time = sum(p["time_utc"] is not None for p in photos)
        n_gps = sum(p["exif_lat"] is not None for p in photos)
        errs = [p for p in photos if p["error"]]

        detail_lines = [
            "-" * 96,
            f"DAY {day_key}  |  Source(s): {folder_disp}  |  Photos: {len(photos)} "
            f"(time={n_time}, GPS={n_gps}, errors={len(errs)})",
            f"  Cameras : {dict(cameras)}",
            f"  TZs     : {dict(tzs)}",
        ]
        if rollovers_by_date.get(day_key):
            detail_lines.append(
                f"  Rollover: {rollovers_by_date[day_key]} photo(s) re-bucketed into {day_key} "
                f"from another date-named folder using {tz_lbl} EXIF time"
            )
        day_non_imgs: Counter[str] = Counter()
        for sf in src_folders:
            day_non_imgs.update(scan.other_exts_by_dir.get(sf, Counter()))
        if day_non_imgs:
            detail_lines.append(f"  Skipped : non-image files in source folder(s) {dict(day_non_imgs)}")
        if errs:
            for e in errs[:5]:
                detail_lines.append(f"  [ERR] {e['filename']}: {e['error']}")

        if not matched_gpx:
            detail_lines.append("  [!] No matching GPX file found for this date.")
            summary_rows.append((day_key, "<NO GPX>", len(photos), "-", "-", "-", "-", "-", "-", "-"))
            detailed_sections.append("\n".join(detail_lines))
            continue

        for g in matched_gpx:
            pts = g["points"]
            if not pts:
                detail_lines.append(f"\n  GPX: {g['name']} -> [ERR] 0 timestamped trackpoints")
                summary_rows.append((day_key, g["name"], len(photos), 0, "-", "-", "-", "-", "-", "NO_PTS"))
                continue

            t0 = pts[0]["time_utc"].astimezone(local_tz)
            t1 = pts[-1]["time_utc"].astimezone(local_tz)
            dist_mi = pts[-1]["cum_mi"]
            eles = [p["ele_ft"] for p in pts if p["ele_ft"] is not None]
            ele_str = f"{eles[0]:,.0f}->{eles[-1]:,.0f}ft" if eles else "no ele"

            res = evaluate_alignment(photos, g, cfg)
            bia_str = f"{len(res['before'])}/{len(res['inside'])}/{len(res['after'])}"

            if res["paired_errs"]:
                med_ft = statistics.median(res["paired_errs"])
                max_ft = max(res["paired_errs"])
                med_str = f"{med_ft:5.1f}ft"
                max_str = f"{max_ft:6.1f}ft"
            else:
                med_ft = None
                med_str = "n/a"
                max_str = "n/a"

            ele_med_str = f"{statistics.median(res['ele_diffs']):+.0f}ft" if res["ele_diffs"] else "n/a"

            flags = []
            if res["best_shift"] != 0:
                flags.append(f"SHIFT {res['best_shift']:+d}h?")
            if res["outliers"]:
                flags.append(f"{len(res['outliers'])} out")
            if g["max_gap_min"] >= cfg.alignment.gpx_gap_warn_min:
                flags.append(f"gap {g['max_gap_min']:.0f}m")
            if len(g["dates_local"]) > 1:
                flags.append("multi-day GPX")
            flag_str = ", ".join(flags) if flags else "OK"

            summary_rows.append(
                (day_key, g["name"], len(photos), len(pts), f"{dist_mi:.2f}mi", bia_str, med_str, max_str, ele_med_str, flag_str)
            )

            detail_lines.append(
                f"\n  GPX: {g['name']}  ({len(pts):,} pts, {g['segments']} seg, "
                f"{t0:%H:%M}–{t1:%H:%M} {tz_lbl}, {dist_mi:.2f} mi, {ele_str}, "
                f"max_gap={g['max_gap_min']:.1f}m)"
            )
            detail_lines.append(
                f"    Window  : before={len(res['before'])}, inside={len(res['inside'])}, "
                f"after={len(res['after'])}, no_time={len(res['no_time'])}"
            )
            if res["before"]:
                b0 = res["before"][0]
                detail_lines.append(
                    f"    Earliest: {b0['filename']} ({b0['time_utc'].astimezone(local_tz):%H:%M:%S} {tz_lbl}, "
                    f"{(g['ts'][0] - b0['time_utc'].timestamp()) / 60:.1f}m before GPX)"
                )
            if res["after"]:
                a1 = res["after"][-1]
                detail_lines.append(
                    f"    Latest  : {a1['filename']} ({a1['time_utc'].astimezone(local_tz):%H:%M:%S} {tz_lbl}, "
                    f"+{(a1['time_utc'].timestamp() - g['ts'][-1]) / 60:.1f}m after GPX)"
                )
            if res["paired_errs"]:
                detail_lines.append(
                    f"    Spatial : paired={len(res['paired_errs'])}/{len(res['inside'])}, "
                    f"median={med_ft:.1f}ft, max={max(res['paired_errs']):.1f}ft, "
                    f"off_track_med={statistics.median(res['track_dists']):.1f}ft, "
                    f"ele_diff_med={ele_med_str}"
                )
            if res["best_shift"] != 0 or (med_ft is not None and med_ft > 50.0):
                detail_lines.append("    [!] Clock/TZ shift diagnostic:")
                for hr, (n, med) in sorted(res["shift_results"].items()):
                    mark = " <-- current" if hr == 0 else (" <-- BETTER" if hr == res["best_shift"] else "")
                    detail_lines.append(f"        Shift {hr:+2d}h : matched={n:3d}, median={med:7.1f} ft{mark}")
            if res["outliers"]:
                max_print = cfg.alignment.max_outliers_per_track
                detail_lines.append(
                    f"    Outliers (> {cfg.alignment.outlier_threshold_ft:.0f} ft): {len(res['outliers'])}"
                )
                for o in res["outliers"][:max_print]:
                    detail_lines.append(
                        f"      - {o['filename']:<28} {o['time_local']:%H:%M:%S} {tz_lbl} | "
                        f"err={o['err_ft']:6.0f}ft | off_trk={o['off_ft']:5.0f}ft | "
                        f"gpx_gap={o['gpx_gap_sec']:4.0f}s | {o['camera']}"
                    )
                if len(res["outliers"]) > max_print:
                    detail_lines.append(f"      ... and {len(res['outliers']) - max_print} more.")

        detailed_sections.append("\n".join(detail_lines))

    print("\nSUMMARY ACROSS ALL DAYS")
    header = (
        f"{'Date':<10} {'GPX File':<36} {'Pics':>4} {'Pts':>6} {'Dist':>7} "
        f"{'B/In/A':>9} {'MedErr':>7} {'MaxErr':>8} {'EleDif':>6}  Status"
    )
    print(header)
    print("-" * len(header))
    for row in summary_rows:
        date_s, gpx_s, pics, pts, dist, bia, med, mx, ele, status = row
        gpx_disp = gpx_s if len(gpx_s) <= 36 else gpx_s[:33] + "..."
        pts_disp = f"{pts:,}" if isinstance(pts, int) else str(pts)
        print(
            f"{date_s:<10} {gpx_disp:<36} {pics:>4} {pts_disp:>6} {dist:>7} "
            f"{bia:>9} {med:>7} {mx:>8} {ele:>6}  {status}"
        )

    print("\nPER-DAY DETAILS")
    for sec in detailed_sections:
        print(sec)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.alignment``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
