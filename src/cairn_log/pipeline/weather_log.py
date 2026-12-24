"""
cairn-log :: Weather & Microclimate Report Stage (`pipeline/weather_log.py`)
============================================================================

Implements ``cairn weather``, generating the Markdown psychrometrics & tent
microclimate report, 3-panel Matplotlib PNG chart, optional wide minute CSV
export, and optional standalone ``trips/<slug>/weather/weather_samples.csv``
archival slice.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from cairn_log.config import CairnConfig, save_resolved_config
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.trip_plan import select_date_strings
from cairn_log.core.weather import (
    analyze_trip_weather,
    archive_weather_slice,
    export_wide_weather_csv,
)
from cairn_log.renderers.charts import render_weather_chart
from cairn_log.renderers.markdown_reports import format_weather_log_markdown


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn weather``."""
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override GPX directory.")
    parser.add_argument("--out", type=Path, default=None, help="Output Markdown weather report path.")
    parser.add_argument("--csv-out", type=Path, default=None, help="Optional wide minute-grid ambient weather CSV path.")
    parser.add_argument("--chart-out", type=Path, default=None, help="Output PNG weather chart path.")
    parser.add_argument(
        "--chart",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable or disable 3-panel weather PNG chart rendering.",
    )
    parser.add_argument(
        "--archive-slice",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Snapshot tall UTC weather_samples.csv into trips/<slug>/weather/.",
    )


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn weather`` analysis and output rendering."""
    active_cfg = cfg
    if args.gpx_dir is not None:
        active_cfg = replace(active_cfg, paths=replace(active_cfg.paths, gpx_dir=Path(args.gpx_dir).resolve()))

    tracks = load_gpx_dir_resolved(active_cfg.paths.gpx_dir, active_cfg)
    if tracks and active_cfg.trip.default_days:
        keep_dates = set(select_date_strings(sorted({str(t["date_local"]) for t in tracks}), None, False, active_cfg))
        tracks = [t for t in tracks if str(t["date_local"]) in keep_dates]

    report = analyze_trip_weather(active_cfg, gpx_tracks=tracks)
    if report is None:
        print("No weather telemetry found for this trip (run 'cairn ingest' or check trips/<slug>/weather/).")
        return 0

    out_md = Path(args.out).resolve() if args.out else (active_cfg.paths.output_dir / "_weather_log.md")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(format_weather_log_markdown(report), encoding="utf-8")
    print(f"Wrote weather report: {out_md}")

    if args.chart:
        out_chart = Path(args.chart_out).resolve() if args.chart_out else (active_cfg.paths.output_dir / "_weather_chart.png")
        render_weather_chart(report, out_chart)
        print(f"Wrote weather chart : {out_chart}")

    if args.csv_out is not None:
        csv_path = export_wide_weather_csv(report, Path(args.csv_out).resolve())
        print(f"Wrote wide CSV      : {csv_path}")

    if args.archive_slice:
        slice_path = archive_weather_slice(active_cfg, tracks=tracks)
        if slice_path is not None:
            print(f"Archived trip slice : {slice_path}")

    save_resolved_config(active_cfg, "weather")
    return 0
