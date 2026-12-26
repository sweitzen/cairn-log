"""
cairn-log :: Photo-vs-GPX Alignment & Clock Drift Stage (`pipeline/alignment.py`)
=================================================================================

Implements ``cairn check``, orchestrating photo-to-GPX spatial alignment,
camera clock-skew diagnostics, and Markdown report generation via ``core.gpx_io``
and ``renderers.markdown_reports``.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from cairn_log.config import CairnConfig, resolve_cli_path, save_resolved_config
from cairn_log.core.day_selectors import select_date_strings
from cairn_log.core.gpx_alignment import evaluate_photo_gpx_alignment
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.photo_sources import find_filename_collisions
from cairn_log.core.trip_plan import scan_localized_media
from cairn_log.domain.yaml_io import coerce_yaml_finite_float
from cairn_log.renderers.markdown_reports import format_alignment_report_markdown


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn check``."""
    parser.add_argument("--photos-dir", type=Path, default=None, help="Override photos directory or sources.yml path.")
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override GPX directory.")
    parser.add_argument("--out", type=Path, default=None, help="Optional Markdown alignment report output file path.")
    parser.add_argument("--day", nargs="+", default=None, help="Filter diagnostics to specific day number(s) or YYYY-MM-DD date(s).")
    parser.add_argument("--all", action="store_true", help="Inspect all discovered dates.")
    parser.add_argument("--outlier-ft", type=float, default=None, help="Spatial error threshold in feet for flagging outliers.")


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn check`` photo-to-GPX alignment diagnostics."""
    active_cfg = cfg.with_paths(
        photos_dir=resolve_cli_path(args.photos_dir),
        gpx_dir=resolve_cli_path(args.gpx_dir),
    )

    if args.outlier_ft is not None:
        outlier_ft = coerce_yaml_finite_float(args.outlier_ft, "--outlier-ft")
        if outlier_ft < 0.0:
            raise ValueError(f"'--outlier-ft' must be >= 0.0, got {outlier_ft}.")
    else:
        outlier_ft = active_cfg.telemetry.outlier_threshold_ft
    tracks = load_gpx_dir_resolved(active_cfg.paths.gpx_dir, active_cfg)
    gpx_by_date = {str(t["date_local"]): t for t in tracks}

    localized = scan_localized_media(active_cfg.paths.photos_dir, active_cfg)
    items_by_date = localized.items_by_date

    all_dates = sorted(set(gpx_by_date.keys()) | set(items_by_date.keys()))
    if not all_dates:
        print("No GPX tracks or media files discovered.")
        return 0

    target_dates = select_date_strings(all_dates, args.day, bool(args.all), active_cfg)
    collisions = find_filename_collisions({d: items_by_date.get(d, []) for d in target_dates})
    day_rows, outliers = evaluate_photo_gpx_alignment(
        target_dates, gpx_by_date, items_by_date, outlier_ft=outlier_ft
    )
    report_text = format_alignment_report_markdown(
        active_cfg.trip_slug or "trip",
        day_rows,
        outliers,
        collisions,
        outlier_ft=outlier_ft,
    )
    print(report_text.rstrip())

    out_path = resolve_cli_path(args.out)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report_text, encoding="utf-8")
        print(f"\nWrote alignment report: {out_path}")
        if out_path.is_relative_to(active_cfg.paths.output_dir.resolve()):
            save_resolved_config(active_cfg, "check")

    return 0
