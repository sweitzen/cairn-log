"""
cairn-log :: Standalone NAS Trip Archival Stage (`pipeline/archive.py`)
=======================================================================

Implements ``cairn archive``, snapshotting self-contained tall UTC weather and
biometrics CSV slices, ``energy/resolved_energy.yml``, and host-path-free
``trip.lock.yml`` inside ``trips/<slug>/`` while leaving ``output/`` disposable.
"""

from __future__ import annotations

import argparse

from cairn_log.config import CairnConfig
from cairn_log.core.archive import archive_trip_workspace


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn archive``."""
    parser.add_argument(
        "--weather",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include tall UTC weather_samples.csv slice under trips/<slug>/weather/.",
    )
    parser.add_argument(
        "--biometrics",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include tall UTC biometrics_*.csv slices under trips/<slug>/biometrics/.",
    )
    parser.add_argument(
        "--energy",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include durable energy/resolved_energy.yml snapshot under trips/<slug>/energy/.",
    )
    parser.add_argument(
        "--lock",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Write portable workstation-path-free trips/<slug>/trip.lock.yml.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect archival slices that would be snapshotted without writing files.",
    )


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn archive`` for the active trip workspace."""
    report = archive_trip_workspace(
        cfg,
        include_weather=bool(args.weather),
        include_biometrics=bool(args.biometrics),
        include_energy=bool(args.energy),
        include_lock=bool(args.lock),
        dry_run=bool(args.dry_run),
    )

    prefix = "[DRY RUN] " if args.dry_run else ""
    print(f"{prefix}Archived standalone trip snapshots under {report.trip_root}:")
    print(f"  weather slice      : {report.weather_slice or 'none'}")
    print(
        f"  biometrics slices  : "
        f"{', '.join(p.name for p in report.biometrics_slices) if report.biometrics_slices else 'none'}"
    )
    print(f"  energy snapshot    : {report.energy_snapshot or 'none'}")
    print(f"  portable trip lock : {report.lock_file or 'none'}")
    return 0
