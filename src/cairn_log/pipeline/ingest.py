"""
cairn-log :: Unified SQLite Telemetry Ingestion Stage (`pipeline/ingest.py`)
============================================================================

Implements ``cairn ingest`` for importing Govee ``.zip``/``.csv`` sensor logs,
Google Fit Takeout ``.zip`` archives, Garmin ``.fit`` files (or directories),
and LibreView CGM ``.csv`` files into ``shared/telemetry.sqlite``.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from cairn_log.config import CairnConfig
from cairn_log.core.ingest import ingest_telemetry_sources
from cairn_log.core.telemetry_db import TelemetryDB, read_telemetry_db_stats


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn ingest``."""
    parser.add_argument(
        "sources",
        nargs="*",
        type=Path,
        help="Input telemetry files or directories (.zip, .csv, .fit).",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Explicit device/source ID override for single-sensor CSV or FIT imports.",
    )
    parser.add_argument(
        "--tz-window",
        action="append",
        default=None,
        metavar="START..END=IANA_TZ",
        help="Timezone window override for naive-local sensor CSVs (repeatable).",
    )
    parser.add_argument(
        "--timeline",
        type=Path,
        default=None,
        help="Optional Google Timeline JSON path for automatic travel timezone window extraction.",
    )
    parser.add_argument(
        "--timeline-tz",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable or disable automatic travel timezone window extraction from Timeline JSON.",
    )
    parser.add_argument(
        "--export-gpx-dir",
        type=Path,
        default=None,
        help="Optional directory where GPS-bearing Garmin .fit activities are exported as GPX 1.1.",
    )
    parser.add_argument(
        "--delete-weather-device",
        default=None,
        metavar="DEVICE_ID",
        help="Remove all weather_samples rows for DEVICE_ID from shared/telemetry.sqlite.",
    )
    parser.add_argument("--force", action="store_true", help="Re-import files even if SHA-256 is already logged.")
    parser.add_argument("--dry-run", action="store_true", help="Parse and validate files without mutating SQLite.")


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn ingest`` against ``shared/telemetry.sqlite``."""
    active_cfg = cfg
    if args.timeline is not None:
        t_path = Path(args.timeline).resolve()
        active_cfg = replace(cfg, paths=replace(cfg.paths, timeline_json=t_path))

    if args.delete_weather_device:
        dev_id = str(args.delete_weather_device).strip().lower()
        db_path = active_cfg.paths.shared_telemetry_db
        if not db_path.is_file():
            print(f"No telemetry database found at {db_path}; nothing to delete.")
        elif args.dry_run:
            print(f"[DRY RUN] Would delete weather samples for device '{dev_id}' from {db_path}.")
        else:
            with TelemetryDB(db_path, create=True) as db:
                removed = db.delete_weather_device_samples(dev_id)
            print(f"Deleted {removed:,} weather row(s) for device '{dev_id}' from {db_path}.")

    if not args.sources and args.delete_weather_device:
        return 0

    export_dir = Path(args.export_gpx_dir).resolve() if args.export_gpx_dir else None
    explicit_sources = [Path(p).resolve() for p in args.sources] if args.sources else None
    summary = ingest_telemetry_sources(
        active_cfg,
        sources=explicit_sources,
        device_override=args.device,
        tz_window_specs=args.tz_window,
        use_timeline_tz=bool(args.timeline_tz),
        export_gpx_dir=export_dir,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )

    if not args.sources and not summary.items:
        stats = read_telemetry_db_stats(active_cfg.paths.shared_telemetry_db)
        if stats.exists:
            print(
                f"Telemetry DB: {stats.db_path} ({stats.ingest_count} file(s), "
                f"{stats.weather_row_count:,} weather rows, {stats.bio_step_rows:,} step rows)"
            )
        else:
            print("Pass one or more .zip, .csv, or .fit paths to 'cairn ingest <path> ...'.")
        return 0

    prefix = "[DRY RUN] " if args.dry_run else ""
    print(f"{prefix}Telemetry Ingest -> {summary.db_path}")
    exported_gpx: list[Path] = []
    for item in summary.items:
        status = "SKIP (cached sha256)" if item.status == "skipped" else f"{item.adapter} ({item.rows_written:,} rows)"
        detail_str = f" [{item.detail}]" if item.detail else ""
        print(f"  {item.path.name:<36s} : {status}{detail_str}")
        if item.exported_gpx is not None:
            exported_gpx.append(item.exported_gpx)
    if exported_gpx:
        print(f"  Exported {len(exported_gpx)} Garmin GPX track(s):")
        for gp in exported_gpx:
            print(f"    - {gp}")
    return 0
