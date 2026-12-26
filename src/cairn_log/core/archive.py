"""
cairn-log :: Standalone NAS Trip Workspace Archiver (`archive.py`)
==================================================================

Snapshots a trip workspace into a 100% self-contained, host-path-free archive
inside ``trips/<slug>/`` while keeping ``trips/<slug>/output/`` strictly
disposable:
  1. ``weather/weather_samples.csv`` — tall UTC weather + calibration slice
  2. ``biometrics/biometrics_*.csv`` — tall UTC resolved biometrics & activities
  3. ``energy/resolved_energy.yml`` — standalone athlete, food catalog & fuel log
  4. ``trip.lock.yml`` — portable resolved configuration free of host paths
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from cairn_log.config import CairnConfig, save_trip_lock
from cairn_log.core.biometrics import analyze_trip_biometrics, archive_biometrics_slice
from cairn_log.core.energy import analyze_trip_energy, save_resolved_energy_snapshot
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.telemetry_slices import (
    BIO_ACTIVITIES_SLICE_FILENAME,
    BIO_SAMPLES_SLICE_FILENAME,
    BIO_SLEEP_SLICE_FILENAME,
    BIO_STEPS_SLICE_FILENAME,
    WEATHER_SLICE_FILENAME,
)
from cairn_log.core.weather import archive_weather_slice
from cairn_log.domain.constants import RESOLVED_ENERGY_FILENAME, TRIP_LOCK_FILENAME


@dataclass
class ArchiveReport:
    """Files written (or planned in dry-run) during ``archive_trip_workspace``."""

    trip_root: Path
    dry_run: bool
    weather_slice: Path | None = None
    biometrics_slices: list[Path] = field(default_factory=list)
    energy_snapshot: Path | None = None
    lock_file: Path | None = None


def archive_trip_workspace(
    cfg: CairnConfig,
    *,
    include_weather: bool = True,
    include_biometrics: bool = True,
    include_energy: bool = True,
    include_lock: bool = True,
    dry_run: bool = False,
) -> ArchiveReport:
    """Materialize all standalone NAS telemetry slices and ``trip.lock.yml`` inside ``cfg.trip_root``."""
    if cfg.trip_root is None:
        raise ValueError("Cannot archive without an active trip workspace.")

    out = ArchiveReport(trip_root=cfg.trip_root, dry_run=dry_run)
    tracks = load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)

    if include_weather and cfg.weather.enabled and tracks:
        if dry_run:
            if cfg.paths.shared_telemetry_db.is_file() or (cfg.paths.weather_dir / WEATHER_SLICE_FILENAME).is_file():
                out.weather_slice = cfg.paths.weather_dir / WEATHER_SLICE_FILENAME
        else:
            out.weather_slice = archive_weather_slice(cfg, tracks=tracks)

    bio_rep = (
        analyze_trip_biometrics(cfg, gpx_tracks=tracks, prefer_sqlite=True)
        if (include_biometrics and cfg.biometrics.enabled and tracks)
        else None
    )
    if include_biometrics and bio_rep is not None:
        if dry_run:
            if bio_rep.resolved_steps:
                out.biometrics_slices.append(cfg.paths.biometrics_dir / BIO_STEPS_SLICE_FILENAME)
            if bio_rep.resolved_samples:
                out.biometrics_slices.append(cfg.paths.biometrics_dir / BIO_SAMPLES_SLICE_FILENAME)
            if bio_rep.resolved_sleep:
                out.biometrics_slices.append(cfg.paths.biometrics_dir / BIO_SLEEP_SLICE_FILENAME)
            if bio_rep.activities:
                out.biometrics_slices.append(cfg.paths.biometrics_dir / BIO_ACTIVITIES_SLICE_FILENAME)
        else:
            out.biometrics_slices = archive_biometrics_slice(cfg, report=bio_rep)

    if include_energy and cfg.energy.enabled and tracks:
        en_rep = analyze_trip_energy(cfg, gpx_tracks=tracks, bio_report=bio_rep, prefer_shared=True)
        if en_rep is not None:
            snap_target = cfg.paths.energy_dir / RESOLVED_ENERGY_FILENAME
            if dry_run:
                out.energy_snapshot = snap_target
            else:
                out.energy_snapshot = save_resolved_energy_snapshot(en_rep, snap_target, cfg=cfg)

    if include_lock:
        lock_target = cfg.trip_root / TRIP_LOCK_FILENAME
        if dry_run:
            out.lock_file = lock_target
        else:
            out.lock_file = save_trip_lock(cfg, command_name="archive")

    return out
