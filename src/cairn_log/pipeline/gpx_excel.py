"""
cairn-log :: Multi-Day GPX & Telemetry Excel Workbook Stage (`gpx_excel.py`)
============================================================================

Implements ``cairn excel``, generating a local formatted ``.xlsx`` workbook by
default (Summary, daily GPX trackpoint tabs, optional Weather, Biometrics, and
Energy tabs) and uploading to Google Sheets only when ``--upload`` or
``--upload-only`` is explicitly passed.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from cairn_log.config import CairnConfig, save_resolved_config
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.energy import analyze_trip_energy
from cairn_log.core.gpx_io import load_gpx_dir_resolved, load_optional_waypoints
from cairn_log.core.day_selectors import select_date_strings
from cairn_log.core.weather import analyze_trip_weather
from cairn_log.renderers.excel_workbook import build_trip_excel_workbook
from cairn_log.services.google_drive import upload_workbook_to_google_sheet


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn excel``."""
    parser.add_argument("--day", nargs="+", default=None, help="Include only specific day number(s) or YYYY-MM-DD date(s).")
    parser.add_argument("--all", action="store_true", help="Include all discovered GPX dates (overriding trip.default_days).")
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override GPX directory.")
    parser.add_argument("--out", type=Path, default=None, help="Output .xlsx workbook file path.")
    parser.add_argument("--waypoints", type=Path, default=None, help="Optional waypoints CSV file path.")
    parser.add_argument(
        "--weather",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include or omit Weather Summary & Hourly tabs.",
    )
    parser.add_argument(
        "--biometrics",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include or omit Biometrics Summary & Hourly tabs.",
    )
    parser.add_argument(
        "--energy",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include or omit Energy Summary & Hourly tabs.",
    )
    parser.add_argument(
        "--hourly",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include or omit hourly Weather, Biometrics, and Energy worksheet tabs.",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload the generated .xlsx workbook to Google Drive as a Google Sheet.",
    )
    parser.add_argument(
        "--upload-only",
        action="store_true",
        help="Upload an existing local .xlsx workbook to Google Drive without rebuilding.",
    )
    parser.add_argument("--title", default=None, help="Override Google Sheet title when uploading.")
    parser.add_argument("--folder-id", default=None, help="Override destination Google Drive folder ID when uploading.")


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn excel`` local workbook build and optional Google Drive upload."""
    active_cfg = cfg
    if args.gpx_dir is not None:
        active_cfg = replace(active_cfg, paths=replace(active_cfg.paths, gpx_dir=Path(args.gpx_dir).resolve()))

    default_xlsx = active_cfg.paths.output_dir / active_cfg.excel_upload.output_filename
    out_xlsx = Path(args.out).resolve() if args.out else default_xlsx

    if not args.upload_only:
        if args.day and args.all:
            select_date_strings([], args.day, True, active_cfg)
        tracks = load_gpx_dir_resolved(active_cfg.paths.gpx_dir, active_cfg)
        if not tracks:
            raise FileNotFoundError(f"No GPX files found in {active_cfg.paths.gpx_dir}")
        keep_dates = set(
            select_date_strings(sorted({str(t["date_local"]) for t in tracks}), args.day, bool(args.all), active_cfg)
        )
        tracks = [t for t in tracks if str(t["date_local"]) in keep_dates]

        wp_path = Path(args.waypoints).resolve() if args.waypoints else active_cfg.paths.waypoints_csv
        waypoints = (
            load_optional_waypoints(wp_path)
            if active_cfg.excel_upload.include_waypoints_sheet or args.waypoints
            else []
        )

        inc_wx = active_cfg.weather.include_in_excel if args.weather is None else bool(args.weather)
        inc_bio = active_cfg.biometrics.include_in_excel if args.biometrics is None else bool(args.biometrics)
        inc_en = active_cfg.energy.include_in_excel if args.energy is None else bool(args.energy)

        inc_wx_hr = active_cfg.weather.include_hourly_sheet if args.hourly is None else bool(args.hourly)
        inc_bio_hr = active_cfg.biometrics.include_hourly_sheet if args.hourly is None else bool(args.hourly)
        inc_en_hr = active_cfg.energy.include_hourly_sheet if args.hourly is None else bool(args.hourly)

        wx_rep = analyze_trip_weather(active_cfg, gpx_tracks=tracks) if inc_wx else None
        bio_rep = analyze_trip_biometrics(active_cfg, gpx_tracks=tracks) if (inc_bio or inc_en) else None
        en_rep = analyze_trip_energy(active_cfg, gpx_tracks=tracks, bio_report=bio_rep) if inc_en else None

        build_trip_excel_workbook(
            active_cfg,
            tracks,
            out_xlsx,
            waypoints=waypoints,
            weather_rep=wx_rep if inc_wx else None,
            include_weather_hourly=inc_wx_hr,
            bio_rep=bio_rep if inc_bio else None,
            include_bio_hourly=inc_bio_hr,
            energy_rep=en_rep if inc_en else None,
            include_energy_hourly=inc_en_hr,
        )
        save_resolved_config(active_cfg, "excel")
        print(f"Wrote Excel workbook: {out_xlsx}")
    elif not out_xlsx.is_file():
        raise FileNotFoundError(f"Cannot --upload-only; workbook does not exist: {out_xlsx}")

    if args.upload or args.upload_only:
        sheet_title = args.title or active_cfg.excel_upload.drive_sheet_title
        folder_id = args.folder_id if args.folder_id is not None else active_cfg.excel_upload.drive_folder_id
        file_id, web_url = upload_workbook_to_google_sheet(
            out_xlsx,
            sheet_title=sheet_title,
            credentials_path=active_cfg.paths.credentials_path,
            token_path=active_cfg.paths.token_path,
            folder_id=folder_id,
        )
        print(f"Uploaded Google Sheet ({file_id}): {web_url or file_id}")

    return 0
