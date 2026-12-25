"""
cairn-log :: Unified Global SQLite Telemetry Ingester (`ingest.py`)
===================================================================

Idempotently imports weather and biometrics vendor exports into
``shared/telemetry.sqlite`` (keyed by SHA-256 file hash in ``ingest_log``):
  - Govee thermo-hygrometer ``.zip`` bundles and ``.csv`` files
  - Google Fit Takeout ``.zip`` archives
  - Abbott FreeStyle LibreView CGM ``.csv`` exports (with travel TZ windows)
  - Garmin ``.fit`` activity/wellness files (with optional GPX 1.1 export)
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import fnmatch
import hashlib
from pathlib import Path

from cairn_log.adapters.garmin_fit import (
    is_garmin_fit_file,
    parse_garmin_fit_file,
)
from cairn_log.adapters.google_fit import (
    is_google_fit_takeout_zip,
    parse_google_fit_takeout_zip,
)
from cairn_log.adapters.govee import (
    infer_govee_device_id,
    is_govee_csv_file,
    is_govee_zip_file,
    parse_govee_csv_file,
    parse_govee_zip_file,
)
from cairn_log.adapters.libreview import (
    is_libreview_glucose_csv,
    parse_libreview_csv,
)
from cairn_log.config import CairnConfig
from cairn_log.core.route_synth import export_garmin_track_to_gpx
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.core.tz_history import resolve_combined_tz_windows
from cairn_log.domain.telemetry_models import IngestLogRecord


@dataclass
class IngestItemReport:
    """Outcome record for a single candidate file examined by ``ingest_telemetry_sources``."""

    path: Path
    adapter: str
    status: str
    rows_written: int = 0
    detail: str = ""
    exported_gpx: Path | None = None


@dataclass
class IngestSummary:
    """Aggregated outcome across all files processed in an ingestion run."""

    db_path: Path
    dry_run: bool
    tz_sources: list[str] = field(default_factory=list)
    items: list[IngestItemReport] = field(default_factory=list)

    @property
    def imported_count(self) -> int:
        """Count of files newly imported (or previewed in dry-run)."""
        return sum(1 for it in self.items if it.status in ("imported", "dry-run"))

    @property
    def skipped_count(self) -> int:
        """Count of unchanged files skipped by SHA-256 hash."""
        return sum(1 for it in self.items if it.status == "skipped")


def compute_file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute hex SHA-256 digest of ``path`` on disk using streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _is_fixed_utc_tz_name(tz_name: str | None) -> bool:
    """Return ``True`` when ``tz_name`` denotes fixed UTC rather than a floating local zone."""
    cleaned = (tz_name or "UTC").strip().upper()
    return cleaned in ("UTC", "Z", "ETC/UTC", "UTC+00:00", "UTC-00:00", "UTC+0", "UTC-0")


def _matches_configured_ingest_glob(path: Path, cfg: CairnConfig) -> bool:
    """Return ``True`` if ``path.name`` matches any configured weather or biometrics filename glob."""
    low = path.name.lower()
    if cfg.weather.enabled:
        for sensor in cfg.weather.sensors:
            if low == sensor.file.lower() or fnmatch.fnmatch(low, sensor.zip_glob.lower()):
                return True
        if fnmatch.fnmatch(low, "thermo_hygro*"):
            return True
    if cfg.biometrics.enabled:
        if fnmatch.fnmatch(low, cfg.biometrics.takeout_zip_glob.lower()):
            return True
        if fnmatch.fnmatch(low, cfg.biometrics.garmin_fit_glob.lower()):
            return True
        if cfg.biometrics.libreview.enabled and fnmatch.fnmatch(low, cfg.biometrics.libreview.file_glob.lower()):
            return True
    return False


def _discover_candidate_files(sources: list[Path] | None, cfg: CairnConfig) -> list[Path]:
    """Expand explicit file/directory ``sources`` (or default ``shared/`` directory) into sorted files."""
    explicit_sources = bool(sources)
    roots = list(sources) if sources else [cfg.paths.shared_dir]
    seen: set[Path] = set()
    candidates: list[Path] = []

    for root in roots:
        target = root.expanduser()
        if target.is_file():
            rp = target.resolve()
            if rp not in seen:
                seen.add(rp)
                candidates.append(rp)
        elif target.is_dir():
            entries = sorted(target.rglob("*")) if explicit_sources else sorted(target.iterdir())
            for child in entries:
                if not child.is_file():
                    continue
                if any(part.startswith(".") for part in child.relative_to(target).parts):
                    continue
                if child.suffix.lower() not in (".zip", ".csv", ".fit"):
                    continue
                if not explicit_sources and not _matches_configured_ingest_glob(child, cfg):
                    continue
                rp = child.resolve()
                if rp not in seen:
                    seen.add(rp)
                    candidates.append(rp)
    return candidates


def _resolve_govee_sensor_meta(
    path: Path,
    cfg: CairnConfig,
    explicit_device: str | None,
) -> tuple[str, str | None]:
    """Match ``path`` against configured ``weather.sensors`` or infer a clean sensor ID."""
    if explicit_device:
        dev_id = explicit_device.strip().lower()
        for s in cfg.weather.sensors:
            if s.id.lower() == dev_id:
                return dev_id, s.label
        return dev_id, f"Sensor {dev_id.upper()}"

    low_name = path.name.lower()
    for s in cfg.weather.sensors:
        if fnmatch.fnmatch(low_name, s.zip_glob.lower()) or low_name == s.file.lower():
            return s.id.lower(), s.label
    dev_id = infer_govee_device_id(path)
    return dev_id, f"Sensor {dev_id.upper()}"


def _classify_source_adapter(path: Path, cfg: CairnConfig) -> str | None:
    """Detect which enabled vendor adapter handles ``path``, or return ``None`` if unrecognized."""
    ext = path.suffix.lower()
    if ext == ".fit" and cfg.biometrics.enabled and is_garmin_fit_file(path):
        return "garmin_fit"
    if ext == ".zip":
        if cfg.biometrics.enabled and is_google_fit_takeout_zip(path):
            return "google_fit"
        if cfg.weather.enabled and is_govee_zip_file(path):
            return "govee_zip"
    if ext == ".csv":
        if cfg.biometrics.enabled and cfg.biometrics.libreview.enabled and is_libreview_glucose_csv(path):
            return "libreview_cgm"
        if cfg.weather.enabled and is_govee_csv_file(path):
            return "govee_csv"
    return None


def ingest_telemetry_sources(
    cfg: CairnConfig,
    *,
    sources: list[Path] | None = None,
    device_override: str | None = None,
    tz_window_specs: list[str] | tuple[str, ...] = (),
    use_timeline_tz: bool = True,
    export_gpx_dir: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> IngestSummary:
    """Auto-detect and ingest vendor telemetry archives into ``cfg.paths.shared_telemetry_db``."""
    db_path = cfg.paths.shared_telemetry_db
    wx_windows, wx_tz_sources = resolve_combined_tz_windows(
        cfg,
        cli_specs=tz_window_specs,
        use_timeline=use_timeline_tz,
        base_tz=cfg.weather.export_tz,
        config_specs=(),
        include_auto_timeline=not _is_fixed_utc_tz_name(cfg.weather.export_timezone),
    )
    lr_windows, lr_tz_sources = resolve_combined_tz_windows(
        cfg,
        cli_specs=tz_window_specs,
        use_timeline=use_timeline_tz,
        base_tz=cfg.biometrics.libreview.home_tz,
        config_specs=cfg.biometrics.libreview.timezone_windows,
        include_auto_timeline=True,
    )
    tz_sources = list(dict.fromkeys([*lr_tz_sources, *wx_tz_sources]))
    summary = IngestSummary(db_path=db_path, dry_run=dry_run, tz_sources=tz_sources)

    candidates = _discover_candidate_files(sources, cfg)
    matched_files: list[tuple[Path, str]] = []
    for cand in candidates:
        adapter = _classify_source_adapter(cand, cfg)
        if adapter is not None:
            matched_files.append((cand, adapter))

    if not matched_files:
        return summary

    existing_hashes: set[str] = set()
    if not force and db_path.is_file():
        with TelemetryDB(db_path, create=False) as ro_db:
            existing_hashes = ro_db.get_ingested_sha256s()

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with ExitStack() as stack:
        db_ctx = stack.enter_context(TelemetryDB(db_path, create=True)) if not dry_run else None

        for path, adapter in matched_files:
            sha = compute_file_sha256(path)
            if not force and sha in existing_hashes:
                summary.items.append(
                    IngestItemReport(path=path, adapter=adapter, status="skipped", detail=f"SHA-256 {sha[:12]} unchanged")
                )
                continue

            if adapter in ("govee_zip", "govee_csv"):
                dev_id, lbl = _resolve_govee_sensor_meta(path, cfg, device_override)
                parsed_wx = (
                    parse_govee_zip_file(
                        path, device_id=dev_id, label=lbl, export_tz=cfg.weather.export_tz, timezone_windows=wx_windows
                    )
                    if adapter == "govee_zip"
                    else parse_govee_csv_file(
                        path, device_id=dev_id, label=lbl, export_tz=cfg.weather.export_tz, timezone_windows=wx_windows
                    )
                )
                n_rows = len(parsed_wx.rows)
                if db_ctx is not None:
                    with db_ctx.conn:
                        db_ctx.register_device(parsed_wx.device)
                        db_ctx.upsert_weather_samples(parsed_wx.rows)
                        db_ctx.record_ingest(
                            IngestLogRecord(
                                sha, path.name, f"{adapter}:{dev_id}", now_iso, n_rows, parsed_wx.min_ts_ms, parsed_wx.max_ts_ms
                            )
                        )
                summary.items.append(
                    IngestItemReport(
                        path=path,
                        adapter=adapter,
                        status="dry-run" if dry_run else "imported",
                        rows_written=n_rows,
                        detail=f"device={dev_id} ({n_rows:,} weather samples)",
                    )
                )

            elif adapter == "google_fit":
                parsed_gf = parse_google_fit_takeout_zip(path)
                n_rows = len(parsed_gf.steps) + len(parsed_gf.samples) + len(parsed_gf.sleep)
                if db_ctx is not None:
                    with db_ctx.conn:
                        for dev in parsed_gf.devices:
                            db_ctx.register_device(dev)
                        db_ctx.upsert_bio_steps(parsed_gf.steps)
                        db_ctx.upsert_bio_samples(parsed_gf.samples)
                        db_ctx.upsert_bio_sleep(parsed_gf.sleep)
                        db_ctx.record_ingest(
                            IngestLogRecord(sha, path.name, adapter, now_iso, n_rows, parsed_gf.min_ts_ms, parsed_gf.max_ts_ms)
                        )
                summary.items.append(
                    IngestItemReport(
                        path=path,
                        adapter=adapter,
                        status="dry-run" if dry_run else "imported",
                        rows_written=n_rows,
                        detail=(
                            f"steps={len(parsed_gf.steps):,}, samples={len(parsed_gf.samples):,}, "
                            f"sleep={len(parsed_gf.sleep):,}"
                        ),
                    )
                )

            elif adapter == "libreview_cgm":
                src_id = (device_override or cfg.biometrics.libreview.source_id).strip()
                parsed_lr = parse_libreview_csv(
                    path,
                    source_id=src_id,
                    home_tz=cfg.biometrics.libreview.home_tz,
                    timezone_windows=lr_windows,
                )
                n_rows = len(parsed_lr.samples)
                if db_ctx is not None:
                    with db_ctx.conn:
                        db_ctx.register_device(parsed_lr.device)
                        db_ctx.upsert_bio_samples(parsed_lr.samples)
                        db_ctx.record_ingest(
                            IngestLogRecord(sha, path.name, adapter, now_iso, n_rows, parsed_lr.min_ts_ms, parsed_lr.max_ts_ms)
                        )
                summary.items.append(
                    IngestItemReport(
                        path=path,
                        adapter=adapter,
                        status="dry-run" if dry_run else "imported",
                        rows_written=n_rows,
                        detail=(
                            f"{parsed_lr.unit_detected}, historic={parsed_lr.historic_points:,}, "
                            f"scans={parsed_lr.scan_points}, deinterleaved_hrs={parsed_lr.deinterleaved_hours}"
                        ),
                    )
                )

            elif adapter == "garmin_fit":
                src_id = (device_override or "garmin_watch").strip()
                parsed_fit = parse_garmin_fit_file(path, source_id=src_id, local_tz=cfg.trip.tz)
                gpx_written: Path | None = None
                activities_to_save = list(parsed_fit.activities)
                if export_gpx_dir is not None and not dry_run:
                    gpx_written = export_garmin_track_to_gpx(parsed_fit, export_gpx_dir, cfg.trip.tz)
                    if gpx_written is not None and activities_to_save:
                        gps_counts: dict[str, int] = {}
                        for rec in parsed_fit.activity_records:
                            if rec.lat is not None and rec.lon is not None:
                                gps_counts[rec.activity_id] = gps_counts.get(rec.activity_id, 0) + 1
                        activities_to_save = [
                            replace(act, gpx_exported=gpx_written.name)
                            if gps_counts.get(act.activity_id, 0) >= 2
                            else act
                            for act in activities_to_save
                        ]

                n_rows = (
                    len(parsed_fit.steps)
                    + len(parsed_fit.samples)
                    + len(parsed_fit.sleep)
                    + len(activities_to_save)
                    + len(parsed_fit.activity_records)
                    + len(parsed_fit.daily)
                )
                if db_ctx is not None:
                    with db_ctx.conn:
                        for dev in parsed_fit.devices:
                            db_ctx.register_device(dev)
                        db_ctx.upsert_bio_steps(parsed_fit.steps)
                        db_ctx.upsert_bio_samples(parsed_fit.samples)
                        db_ctx.upsert_bio_sleep(parsed_fit.sleep)
                        db_ctx.upsert_bio_activities(activities_to_save)
                        db_ctx.upsert_bio_activity_records(parsed_fit.activity_records)
                        db_ctx.upsert_bio_daily(parsed_fit.daily)
                        db_ctx.record_ingest(
                            IngestLogRecord(sha, path.name, adapter, now_iso, n_rows, parsed_fit.min_ts_ms, parsed_fit.max_ts_ms)
                        )
                summary.items.append(
                    IngestItemReport(
                        path=path,
                        adapter=adapter,
                        status="dry-run" if dry_run else "imported",
                        rows_written=n_rows,
                        detail=f"activities={len(activities_to_save)}, records={len(parsed_fit.activity_records):,}",
                        exported_gpx=gpx_written,
                    )
                )

    return summary
