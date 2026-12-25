"""
cairn-log :: Biometrics, Stride & CGM Report Stage (`pipeline/biometrics_log.py`)
=================================================================================

Implements ``cairn biometrics``, rendering the Markdown step/stride/HR/sleep/CGM
report, multi-panel Matplotlib PNG chart, optional regular-grid wide CSV export,
and optional standalone ``trips/<slug>/biometrics/biometrics_*.csv`` archival slices.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from cairn_log.config import CairnConfig, save_resolved_config
from cairn_log.core.biometrics import analyze_trip_biometrics, archive_biometrics_slice
from cairn_log.core.day_selectors import select_date_strings
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.renderers.charts import render_biometrics_chart
from cairn_log.renderers.markdown_reports import format_biometrics_log_markdown
from cairn_log.renderers.telemetry_exports import export_wide_biometrics_csv


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn biometrics``."""
    parser.add_argument("--day", nargs="+", default=None, help="Filter analysis to specific day number(s) or YYYY-MM-DD date(s).")
    parser.add_argument("--all", action="store_true", help="Analyze all discovered GPX dates (overriding trip.default_days).")
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override GPX directory.")
    parser.add_argument("--out", type=Path, default=None, help="Output Markdown biometrics report path.")
    parser.add_argument("--csv-out", type=Path, default=None, help="Optional regular-grid wide biometrics CSV path.")
    parser.add_argument("--freq", default="5min", help="Time-grid interval for --csv-out (e.g. 5min, 30min, 1h).")
    parser.add_argument("--chart-out", type=Path, default=None, help="Output PNG biometrics chart path.")
    parser.add_argument(
        "--chart",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable or disable multi-panel biometrics PNG chart rendering.",
    )
    parser.add_argument(
        "--archive-slice",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Snapshot tall UTC biometrics_*.csv slices into trips/<slug>/biometrics/.",
    )


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn biometrics`` analysis and output rendering."""
    active_cfg = cfg
    if args.gpx_dir is not None:
        active_cfg = replace(active_cfg, paths=replace(active_cfg.paths, gpx_dir=Path(args.gpx_dir).resolve()))

    if args.day and args.all:
        select_date_strings([], args.day, True, active_cfg)

    tracks = load_gpx_dir_resolved(active_cfg.paths.gpx_dir, active_cfg)
    if tracks:
        keep_dates = set(
            select_date_strings(sorted({str(t["date_local"]) for t in tracks}), args.day, bool(args.all), active_cfg)
        )
        tracks = [t for t in tracks if str(t["date_local"]) in keep_dates]

    report = analyze_trip_biometrics(active_cfg, gpx_tracks=tracks)
    if report is None:
        print("No biometrics telemetry found for this trip (run 'cairn ingest' or check trips/<slug>/biometrics/).")
        return 0

    out_md = Path(args.out).resolve() if args.out else (active_cfg.paths.output_dir / "_biometrics_log.md")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(format_biometrics_log_markdown(report), encoding="utf-8")
    print(f"Wrote biometrics report: {out_md}")

    if args.chart:
        out_chart = (
            Path(args.chart_out).resolve()
            if args.chart_out
            else (active_cfg.paths.output_dir / "_biometrics_chart.png")
        )
        render_biometrics_chart(report, out_chart)
        print(f"Wrote biometrics chart : {out_chart}")

    if args.csv_out is not None:
        csv_path = export_wide_biometrics_csv(report, Path(args.csv_out).resolve(), freq_spec=str(args.freq))
        print(f"Wrote wide CSV         : {csv_path}")

    if args.archive_slice:
        slices = archive_biometrics_slice(active_cfg, report=report)
        if slices:
            print(f"Archived {len(slices)} biometrics slice(s) in {active_cfg.paths.biometrics_dir}")

    save_resolved_config(active_cfg, "biometrics")
    return 0
