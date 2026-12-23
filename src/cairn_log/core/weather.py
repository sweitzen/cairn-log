"""
cairn-log :: Core Weather & Microclimate Telemetry Engine
=========================================================

Pure standard-library thermo-hygrometer ingestion and psychrometric analysis:
  - Three-tier loading: trip-local CSV slices (``trips/<slug>/weather/``),
    unified ``shared/telemetry.sqlite`` (``weather_samples``), or shared CSVs.
  - Multi-day indoor auto-calibration, Magnus-Tetens dew point and absolute
    humidity (``Delta AH``) inside-tent vs. outside placement classification,
    and solar pack-lid / camp handling spike detection.
  - Idempotent SHA-256 ZIP/CSV ingestion, tall UTC CSV NAS slice archival, and
    Markdown formatters for ``weather_log.md``, ``manifest.md``, and
    ``trip_summary_input.md``.
"""

from __future__ import annotations

import csv
import io
import math
import statistics
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Sequence

from cairn_log.adapters.govee import (
    identify_govee_columns,
    infer_device_id_from_filename,
    parse_govee_csv_file,
    parse_govee_zip,
)
from cairn_log.config import CairnConfig, WeatherNightOverride, WeatherSensorConfig
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.telemetry_db import (
    DeviceRecord,
    IngestLogRecord,
    TelemetryDB,
    WeatherRow,
    compute_file_sha256,
    dt_to_utc_ms,
    utc_ms_to_dt,
    utc_ms_to_iso,
)

CANONICAL_CSV_HEADER = "Timestamp,Temperature_Fahrenheit,Relative_Humidity"
TALL_WEATHER_CSV_HEADER = "Timestamp,Device,Temperature_Fahrenheit,Relative_Humidity"
TALL_SLICE_FILENAME = "weather_samples.csv"


# =============================================================================
# Data Models
# =============================================================================

@dataclass(frozen=True)
class WeatherSample:
    """One 1-minute thermo-hygrometer observation in trip-local time."""

    ts_local: datetime
    temp_f: float
    rh_pct: float
    dp_f: float
    ah_g_m3: float


@dataclass(frozen=True)
class ResolvedSensorSource:
    """A thermo-hygrometer sensor matched to a trip CSV slice, SQLite DB, or legacy shared CSV."""

    config: WeatherSensorConfig
    path: Path
    scope: str  # "trip" | "sqlite" | "shared"
    format: str = "legacy_csv"  # "tall_csv" | "legacy_csv" | "sqlite"


@dataclass(frozen=True)
class CalibrationBaseline:
    """Multi-day indoor calibration offset between Sensor A and Sensor B."""

    sensor_a_id: str
    sensor_b_id: str
    start_date: str
    end_date: str
    sample_count: int
    source: str  # "explicit" or "auto_detected"
    mean_t_a: float
    mean_rh_a: float
    mean_t_b: float
    mean_rh_b: float
    median_dt_f: float
    std_dt_f: float
    median_drh_pct: float
    std_drh_pct: float
    median_dah_g_m3: float
    std_dah_g_m3: float


@dataclass(frozen=True)
class SensorWindowStats:
    """Min/max/mean temperature, RH, dew point, and spread stats over a time window."""

    sensor_id: str
    sensor_name: str
    sample_count: int
    temp_avg_f: float
    temp_min_f: float
    temp_min_ts: datetime
    temp_max_f: float
    temp_max_ts: datetime
    temp_max_rh_pct: float
    rh_avg_pct: float
    rh_min_pct: float
    rh_min_ts: datetime
    rh_max_pct: float
    rh_max_ts: datetime
    rh_max_temp_f: float
    rh_max_dp_f: float
    dp_median_f: float
    min_spread_f: float
    min_spread_ts: datetime
    min_spread_dp_f: float
    median_slew_f_per_min: float = 0.0
    p95_slew_f_per_min: float = 0.0


@dataclass(frozen=True)
class CampAnomaly:
    """Brief sudden temperature/RH spike during camp hours (e.g., stove, pocket, or wakeup)."""

    sensor_id: str
    sensor_name: str
    ts_local: datetime
    temp_f: float
    rh_pct: float
    jump_f: float
    window_min: int


@dataclass(frozen=True)
class DayTrailWeather:
    """Daytime hike-window telemetry summary aligned with a day's GPX track."""

    day_num: int
    date_str: str
    route_title: str
    start_local: datetime
    end_local: datetime
    sensor_stats: dict[str, SensorWindowStats]
    max_temp_diff_f: float | None
    solar_spike_flagged: bool
    hotter_sensor_id: str | None
    exposed_slew_hint: str | None


@dataclass(frozen=True)
class NightCampWeather:
    """Overnight camp-stay telemetry and psychrometric inside/outside classification."""

    night_num: int
    evening_date: str
    morning_date: str
    camp_label: str
    camp_ele_ft: float | None
    shelter: str | None
    stay_start: datetime
    stay_end: datetime
    role_code: str  # "a_inside" | "b_inside" | "open_air_near_gear" | "open_air_converged" | "single_sensor"
    role_label: str
    role_swapped: bool
    placement_source: str  # "auto_physics" | "override" | "single_sensor"
    outside_sensor_id: str
    inside_sensor_id: str | None
    deep_sleep_samples: int
    deep_sleep_dt_cal_f: float | None
    deep_sleep_drh_cal_pct: float | None
    deep_sleep_dah_cal_g_m3: float | None
    deep_sleep_tent_fraction: float | None
    overnight_stats: dict[str, SensorWindowStats]
    full_stay_stats: dict[str, SensorWindowStats]
    deep_sleep_stats: dict[str, SensorWindowStats]
    has_post_dawn_shift: bool
    anomalies: tuple[CampAnomaly, ...] = ()


@dataclass(frozen=True)
class HourlyWeatherRow:
    """One hourly aggregated weather observation for Excel / charting."""

    hour_local: datetime
    phase: str  # "trail" | "camp"
    t_a_f: float | None
    rh_a_pct: float | None
    dp_a_f: float | None
    t_b_f: float | None
    rh_b_pct: float | None
    dp_b_f: float | None
    dt_cal_f: float | None
    dah_cal_g_m3: float | None


@dataclass(frozen=True)
class MergeResult:
    """Result summary from ingesting a Govee ZIP/CSV source into SQLite (or legacy CSV)."""

    zip_path: Path
    target_csv: Path
    chunks_merged: int
    existing_rows: int
    zip_rows: int
    new_rows: int
    duplicate_rows: int
    total_rows: int
    first_timestamp: str | None
    last_timestamp: str | None
    dry_run: bool
    device_ids: tuple[str, ...] = ()
    skipped_rows: int = 0
    skipped_by_hash: bool = False

    @property
    def source_path(self) -> Path:
        """Alias for ``zip_path`` (supports both ZIP and CSV ingestion)."""
        return self.zip_path

    @property
    def target_path(self) -> Path:
        """Alias for ``target_csv`` (points to ``telemetry.sqlite`` during DB ingest)."""
        return self.target_csv


@dataclass(frozen=True)
class TripWeatherReport:
    """Complete weather & microclimate analysis across a trip's GPX span."""

    trip_name: str
    tz_label: str
    export_timezone: str
    sources: tuple[ResolvedSensorSource, ...]
    trip_start: datetime
    trip_end: datetime
    calibration: CalibrationBaseline | None
    trip_extremes: dict[str, SensorWindowStats]
    days: tuple[DayTrailWeather, ...]
    nights: tuple[NightCampWeather, ...]
    hourly_rows: tuple[HourlyWeatherRow, ...]
    trip_samples: dict[str, tuple[WeatherSample, ...]] = field(default_factory=dict)

    @property
    def is_dual_sensor(self) -> bool:
        """Return ``True`` when at least two sensors have trip data."""
        return len(self.sources) >= 2 and len(self.trip_extremes) >= 2

    def day_by_date(self, date_str: str) -> DayTrailWeather | None:
        """Look up a ``DayTrailWeather`` by ISO date string."""
        for d in self.days:
            if d.date_str == date_str:
                return d
        return None

    def night_by_evening_date(self, date_str: str) -> NightCampWeather | None:
        """Look up the night starting on ``date_str``."""
        for n in self.nights:
            if n.evening_date == date_str:
                return n
        return None

    def night_by_morning_date(self, date_str: str) -> NightCampWeather | None:
        """Look up the previous night ending on ``date_str``."""
        for n in self.nights:
            if n.morning_date == date_str:
                return n
        return None


# =============================================================================
# Psychrometric Math (Magnus-Tetens, Pure Stdlib)
# =============================================================================

def calc_psychrometrics(temp_f: float, rh_pct: float) -> tuple[float, float]:
    """Compute ``(dew_point_f, absolute_humidity_g_m3)`` from temperature (°F) and RH (%)."""
    t_c = (temp_f - 32.0) * 5.0 / 9.0
    rh_clamped = max(0.01, min(100.0, rh_pct)) / 100.0
    es_hpa = 6.112 * math.exp((17.67 * t_c) / (t_c + 243.5))
    ea_hpa = es_hpa * rh_clamped
    gamma = math.log(rh_clamped) + (17.67 * t_c) / (t_c + 243.5)
    td_c = (243.5 * gamma) / (17.67 - gamma)
    td_f = td_c * 9.0 / 5.0 + 32.0
    ah_g_m3 = 216.7 * ea_hpa / (t_c + 273.15)
    return td_f, ah_g_m3


def _parse_hhmm(hhmm: str) -> time:
    """Parse an ``HH:MM`` string into a ``datetime.time``."""
    parts = hhmm.strip().split(":")
    return time(int(parts[0]), int(parts[1]))


def _parse_timestamp_fast(ts_str: str) -> datetime | None:
    """Parse ``YYYY-MM-DD HH:MM:SS`` (or ISO variant) into a naive ``datetime``."""
    s = ts_str.strip()
    if len(s) >= 19 and s[4] == "-" and s[7] == "-" and s[10] in (" ", "T"):
        try:
            return datetime(
                int(s[0:4]),
                int(s[5:7]),
                int(s[8:10]),
                int(s[11:13]),
                int(s[14:16]),
                int(s[17:19]),
            )
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _identify_csv_columns(header: list[str]) -> tuple[int, int, int]:
    """Locate ``(timestamp_idx, temp_f_idx, rh_idx)`` across clean or raw Govee headers."""
    ts_idx, _dev_idx, temp_idx, rh_idx = identify_govee_columns(header)
    return ts_idx, temp_idx, rh_idx


def _weather_row_to_sample(row: WeatherRow, trip_tz: tzinfo) -> WeatherSample:
    """Convert a UTC ``WeatherRow`` into a trip-localized ``WeatherSample`` with psychrometrics."""
    dt_local = utc_ms_to_dt(row.ts_ms, trip_tz)
    dp_f, ah = calc_psychrometrics(row.temp_f, row.rh_pct)
    return WeatherSample(
        ts_local=dt_local,
        temp_f=row.temp_f,
        rh_pct=row.rh_pct,
        dp_f=dp_f,
        ah_g_m3=ah,
    )


def _discover_tall_csv_devices(csv_path: Path) -> list[str]:
    """Scan a tall multi-device weather CSV and return distinct ``device_id`` values."""
    devices: set[str] = set()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            return []
        _ts_i, dev_i, _t_i, _rh_i = identify_govee_columns(header)
        if dev_i is None:
            return []
        for row in reader:
            if len(row) > dev_i:
                d = row[dev_i].strip().lower()
                if d:
                    devices.add(d)
    return sorted(devices)


def _order_device_ids(cfg: CairnConfig, discovered_ids: set[str]) -> list[str]:
    """Order ``discovered_ids`` with configured sensors first, then extra devices alphabetically."""
    ordered: list[str] = []
    seen: set[str] = set()
    for s in cfg.weather.sensors:
        sid = s.id.lower()
        if sid in discovered_ids and sid not in seen:
            ordered.append(sid)
            seen.add(sid)
    for sid in sorted(discovered_ids):
        if sid not in seen:
            ordered.append(sid)
            seen.add(sid)
    return ordered


def _sensor_config_for_device(
    cfg: CairnConfig,
    device_id: str,
    db_devices: dict[str, DeviceRecord] | None = None,
) -> WeatherSensorConfig:
    """Build a ``WeatherSensorConfig`` for ``device_id`` using config, DB registry, or fallback."""
    did = device_id.strip().lower()
    for s in cfg.weather.sensors:
        if s.id.lower() == did:
            return s
    if db_devices and did in db_devices:
        name = db_devices[did].display_name
    else:
        name = f"Sensor {did.upper()}"
    return WeatherSensorConfig(id=did, name=name, file=f"thermo_hygro_{did}.csv")


# =============================================================================
# Three-Tier Sensor Resolution & Loading (Trip Slice -> SQLite -> Legacy CSV)
# =============================================================================

def resolve_sensor_files(cfg: CairnConfig) -> list[ResolvedSensorSource]:
    """Resolve weather sensor sources with three-tier precedence.

    Resolution order:
      1. Trip-local tall UTC slice (``trips/<slug>/weather/weather_samples.csv``)
         — authoritative self-contained NAS slice when present.
      2. Trip-local legacy CSVs (``trips/<slug>/weather/thermo_hygro_*.csv``).
      3. Unified SQLite store (``shared/telemetry.sqlite``, read-only, never created).
      4. Legacy shared CSVs (``shared/thermo_hygro_*.csv``).
    """
    if not cfg.weather.enabled:
        return []

    # Tier 1a: authoritative trip-local tall UTC CSV slice
    tall_p = cfg.paths.weather_dir / TALL_SLICE_FILENAME
    if tall_p.is_file():
        tall_devs = set(_discover_tall_csv_devices(tall_p))
        if tall_devs:
            db_devs: dict[str, DeviceRecord] = {}
            if cfg.paths.telemetry_db.is_file():
                with TelemetryDB(cfg.paths.telemetry_db, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
                    db_devs = {d.device_id.lower(): d for d in db.list_devices("weather")}
            return [
                ResolvedSensorSource(
                    config=_sensor_config_for_device(cfg, did, db_devs),
                    path=tall_p,
                    scope="trip",
                    format="tall_csv",
                )
                for did in _order_device_ids(cfg, tall_devs)
            ]

    resolved_by_id: dict[str, ResolvedSensorSource] = {}

    # Tier 1b: trip-local per-sensor CSVs
    for sensor in cfg.weather.sensors:
        local_p = cfg.paths.weather_dir / sensor.file
        if local_p.is_file():
            resolved_by_id[sensor.id.lower()] = ResolvedSensorSource(
                config=sensor,
                path=local_p,
                scope="trip",
                format="legacy_csv",
            )

    # Tier 2: unified SQLite database (supports configured + arbitrary extra weather devices)
    db_devs_map: dict[str, DeviceRecord] = {}
    if cfg.paths.telemetry_db.is_file():
        with TelemetryDB(cfg.paths.telemetry_db, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
            dev_summary = db.get_weather_device_summary()
            if dev_summary:
                db_devs_map = {d.device_id.lower(): d for d in db.list_devices("weather")}
                for did in _order_device_ids(cfg, set(dev_summary.keys())):
                    if did not in resolved_by_id:
                        resolved_by_id[did] = ResolvedSensorSource(
                            config=_sensor_config_for_device(cfg, did, db_devs_map),
                            path=cfg.paths.telemetry_db,
                            scope="sqlite",
                            format="sqlite",
                        )

    # Tier 3: shared per-sensor CSVs
    for sensor in cfg.weather.sensors:
        sid = sensor.id.lower()
        if sid not in resolved_by_id:
            shared_p = cfg.paths.shared_weather_dir / sensor.file
            if shared_p.is_file():
                resolved_by_id[sid] = ResolvedSensorSource(
                    config=sensor,
                    path=shared_p,
                    scope="shared",
                    format="legacy_csv",
                )

    ordered_ids = _order_device_ids(cfg, set(resolved_by_id.keys()))
    return [resolved_by_id[did] for did in ordered_ids]


def load_sensor_csv(
    csv_path: Path,
    export_tz: tzinfo,
    trip_tz: tzinfo,
    start_local: datetime | None = None,
    end_local: datetime | None = None,
    device_id: str | None = None,
) -> list[WeatherSample]:
    """Read a Govee thermo-hygrometer CSV (legacy or tall UTC) and convert timestamps to ``trip_tz``."""
    start_ms = dt_to_utc_ms(start_local) if start_local is not None else None
    end_ms = dt_to_utc_ms(end_local) if end_local is not None else None
    parsed = parse_govee_csv_file(
        csv_path,
        device_id=device_id or infer_device_id_from_filename(csv_path),
        export_tz=export_tz,
        start_ms=start_ms,
        end_ms=end_ms,
    )
    want_dev = device_id.strip().lower() if device_id else None
    samples: list[WeatherSample] = []
    for row in parsed.rows:
        if want_dev is not None and row.device_id != want_dev:
            continue
        samples.append(_weather_row_to_sample(row, trip_tz))
    return samples


def _load_weather_rows_for_sources(
    cfg: CairnConfig,
    sources: Sequence[ResolvedSensorSource],
    start_ms: int | None,
    end_ms: int | None,
) -> dict[str, list[WeatherRow]]:
    """Load UTC ``WeatherRow``s for ``sources`` from SQLite, tall CSV, or legacy CSVs."""
    rows_by_id: dict[str, list[WeatherRow]] = {s.config.id: [] for s in sources}

    sqlite_ids = [s.config.id for s in sources if s.format == "sqlite"]
    if sqlite_ids and cfg.paths.telemetry_db.is_file():
        with TelemetryDB(cfg.paths.telemetry_db, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
            db_grouped = db.query_weather_samples(start_ms=start_ms, end_ms=end_ms, device_ids=sqlite_ids)
        for sid in sqlite_ids:
            rows_by_id[sid] = db_grouped.get(sid, [])

    tall_paths: dict[Path, list[str]] = {}
    for s in sources:
        if s.format == "tall_csv":
            tall_paths.setdefault(s.path, []).append(s.config.id)
    for csv_p, sids in tall_paths.items():
        parsed = parse_govee_csv_file(
            csv_p,
            device_id=None,
            export_tz=cfg.weather.export_tz,
            start_ms=start_ms,
            end_ms=end_ms,
        )
        sid_set = set(sids)
        for row in parsed.rows:
            if row.device_id in sid_set:
                rows_by_id[row.device_id].append(row)

    for s in sources:
        if s.format == "legacy_csv":
            parsed = parse_govee_csv_file(
                s.path,
                device_id=s.config.id,
                export_tz=cfg.weather.export_tz,
                start_ms=start_ms,
                end_ms=end_ms,
            )
            rows_by_id[s.config.id] = list(parsed.rows)

    return rows_by_id


# =============================================================================
# SQLite Ingestion, Legacy ZIP Merge & Tall UTC CSV NAS Slice Archival
# =============================================================================

def _resolve_ingest_device_id(cfg: CairnConfig, src_path: Path, explicit_device: str | None) -> str:
    """Resolve the target ``device_id`` for a single-sensor Govee ZIP/CSV source."""
    if explicit_device:
        return explicit_device.strip().lower()
    stem_low = src_path.stem.strip().lower()
    for s in cfg.weather.sensors:
        cfg_stem = Path(s.file).stem.strip().lower()
        if stem_low == cfg_stem or stem_low.startswith(cfg_stem + "_"):
            return s.id.lower()
    return infer_device_id_from_filename(src_path)


def _make_weather_device_record(cfg: CairnConfig, device_id: str, src_path: Path) -> DeviceRecord:
    """Build a ``DeviceRecord`` for registering a weather sensor in ``telemetry.sqlite``."""
    did = device_id.strip().lower()
    for s in cfg.weather.sensors:
        if s.id.lower() == did:
            return DeviceRecord(
                device_id=did,
                display_name=s.name,
                domain="weather",
                vendor="govee",
                model=None,
                notes=f"Configured sensor ({s.file})",
            )
    return DeviceRecord(
        device_id=did,
        display_name=f"Sensor {did.upper()}",
        domain="weather",
        vendor="govee",
        model=None,
        notes=f"Auto-discovered from {src_path.name}",
    )


def ingest_weather_file_to_db(
    cfg: CairnConfig,
    source_path: Path,
    device_id: str | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> MergeResult:
    """Ingest one Govee ``.zip`` or ``.csv`` file into ``shared/telemetry.sqlite``.

    Uses SHA-256 ``ingest_log`` deduplication so unchanged files are skipped
    instantly unless ``force=True``. Never creates the SQLite file when
    ``dry_run=True``.
    """
    if not source_path.is_file():
        raise FileNotFoundError(f"Weather source file not found: {source_path.resolve()}")

    db_path = cfg.paths.telemetry_db
    sha256 = compute_file_sha256(source_path)

    if not force and db_path.is_file():
        with TelemetryDB(db_path, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
            prev = db.is_ingested(sha256)
            if prev is not None:
                return MergeResult(
                    zip_path=source_path,
                    target_csv=db_path,
                    chunks_merged=0,
                    existing_rows=prev.row_count,
                    zip_rows=0,
                    new_rows=0,
                    duplicate_rows=prev.row_count,
                    total_rows=prev.row_count,
                    first_timestamp=utc_ms_to_iso(prev.min_ts_ms, omit_zero_ms=True) if prev.min_ts_ms is not None else None,
                    last_timestamp=utc_ms_to_iso(prev.max_ts_ms, omit_zero_ms=True) if prev.max_ts_ms is not None else None,
                    dry_run=dry_run,
                    device_ids=(),
                    skipped_rows=0,
                    skipped_by_hash=True,
                )

    default_dev = _resolve_ingest_device_id(cfg, source_path, device_id)
    ext = source_path.suffix.lower()
    if ext == ".zip":
        parsed = parse_govee_zip(source_path, device_id=default_dev, export_tz=cfg.weather.export_tz)
        adapter_name = "govee_zip"
    elif ext == ".csv":
        parsed = parse_govee_csv_file(source_path, device_id=default_dev, export_tz=cfg.weather.export_tz)
        adapter_name = "govee_csv"
    else:
        raise ValueError(f"Unsupported weather source extension {ext!r} (expected .zip or .csv): {source_path}")

    first_iso = utc_ms_to_iso(parsed.min_ts_ms, omit_zero_ms=True) if parsed.min_ts_ms is not None else None
    last_iso = utc_ms_to_iso(parsed.max_ts_ms, omit_zero_ms=True) if parsed.max_ts_ms is not None else None

    if dry_run:
        existing_cnt = 0
        if db_path.is_file() and parsed.device_ids:
            with TelemetryDB(db_path, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
                summary = db.get_weather_device_summary()
                existing_cnt = sum(summary.get(d, (0, 0, 0))[0] for d in parsed.device_ids)
        return MergeResult(
            zip_path=source_path,
            target_csv=db_path,
            chunks_merged=parsed.chunks_parsed,
            existing_rows=existing_cnt,
            zip_rows=parsed.raw_rows,
            new_rows=len(parsed.rows),
            duplicate_rows=max(0, parsed.raw_rows - len(parsed.rows)),
            total_rows=existing_cnt + len(parsed.rows),
            first_timestamp=first_iso,
            last_timestamp=last_iso,
            dry_run=True,
            device_ids=parsed.device_ids,
            skipped_rows=parsed.skipped_rows,
            skipped_by_hash=False,
        )

    with TelemetryDB(db_path, journal_mode=cfg.telemetry_db.journal_mode, create=True) as db:
        for dev_id in parsed.device_ids:
            db.register_device(_make_weather_device_record(cfg, dev_id, source_path))
        new_rows, dup_rows, total_dev_rows = db.upsert_weather_samples(parsed.rows)
        db.record_ingest(
            IngestLogRecord(
                file_sha256=sha256,
                filename=source_path.name,
                adapter=adapter_name,
                ingested_ts_ms=dt_to_utc_ms(datetime.now(timezone.utc)),
                row_count=len(parsed.rows),
                min_ts_ms=parsed.min_ts_ms,
                max_ts_ms=parsed.max_ts_ms,
            )
        )

    return MergeResult(
        zip_path=source_path,
        target_csv=db_path,
        chunks_merged=parsed.chunks_parsed,
        existing_rows=max(0, total_dev_rows - new_rows),
        zip_rows=parsed.raw_rows,
        new_rows=new_rows,
        duplicate_rows=dup_rows + max(0, parsed.raw_rows - len(parsed.rows)),
        total_rows=total_dev_rows,
        first_timestamp=first_iso,
        last_timestamp=last_iso,
        dry_run=False,
        device_ids=parsed.device_ids,
        skipped_rows=parsed.skipped_rows,
        skipped_by_hash=False,
    )


def ingest_weather_sources(
    cfg: CairnConfig,
    source_paths: list[Path] | None = None,
    device_id: str | None = None,
    import_csvs: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> list[MergeResult]:
    """Ingest explicit ``--source``/``--zip`` files or auto-discovered ``shared/thermo_hygro_*.zip`` files into SQLite."""
    results: list[MergeResult] = []
    if source_paths:
        if device_id is not None and len(source_paths) > 1:
            raise ValueError("--device can only be used when ingesting a single file.")
        for sp in source_paths:
            results.append(
                ingest_weather_file_to_db(cfg, sp, device_id=device_id, force=force, dry_run=dry_run)
            )
        return results

    seen: set[Path] = set()
    candidates: list[tuple[Path, str | None]] = []
    search_dirs = [cfg.paths.shared_weather_dir]
    if cfg.paths.weather_dir != cfg.paths.shared_weather_dir:
        search_dirs.append(cfg.paths.weather_dir)

    for s_dir in search_dirs:
        if not s_dir.is_dir():
            continue
        # Configured sensors first
        for sensor in cfg.weather.sensors:
            stem = Path(sensor.file).stem
            zp = s_dir / f"{stem}.zip"
            if zp.is_file() and zp.resolve() not in seen:
                seen.add(zp.resolve())
                candidates.append((zp, sensor.id.lower()))
        # Any additional arbitrary thermo_hygro_*.zip archives in the same folder
        for zp in sorted(s_dir.glob("thermo_hygro_*.zip")):
            if zp.is_file() and zp.resolve() not in seen:
                seen.add(zp.resolve())
                candidates.append((zp, None))
        # Optional one-time migration of legacy shared/thermo_hygro_*.csv files
        if import_csvs:
            for sensor in cfg.weather.sensors:
                cp = s_dir / sensor.file
                if cp.is_file() and cp.resolve() not in seen:
                    seen.add(cp.resolve())
                    candidates.append((cp, sensor.id.lower()))
            for cp in sorted(s_dir.glob("thermo_hygro_*.csv")):
                if cp.is_file() and cp.resolve() not in seen:
                    seen.add(cp.resolve())
                    candidates.append((cp, None))

    for sp, dev in candidates:
        results.append(
            ingest_weather_file_to_db(cfg, sp, device_id=dev, force=force, dry_run=dry_run)
        )
    return results


def merge_sensor_zip_to_csv(
    zip_path: Path,
    target_csv: Path,
    dry_run: bool = False,
) -> MergeResult:
    """Legacy helper: merge all CSV chunks in ``zip_path`` into a standalone ``target_csv``."""
    if not zip_path.is_file():
        raise FileNotFoundError(f"Weather ZIP archive not found: {zip_path.resolve()}")

    rows_by_ts: dict[str, tuple[str, str]] = {}
    existing_count = 0

    if target_csv.is_file():
        with target_csv.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            hdr = next(reader, None)
            if hdr:
                ts_i, t_i, rh_i = _identify_csv_columns(hdr)
                need = max(ts_i, t_i, rh_i) + 1
                for row in reader:
                    if len(row) < need:
                        continue
                    ts_s = row[ts_i].strip()
                    if not ts_s:
                        continue
                    rows_by_ts[ts_s] = (row[t_i].strip(), row[rh_i].strip())
                    existing_count += 1

    chunks_merged = 0
    zip_rows = 0
    new_rows = 0
    dup_rows = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        csv_members = sorted(
            n for n in zf.namelist() if n.lower().endswith(".csv") and not n.startswith("__MACOSX/")
        )
        for member in csv_members:
            raw = zf.read(member).decode("utf-8-sig", errors="replace")
            reader = csv.reader(io.StringIO(raw))
            hdr = next(reader, None)
            if not hdr:
                continue
            ts_i, t_i, rh_i = _identify_csv_columns(hdr)
            need = max(ts_i, t_i, rh_i) + 1
            chunks_merged += 1
            for row in reader:
                if len(row) < need:
                    continue
                ts_s = row[ts_i].strip()
                if not ts_s:
                    continue
                zip_rows += 1
                if ts_s in rows_by_ts:
                    dup_rows += 1
                else:
                    new_rows += 1
                rows_by_ts[ts_s] = (row[t_i].strip(), row[rh_i].strip())

    sorted_keys = sorted(rows_by_ts.keys())
    if not dry_run and sorted_keys:
        target_csv.parent.mkdir(parents=True, exist_ok=True)
        with target_csv.open("w", encoding="utf-8", newline="\n") as out_fh:
            out_fh.write(CANONICAL_CSV_HEADER + "\n")
            for ts_s in sorted_keys:
                t_s, rh_s = rows_by_ts[ts_s]
                out_fh.write(f"{ts_s},{t_s},{rh_s}\n")

    return MergeResult(
        zip_path=zip_path,
        target_csv=target_csv,
        chunks_merged=chunks_merged,
        existing_rows=existing_count,
        zip_rows=zip_rows,
        new_rows=new_rows,
        duplicate_rows=dup_rows,
        total_rows=len(sorted_keys),
        first_timestamp=sorted_keys[0] if sorted_keys else None,
        last_timestamp=sorted_keys[-1] if sorted_keys else None,
        dry_run=dry_run,
    )


def merge_configured_sensor_zips(
    cfg: CairnConfig,
    zip_paths: list[Path] | None = None,
    target_csv: Path | None = None,
    dry_run: bool = False,
    device_id: str | None = None,
    import_csvs: bool = False,
    force: bool = False,
) -> list[MergeResult]:
    """Ingest Govee ZIPs into ``shared/telemetry.sqlite`` (or into an explicit legacy ``target_csv``)."""
    if target_csv is not None and zip_paths:
        if len(zip_paths) > 1:
            raise ValueError("--target can only be used with a single --zip file.")
        return [merge_sensor_zip_to_csv(zip_paths[0], target_csv, dry_run=dry_run)]
    return ingest_weather_sources(
        cfg,
        source_paths=zip_paths,
        device_id=device_id,
        import_csvs=import_csvs,
        force=force,
        dry_run=dry_run,
    )


def archive_weather_slice(
    cfg: CairnConfig,
    report: TripWeatherReport,
    dry_run: bool = False,
) -> list[tuple[Path, int]]:
    """Export a self-contained tall UTC CSV slice (trip + calibration windows) into ``trips/<slug>/weather/``."""
    dst = cfg.paths.weather_dir / TALL_SLICE_FILENAME
    trip_start_ms = dt_to_utc_ms(report.trip_start - timedelta(days=1))
    trip_end_ms = dt_to_utc_ms(report.trip_end + timedelta(days=1))

    cal_start_ms: int | None = None
    cal_end_ms: int | None = None
    if report.calibration is not None:
        c0 = datetime.strptime(report.calibration.start_date, "%Y-%m-%d").replace(tzinfo=cfg.trip.tz) - timedelta(days=1)
        c1 = datetime.strptime(report.calibration.end_date, "%Y-%m-%d").replace(tzinfo=cfg.trip.tz) + timedelta(days=2)
        cal_start_ms = dt_to_utc_ms(c0)
        cal_end_ms = dt_to_utc_ms(c1)

    query_start_ms = min(trip_start_ms, cal_start_ms) if cal_start_ms is not None else trip_start_ms
    query_end_ms = max(trip_end_ms, cal_end_ms) if cal_end_ms is not None else trip_end_ms

    rows_by_id = _load_weather_rows_for_sources(cfg, report.sources, query_start_ms, query_end_ms)
    kept_map: dict[tuple[int, str], WeatherRow] = {}
    for rows in rows_by_id.values():
        for r in rows:
            in_trip = trip_start_ms <= r.ts_ms <= trip_end_ms
            in_cal = cal_start_ms is not None and cal_end_ms is not None and (cal_start_ms <= r.ts_ms <= cal_end_ms)
            if in_trip or in_cal:
                kept_map[(r.ts_ms, r.device_id)] = r

    sorted_rows = [kept_map[k] for k in sorted(kept_map.keys())]
    if not dry_run:
        dst.parent.mkdir(parents=True, exist_ok=True)
        with dst.open("w", encoding="utf-8", newline="\n") as out_fh:
            out_fh.write(TALL_WEATHER_CSV_HEADER + "\n")
            for r in sorted_rows:
                out_fh.write(f"{utc_ms_to_iso(r.ts_ms, omit_zero_ms=True)},{r.device_id},{r.temp_f:.2f},{r.rh_pct:.2f}\n")

    return [(dst, len(sorted_rows))]


# =============================================================================
# Window Statistics, Calibration & Psychrometric Classification
# =============================================================================

def _compute_window_stats(
    sensor_id: str,
    sensor_name: str,
    samples: list[WeatherSample],
) -> SensorWindowStats | None:
    """Compute min/max/avg temp, RH, dew point, spread, and slew rate for ``samples``."""
    if not samples:
        return None

    t_vals = [s.temp_f for s in samples]
    rh_vals = [s.rh_pct for s in samples]
    dp_vals = [s.dp_f for s in samples]

    s_tmin = min(samples, key=lambda s: s.temp_f)
    s_tmax = max(samples, key=lambda s: s.temp_f)
    s_rhmin = min(samples, key=lambda s: s.rh_pct)
    s_rhmax = max(samples, key=lambda s: s.rh_pct)
    s_min_sp = min(samples, key=lambda s: s.temp_f - s.dp_f)

    slews: list[float] = []
    for prev, curr in zip(samples, samples[1:]):
        dt_min = (curr.ts_local - prev.ts_local).total_seconds() / 60.0
        if 0.5 <= dt_min <= 2.5:
            slews.append(abs(curr.temp_f - prev.temp_f) / dt_min)
    if slews:
        slews.sort()
        med_slew = statistics.median(slews)
        p95_idx = min(len(slews) - 1, int(0.95 * len(slews)))
        p95_slew = slews[p95_idx]
    else:
        med_slew = 0.0
        p95_slew = 0.0

    return SensorWindowStats(
        sensor_id=sensor_id,
        sensor_name=sensor_name,
        sample_count=len(samples),
        temp_avg_f=statistics.fmean(t_vals),
        temp_min_f=s_tmin.temp_f,
        temp_min_ts=s_tmin.ts_local,
        temp_max_f=s_tmax.temp_f,
        temp_max_ts=s_tmax.ts_local,
        temp_max_rh_pct=s_tmax.rh_pct,
        rh_avg_pct=statistics.fmean(rh_vals),
        rh_min_pct=s_rhmin.rh_pct,
        rh_min_ts=s_rhmin.ts_local,
        rh_max_pct=s_rhmax.rh_pct,
        rh_max_ts=s_rhmax.ts_local,
        rh_max_temp_f=s_rhmax.temp_f,
        rh_max_dp_f=s_rhmax.dp_f,
        dp_median_f=statistics.median(dp_vals),
        min_spread_f=s_min_sp.temp_f - s_min_sp.dp_f,
        min_spread_ts=s_min_sp.ts_local,
        min_spread_dp_f=s_min_sp.dp_f,
        median_slew_f_per_min=med_slew,
        p95_slew_f_per_min=p95_slew,
    )


def _pair_samples(
    samples_a: list[WeatherSample],
    samples_b: list[WeatherSample],
) -> list[tuple[WeatherSample, WeatherSample]]:
    """Inner-join two sensor sample lists on exact local timestamp."""
    map_b = {s.ts_local: s for s in samples_b}
    return [(sa, map_b[sa.ts_local]) for sa in samples_a if sa.ts_local in map_b]


def _compute_calibration_baseline(
    sensor_a: ResolvedSensorSource,
    sensor_b: ResolvedSensorSource,
    samples_a: list[WeatherSample],
    samples_b: list[WeatherSample],
    trip_start: datetime,
    trip_end: datetime,
    cfg: CairnConfig,
) -> CalibrationBaseline | None:
    """Compute indoor sensor-to-sensor calibration offset (explicit or auto-detected)."""
    w_cfg = cfg.weather
    paired = _pair_samples(samples_a, samples_b)
    if not paired:
        return None

    selected: list[tuple[WeatherSample, WeatherSample]] = []
    source_tag = "explicit"

    if w_cfg.calibration_window is not None:
        c_start_s, c_end_s = w_cfg.calibration_window
        selected = [
            (sa, sb)
            for sa, sb in paired
            if c_start_s <= sa.ts_local.strftime("%Y-%m-%d") <= c_end_s
        ]
    elif w_cfg.calibration_auto_detect:
        source_tag = "auto_detected"
        t_lo, t_hi = w_cfg.calibration_indoor_temp_range_f
        max_drift = w_cfg.calibration_max_hourly_drift_f
        post_start = trip_end + timedelta(days=2)
        post_end = trip_end + timedelta(days=w_cfg.calibration_search_days)
        pre_start = trip_start - timedelta(days=w_cfg.calibration_search_days)
        pre_end = trip_start - timedelta(days=2)

        def _find_quiet_hours(win_start: datetime, win_end: datetime) -> list[tuple[WeatherSample, WeatherSample]]:
            """Collect paired sensor samples from quiet, low-drift indoor hours."""
            by_hour: dict[datetime, list[tuple[WeatherSample, WeatherSample]]] = {}
            for sa, sb in paired:
                if win_start <= sa.ts_local <= win_end:
                    hk = sa.ts_local.replace(minute=0, second=0, microsecond=0)
                    by_hour.setdefault(hk, []).append((sa, sb))
            quiet_pairs: list[tuple[WeatherSample, WeatherSample]] = []
            for hk in sorted(by_hour):
                bucket = by_hour[hk]
                if len(bucket) < 30:
                    continue
                ta_vals = [p[0].temp_f for p in bucket]
                tb_vals = [p[1].temp_f for p in bucket]
                if min(ta_vals) < t_lo or max(ta_vals) > t_hi:
                    continue
                if min(tb_vals) < t_lo or max(tb_vals) > t_hi:
                    continue
                if (max(ta_vals) - min(ta_vals)) > max_drift or (max(tb_vals) - min(tb_vals)) > max_drift:
                    continue
                if max(abs(a.temp_f - b.temp_f) for a, b in bucket) > 2.5:
                    continue
                quiet_pairs.extend(bucket)
            return quiet_pairs

        selected = _find_quiet_hours(post_start, post_end)
        if len(selected) < 120:
            pre_sel = _find_quiet_hours(pre_start, pre_end)
            if len(pre_sel) > len(selected):
                selected = pre_sel

    if len(selected) < 30:
        return None

    dt_vals = [sa.temp_f - sb.temp_f for sa, sb in selected]
    drh_vals = [sa.rh_pct - sb.rh_pct for sa, sb in selected]
    dah_vals = [sa.ah_g_m3 - sb.ah_g_m3 for sa, sb in selected]

    return CalibrationBaseline(
        sensor_a_id=sensor_a.config.id,
        sensor_b_id=sensor_b.config.id,
        start_date=selected[0][0].ts_local.strftime("%Y-%m-%d"),
        end_date=selected[-1][0].ts_local.strftime("%Y-%m-%d"),
        sample_count=len(selected),
        source=source_tag,
        mean_t_a=statistics.fmean(sa.temp_f for sa, _ in selected),
        mean_rh_a=statistics.fmean(sa.rh_pct for sa, _ in selected),
        mean_t_b=statistics.fmean(sb.temp_f for _, sb in selected),
        mean_rh_b=statistics.fmean(sb.rh_pct for _, sb in selected),
        median_dt_f=statistics.median(dt_vals),
        std_dt_f=statistics.stdev(dt_vals) if len(dt_vals) > 1 else 0.0,
        median_drh_pct=statistics.median(drh_vals),
        std_drh_pct=statistics.stdev(drh_vals) if len(drh_vals) > 1 else 0.0,
        median_dah_g_m3=statistics.median(dah_vals),
        std_dah_g_m3=statistics.stdev(dah_vals) if len(dah_vals) > 1 else 0.0,
    )


def _detect_camp_anomalies(
    sensor_id: str,
    sensor_name: str,
    samples: list[WeatherSample],
    jump_threshold_f: float,
    window_min: int,
) -> list[CampAnomaly]:
    """Flag sudden brief warmth pulses during camp hours (e.g., stove, pocket, or wakeup)."""
    if len(samples) < 5:
        return []

    anomalies: list[CampAnomaly] = []
    cooldown_until: datetime | None = None
    for idx, curr in enumerate(samples):
        if cooldown_until is not None and curr.ts_local < cooldown_until:
            continue
        baseline_t = curr.temp_f
        for j in range(idx - 1, -1, -1):
            dt_m = (curr.ts_local - samples[j].ts_local).total_seconds() / 60.0
            if dt_m > window_min:
                break
            if samples[j].temp_f < baseline_t:
                baseline_t = samples[j].temp_f
        jump = curr.temp_f - baseline_t
        if jump >= jump_threshold_f:
            peak = curr
            for k in range(idx + 1, len(samples)):
                if (samples[k].ts_local - curr.ts_local).total_seconds() > 900:
                    break
                if samples[k].temp_f > peak.temp_f:
                    peak = samples[k]
            anomalies.append(
                CampAnomaly(
                    sensor_id=sensor_id,
                    sensor_name=sensor_name,
                    ts_local=peak.ts_local,
                    temp_f=peak.temp_f,
                    rh_pct=peak.rh_pct,
                    jump_f=peak.temp_f - baseline_t,
                    window_min=window_min,
                )
            )
            cooldown_until = peak.ts_local + timedelta(minutes=45)
    return anomalies


def _extract_camp_label(route_title: str, override: WeatherNightOverride | None) -> str:
    """Derive a clean camp label from an explicit override or the GPX route's destination."""
    if override and override.camp_name:
        return override.camp_name
    for sep in (" to ", " → ", " -> "):
        if sep in route_title:
            return route_title.rsplit(sep, 1)[-1].strip()
    return route_title.strip() or "Camp"


# =============================================================================
# Main Trip Weather Analyzer
# =============================================================================

def analyze_trip_weather(
    cfg: CairnConfig,
    gpx_tracks: list[dict[str, Any]] | None = None,
) -> TripWeatherReport | None:
    """Analyze thermo-hygrometer telemetry (trip slice, SQLite DB, or legacy CSV) across a trip's GPX tracks.

    Returns ``None`` silently if weather is disabled, no sensor CSVs exist,
    no GPX tracks are available, or sensor CSVs contain zero rows in the trip span.
    """
    if not cfg.weather.enabled:
        return None

    sources = resolve_sensor_files(cfg)
    if not sources:
        return None

    tracks: list[dict[str, Any]] = []
    if gpx_tracks is not None:
        tracks = [g for g in gpx_tracks if g.get("start_local") and g.get("end_local")]
    elif cfg.paths.gpx_dir.is_dir():
        for g in load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg):
            if g.get("start_local") and g.get("end_local"):
                tracks.append(g)

    if not tracks:
        return None

    tracks = sorted(tracks, key=lambda g: g["start_local"])
    trip_start: datetime = tracks[0]["start_local"]
    trip_end: datetime = tracks[-1]["end_local"]

    w_cfg = cfg.weather
    load_start = trip_start - timedelta(days=w_cfg.calibration_search_days + 2)
    load_end = trip_end + timedelta(days=w_cfg.calibration_search_days + 2)
    if w_cfg.calibration_window is not None:
        try:
            c0 = datetime.strptime(w_cfg.calibration_window[0], "%Y-%m-%d").replace(tzinfo=cfg.trip.tz)
            c1 = datetime.strptime(w_cfg.calibration_window[1], "%Y-%m-%d").replace(tzinfo=cfg.trip.tz) + timedelta(days=1)
            load_start = min(load_start, c0 - timedelta(days=1))
            load_end = max(load_end, c1 + timedelta(days=1))
        except ValueError:
            pass

    raw_by_id = _load_weather_rows_for_sources(
        cfg,
        sources,
        start_ms=dt_to_utc_ms(load_start),
        end_ms=dt_to_utc_ms(load_end),
    )
    all_samples: dict[str, list[WeatherSample]] = {
        src.config.id: [_weather_row_to_sample(r, cfg.trip.tz) for r in raw_by_id.get(src.config.id, [])]
        for src in sources
    }

    trip_samples: dict[str, list[WeatherSample]] = {}
    for src in sources:
        sid = src.config.id
        sub = [s for s in all_samples[sid] if trip_start <= s.ts_local <= trip_end]
        if sub:
            trip_samples[sid] = sub

    if not trip_samples:
        return None

    active_sources = tuple(src for src in sources if src.config.id in trip_samples)
    sensor_a = active_sources[0]
    sensor_b = active_sources[1] if len(active_sources) >= 2 else None

    calibration: CalibrationBaseline | None = None
    if sensor_b is not None:
        calibration = _compute_calibration_baseline(
            sensor_a=sensor_a,
            sensor_b=sensor_b,
            samples_a=all_samples[sensor_a.config.id],
            samples_b=all_samples[sensor_b.config.id],
            trip_start=trip_start,
            trip_end=trip_end,
            cfg=cfg,
        )

    dt_cal_off = calibration.median_dt_f if calibration else 0.0
    drh_cal_off = calibration.median_drh_pct if calibration else 0.0
    dah_cal_off = calibration.median_dah_g_m3 if calibration else 0.0

    trip_extremes: dict[str, SensorWindowStats] = {}
    for src in active_sources:
        st = _compute_window_stats(src.config.id, src.config.name, trip_samples[src.config.id])
        if st is not None:
            trip_extremes[src.config.id] = st

    day_results: list[DayTrailWeather] = []
    for day_idx, trk in enumerate(tracks, start=1):
        d_start = trk["start_local"]
        d_end = trk["end_local"]
        d_str = trk["date_local"]
        d_stats: dict[str, SensorWindowStats] = {}
        for src in active_sources:
            sub = [s for s in trip_samples[src.config.id] if d_start <= s.ts_local <= d_end]
            st = _compute_window_stats(src.config.id, src.config.name, sub)
            if st is not None:
                d_stats[src.config.id] = st

        max_diff: float | None = None
        spike_flag = False
        hotter_id: str | None = None
        slew_hint: str | None = None
        if sensor_b is not None and sensor_a.config.id in d_stats and sensor_b.config.id in d_stats:
            sa_st = d_stats[sensor_a.config.id]
            sb_st = d_stats[sensor_b.config.id]
            max_diff = sa_st.temp_max_f - sb_st.temp_max_f
            if abs(max_diff) >= w_cfg.daytime_spike_delta_f:
                spike_flag = True
                hotter_id = sensor_a.config.id if max_diff > 0 else sensor_b.config.id
            elif abs(max_diff) >= 2.0:
                hotter_id = sensor_a.config.id if max_diff > 0 else sensor_b.config.id

            if sa_st.p95_slew_f_per_min > 0 and sb_st.p95_slew_f_per_min > 0:
                ratio = sa_st.p95_slew_f_per_min / sb_st.p95_slew_f_per_min
                if ratio >= 2.0 and sa_st.p95_slew_f_per_min >= 0.6:
                    slew_hint = f"{sensor_a.config.name} more exposed (p95 {sa_st.p95_slew_f_per_min:.2f} vs {sb_st.p95_slew_f_per_min:.2f} °F/min)"
                elif ratio <= 0.5 and sb_st.p95_slew_f_per_min >= 0.6:
                    slew_hint = f"{sensor_b.config.name} more exposed (p95 {sb_st.p95_slew_f_per_min:.2f} vs {sa_st.p95_slew_f_per_min:.2f} °F/min)"

        day_results.append(
            DayTrailWeather(
                day_num=day_idx,
                date_str=d_str,
                route_title=trk["route_title"],
                start_local=d_start,
                end_local=d_end,
                sensor_stats=d_stats,
                max_temp_diff_f=max_diff,
                solar_spike_flagged=spike_flag,
                hotter_sensor_id=hotter_id,
                exposed_slew_hint=slew_hint,
            )
        )

    ds_t0 = _parse_hhmm(w_cfg.deep_sleep_window[0])
    ds_t1 = _parse_hhmm(w_cfg.deep_sleep_window[1])
    ov_t0 = _parse_hhmm(w_cfg.overnight_window[0])
    ov_t1 = _parse_hhmm(w_cfg.overnight_window[1])

    night_results: list[NightCampWeather] = []
    prev_tent_inside_id: str | None = None

    for n_idx in range(len(tracks) - 1):
        t_eve = tracks[n_idx]
        t_morn = tracks[n_idx + 1]
        stay_start = t_eve["end_local"]
        stay_end = t_morn["start_local"]
        if stay_end <= stay_start:
            continue

        eve_date_str = t_eve["date_local"]
        morn_date_str = t_morn["date_local"]
        override = w_cfg.nights.get(eve_date_str)
        camp_label = _extract_camp_label(t_eve["route_title"], override)

        eve_d = date.fromisoformat(eve_date_str)
        morn_d = date.fromisoformat(morn_date_str)

        ds_start = datetime.combine(morn_d, ds_t0, tzinfo=cfg.trip.tz)
        if ds_t0 > ds_t1:
            ds_start = datetime.combine(eve_d, ds_t0, tzinfo=cfg.trip.tz)
        ds_end = min(datetime.combine(morn_d, ds_t1, tzinfo=cfg.trip.tz), stay_end)

        ov_start = max(datetime.combine(eve_d, ov_t0, tzinfo=cfg.trip.tz), stay_start)
        ov_end = min(datetime.combine(morn_d, ov_t1, tzinfo=cfg.trip.tz), stay_end)

        full_stay_samples: dict[str, list[WeatherSample]] = {}
        ov_samples: dict[str, list[WeatherSample]] = {}
        ds_samples: dict[str, list[WeatherSample]] = {}

        for src in active_sources:
            sid = src.config.id
            fs = [s for s in trip_samples[sid] if stay_start <= s.ts_local <= stay_end]
            full_stay_samples[sid] = fs
            ov_samples[sid] = [s for s in fs if ov_start <= s.ts_local <= ov_end]
            ds_samples[sid] = [s for s in fs if ds_start <= s.ts_local <= ds_end]

        full_stats = {
            src.config.id: st
            for src in active_sources
            if (st := _compute_window_stats(src.config.id, src.config.name, full_stay_samples[src.config.id])) is not None
        }
        ov_stats = {
            src.config.id: st
            for src in active_sources
            if (st := _compute_window_stats(src.config.id, src.config.name, ov_samples[src.config.id])) is not None
        }
        ds_stats = {
            src.config.id: st
            for src in active_sources
            if (st := _compute_window_stats(src.config.id, src.config.name, ds_samples[src.config.id])) is not None
        }
        if not full_stats:
            continue

        aid = sensor_a.config.id
        bid = sensor_b.config.id if sensor_b is not None else None

        med_dt: float | None = None
        med_drh: float | None = None
        med_dah: float | None = None
        tent_frac: float | None = None
        ds_pair_count = 0
        role_swapped = False
        placement_source = "single_sensor"

        if bid is not None and aid in ds_samples and bid in ds_samples:
            ds_paired = _pair_samples(ds_samples[aid], ds_samples[bid])
            ds_pair_count = len(ds_paired)
            if ds_paired:
                dt_list = [(sa.temp_f - dt_cal_off) - sb.temp_f for sa, sb in ds_paired]
                drh_list = [(sa.rh_pct - drh_cal_off) - sb.rh_pct for sa, sb in ds_paired]
                dah_list = [(sa.ah_g_m3 - dah_cal_off) - sb.ah_g_m3 for sa, sb in ds_paired]
                med_dt = statistics.median(dt_list)
                med_drh = statistics.median(drh_list)
                med_dah = statistics.median(dah_list)
                frac_pos = sum(1 for v in dah_list if v > w_cfg.tent_delta_ah_g_m3) / len(dah_list)
                frac_neg = sum(1 for v in dah_list if v < -w_cfg.tent_delta_ah_g_m3) / len(dah_list)

                placement_source = "auto_physics"
                if med_dah > w_cfg.tent_delta_ah_g_m3 and frac_pos >= w_cfg.tent_min_fraction:
                    role_code = "a_inside"
                    tent_frac = frac_pos
                elif med_dah < -w_cfg.tent_delta_ah_g_m3 and frac_neg >= w_cfg.tent_min_fraction:
                    role_code = "b_inside"
                    tent_frac = frac_neg
                elif abs(med_dt) > w_cfg.near_gear_delta_t_f:
                    role_code = "open_air_near_gear"
                    tent_frac = max(frac_pos, frac_neg)
                else:
                    role_code = "open_air_converged"
                    tent_frac = max(frac_pos, frac_neg)
            else:
                role_code = "open_air_converged"

            if override and override.placement_override:
                placement_source = "override"
                if override.placement_override == "a_inside":
                    role_code = "a_inside"
                elif override.placement_override == "b_inside":
                    role_code = "b_inside"
                elif override.placement_override in ("open_air", "converged"):
                    role_code = "open_air_converged"

            if role_code == "a_inside":
                out_id, in_id = bid, aid
                if prev_tent_inside_id is not None and prev_tent_inside_id != aid:
                    role_swapped = True
                prev_tent_inside_id = aid
                role_label = (
                    f"{aid.upper()} inside / {bid.upper()} outside"
                    + (" (ROLE SWAP)" if role_swapped else "")
                )
            elif role_code == "b_inside":
                out_id, in_id = aid, bid
                if prev_tent_inside_id is not None and prev_tent_inside_id != bid:
                    role_swapped = True
                prev_tent_inside_id = bid
                role_label = (
                    f"{bid.upper()} inside / {aid.upper()} outside"
                    + (" (ROLE SWAP)" if role_swapped else "")
                )
            elif role_code == "open_air_near_gear":
                if med_dt is not None and med_dt >= 0:
                    out_id, in_id = bid, aid
                    role_label = f"Open-air ({aid.upper()} near gear, {bid.upper()} exposed)"
                else:
                    out_id, in_id = aid, bid
                    role_label = f"Open-air ({bid.upper()} near gear, {aid.upper()} exposed)"
            else:
                out_id, in_id = bid, aid
                role_label = "Open-air (converged)"
        else:
            role_code = "single_sensor"
            out_id = aid
            in_id = None
            role_label = f"Single sensor ({sensor_a.config.name})"

        has_post_dawn = False
        if stay_end > ov_end + timedelta(minutes=15):
            for sid in full_stats:
                if sid in ov_stats:
                    if (ov_stats[sid].temp_min_f - full_stats[sid].temp_min_f) >= 1.0:
                        has_post_dawn = True
                    if (full_stats[sid].rh_max_pct - ov_stats[sid].rh_max_pct) >= 4.0:
                        has_post_dawn = True

        anomalies: list[CampAnomaly] = []
        for src in active_sources:
            anomalies.extend(
                _detect_camp_anomalies(
                    src.config.id,
                    src.config.name,
                    full_stay_samples[src.config.id],
                    jump_threshold_f=w_cfg.camp_pulse_jump_f,
                    window_min=w_cfg.camp_pulse_window_min,
                )
            )
        anomalies.sort(key=lambda x: x.ts_local)

        night_results.append(
            NightCampWeather(
                night_num=n_idx + 1,
                evening_date=eve_date_str,
                morning_date=morn_date_str,
                camp_label=camp_label,
                camp_ele_ft=t_eve.get("end_ele_ft"),
                shelter=override.shelter if override else None,
                stay_start=stay_start,
                stay_end=stay_end,
                role_code=role_code,
                role_label=role_label,
                role_swapped=role_swapped,
                placement_source=placement_source,
                outside_sensor_id=out_id,
                inside_sensor_id=in_id,
                deep_sleep_samples=ds_pair_count,
                deep_sleep_dt_cal_f=med_dt,
                deep_sleep_drh_cal_pct=med_drh,
                deep_sleep_dah_cal_g_m3=med_dah,
                deep_sleep_tent_fraction=tent_frac,
                overnight_stats=ov_stats,
                full_stay_stats=full_stats,
                deep_sleep_stats=ds_stats,
                has_post_dawn_shift=has_post_dawn,
                anomalies=tuple(anomalies),
            )
        )

    trail_windows = [(trk["start_local"], trk["end_local"]) for trk in tracks]
    hour_buckets_a: dict[datetime, list[WeatherSample]] = {}
    hour_buckets_b: dict[datetime, list[WeatherSample]] = {}
    all_hours: set[datetime] = set()

    for s in trip_samples.get(sensor_a.config.id, []):
        hk = s.ts_local.replace(minute=0, second=0, microsecond=0)
        hour_buckets_a.setdefault(hk, []).append(s)
        all_hours.add(hk)
    if sensor_b is not None:
        for s in trip_samples.get(sensor_b.config.id, []):
            hk = s.ts_local.replace(minute=0, second=0, microsecond=0)
            hour_buckets_b.setdefault(hk, []).append(s)
            all_hours.add(hk)

    hourly_rows: list[HourlyWeatherRow] = []
    for hk in sorted(all_hours):
        mid = hk + timedelta(minutes=30)
        phase = "trail" if any(t0 <= mid <= t1 for t0, t1 in trail_windows) else "camp"
        ba = hour_buckets_a.get(hk, [])
        bb = hour_buckets_b.get(hk, [])
        ta = statistics.fmean(s.temp_f for s in ba) if ba else None
        rha = statistics.fmean(s.rh_pct for s in ba) if ba else None
        dpa = statistics.fmean(s.dp_f for s in ba) if ba else None
        aha = statistics.fmean(s.ah_g_m3 for s in ba) if ba else None
        tb = statistics.fmean(s.temp_f for s in bb) if bb else None
        rhb = statistics.fmean(s.rh_pct for s in bb) if bb else None
        dpb = statistics.fmean(s.dp_f for s in bb) if bb else None
        ahb = statistics.fmean(s.ah_g_m3 for s in bb) if bb else None
        dt_c = ((ta - dt_cal_off) - tb) if (ta is not None and tb is not None) else None
        dah_c = ((aha - dah_cal_off) - ahb) if (aha is not None and ahb is not None) else None
        hourly_rows.append(
            HourlyWeatherRow(
                hour_local=hk,
                phase=phase,
                t_a_f=ta,
                rh_a_pct=rha,
                dp_a_f=dpa,
                t_b_f=tb,
                rh_b_pct=rhb,
                dp_b_f=dpb,
                dt_cal_f=dt_c,
                dah_cal_g_m3=dah_c,
            )
        )

    trip_name = cfg.trip_root.name if cfg.trip_root is not None else cfg.paths.output_dir.resolve().parent.name
    return TripWeatherReport(
        trip_name=trip_name,
        tz_label=cfg.trip.tz_label,
        export_timezone=w_cfg.export_timezone,
        sources=active_sources,
        trip_start=trip_start,
        trip_end=trip_end,
        calibration=calibration,
        trip_extremes=trip_extremes,
        days=tuple(day_results),
        nights=tuple(night_results),
        hourly_rows=tuple(hourly_rows),
        trip_samples={k: tuple(v) for k, v in trip_samples.items()},
    )


# =============================================================================
# Markdown Formatters (manifest.md, trip_summary_input.md, weather_log.md)
# =============================================================================

def _format_night_bullets(
    night: NightCampWeather,
    tz_lbl: str,
    prefix_note: str | None = None,
) -> list[str]:
    """Format one night's placement, lows, peak RH, post-dawn shift, and anomalies as bullets."""
    ele_s = f", {night.camp_ele_ft:,.0f} ft" if night.camp_ele_ft is not None else ""
    sh_s = f" [{night.shelter}]" if night.shelter else ""
    lines = [
        f"- **Night {night.night_num} — {night.camp_label}{ele_s}** "
        f"({night.evening_date} → {night.morning_date}){sh_s}:"
    ]
    if prefix_note:
        lines.append(f"  *{prefix_note}*")

    ah_bit = ""
    if night.deep_sleep_dah_cal_g_m3 is not None and night.deep_sleep_dt_cal_f is not None:
        ah_bit = f" (`ΔAH = {night.deep_sleep_dah_cal_g_m3:+.2f} g/m³`, `ΔT = {night.deep_sleep_dt_cal_f:+.2f}°F`)"
    lines.append(f"  - Placement: **{night.role_label}**{ah_bit}")

    out_ov = night.overnight_stats.get(night.outside_sensor_id) or night.full_stay_stats.get(night.outside_sensor_id)
    in_ov = (
        (night.overnight_stats.get(night.inside_sensor_id) or night.full_stay_stats.get(night.inside_sensor_id))
        if night.inside_sensor_id
        else None
    )
    if out_ov and in_ov:
        lines.append(
            f"  - Core overnight (20:00–07:00 {tz_lbl}): Out low **{out_ov.temp_min_f:.1f}°F** ({out_ov.temp_min_ts:%H:%M}) "
            f"/ In low **{in_ov.temp_min_f:.1f}°F** ({in_ov.temp_min_ts:%H:%M}) | "
            f"Peak RH **{out_ov.rh_max_pct:.1f}%** out / **{in_ov.rh_max_pct:.1f}%** in "
            f"({in_ov.rh_max_ts:%H:%M}, DP {in_ov.rh_max_dp_f:.1f}°F, min spread {in_ov.min_spread_f:.1f}°F)"
        )
    elif out_ov:
        lines.append(
            f"  - Core overnight (20:00–07:00 {tz_lbl}): Low **{out_ov.temp_min_f:.1f}°F** ({out_ov.temp_min_ts:%H:%M}) | "
            f"Peak RH **{out_ov.rh_max_pct:.1f}%** ({out_ov.rh_max_ts:%H:%M}, DP {out_ov.rh_max_dp_f:.1f}°F, min spread {out_ov.min_spread_f:.1f}°F)"
        )

    if night.has_post_dawn_shift:
        out_fs = night.full_stay_stats.get(night.outside_sensor_id)
        in_fs = night.full_stay_stats.get(night.inside_sensor_id) if night.inside_sensor_id else None
        if out_fs and in_fs:
            lines.append(
                f"  - Post-dawn shaded camp (through {night.stay_end:%H:%M} {tz_lbl}): "
                f"Min **{out_fs.temp_min_f:.1f}°F** out ({out_fs.temp_min_ts:%H:%M}) / "
                f"**{in_fs.temp_min_f:.1f}°F** in ({in_fs.temp_min_ts:%H:%M}) | "
                f"Peak RH **{out_fs.rh_max_pct:.1f}%** out ({out_fs.rh_max_ts:%H:%M}) / "
                f"**{in_fs.rh_max_pct:.1f}%** in ({in_fs.rh_max_ts:%H:%M})"
            )
        elif out_fs:
            lines.append(
                f"  - Post-dawn shaded camp (through {night.stay_end:%H:%M} {tz_lbl}): "
                f"Min **{out_fs.temp_min_f:.1f}°F** ({out_fs.temp_min_ts:%H:%M}) | "
                f"Peak RH **{out_fs.rh_max_pct:.1f}%** ({out_fs.rh_max_ts:%H:%M})"
            )

    for anom in night.anomalies[:2]:
        lines.append(
            f"  - Flagged camp pulse: **{anom.sensor_name}** spiked +{anom.jump_f:.1f}°F to "
            f"**{anom.temp_f:.1f}°F / {anom.rh_pct:.1f}% RH** at {anom.ts_local:%H:%M} {tz_lbl} "
            f"(likely stove/pocket/wakeup handling, not ambient air)"
        )
    return lines


def format_manifest_weather_section(
    report: TripWeatherReport,
    day_num: int,
    date_str: str,
    units: list[dict[str, Any]] | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    """Format the compact ``## Weather & Microclimate`` block for a day's ``manifest.md``.

    Returns ``(markdown_lines, unit_cues_by_unit_id)`` where ``unit_cues_by_unit_id``
    attaches a subtle one-line cue only to units overlapping a flagged daytime spike.
    """
    tz_lbl = report.tz_label
    day_w = report.day_by_date(date_str)
    prev_night = report.night_by_morning_date(date_str)
    tonight = report.night_by_evening_date(date_str)
    if day_w is None and prev_night is None and tonight is None:
        return [], {}

    sensor_desc = ", ".join(f"{s.config.id.upper()} = {s.config.name}" for s in report.sources)
    cal_part = ""
    if report.calibration is not None:
        c = report.calibration
        cal_part = (
            f" | Calibrated offset ({c.sensor_a_id.upper()} − {c.sensor_b_id.upper()}): "
            f"{c.median_dt_f:+.2f}°F, {c.median_drh_pct:+.2f}% RH ({c.start_date}–{c.end_date})"
        )

    lines = [
        "## Weather & Microclimate",
        f"*Sensors: {sensor_desc}{cal_part}*",
        "",
    ]

    if prev_night is not None:
        lines.extend(
            _format_night_bullets(
                prev_night,
                tz_lbl,
                prefix_note=f"Option B: reference only for morning wakeup/condensation context in Day{day_num:02d}_01",
            )
        )

    unit_cues: dict[str, list[str]] = {}
    if day_w is not None and day_w.sensor_stats:
        lines.append(
            f"- **Day {day_num} Trail Window ({day_w.start_local:%H:%M}–{day_w.end_local:%H:%M} {tz_lbl}):**"
        )
        peak_bits: list[str] = []
        low_bits: list[str] = []
        for src in report.sources:
            st = day_w.sensor_stats.get(src.config.id)
            if st is None:
                continue
            peak_bits.append(
                f"**{st.temp_max_f:.1f}°F** ({src.config.id.upper()} @ {st.temp_max_ts:%H:%M}, "
                f"RH {st.temp_max_rh_pct:.0f}%; min RH {st.rh_min_pct:.1f}% @ {st.rh_min_ts:%H:%M})"
            )
            low_bits.append(f"**{st.temp_min_f:.1f}°F** ({src.config.id.upper()} @ {st.temp_min_ts:%H:%M})")

        spike_tag = ""
        if day_w.solar_spike_flagged and day_w.max_temp_diff_f is not None:
            spike_tag = f" — *solar pack-lid divergence ({abs(day_w.max_temp_diff_f):.1f}°F split)*"
        lines.append(f"  - Daytime peak: {' / '.join(peak_bits)}{spike_tag}")
        lines.append(f"  - Trail low: {' / '.join(low_bits)}")
        if day_w.exposed_slew_hint:
            lines.append(f"  - Daytime exposure: {day_w.exposed_slew_hint}")

        if day_w.solar_spike_flagged and day_w.hotter_sensor_id and units:
            hot_st = day_w.sensor_stats.get(day_w.hotter_sensor_id)
            if hot_st is not None:
                peak_ts = hot_st.temp_max_ts
                for u in units:
                    u_start = u.get("time_start")
                    u_end = u.get("time_end")
                    if u_start is None or u_end is None:
                        continue
                    if (u_start - timedelta(minutes=10)) <= peak_ts <= (u_end + timedelta(minutes=20)):
                        unit_cues.setdefault(u["unit_id"], []).append(
                            f"Solar pack-lid spike reached **{hot_st.temp_max_f:.1f}°F** "
                            f"({day_w.hotter_sensor_id.upper()} @ {peak_ts:%H:%M} {tz_lbl}, "
                            f"min RH {hot_st.rh_min_pct:.1f}%)"
                        )

    if tonight is not None:
        lines.extend(
            _format_night_bullets(
                tonight,
                tz_lbl,
                prefix_note="Option B: anchor overnight lows, RH & shelter setup in today's evening/night camp unit",
            )
        )

    return lines, unit_cues


def format_summary_input_weather_section(report: TripWeatherReport) -> list[str]:
    """Format a compact weather & microclimate table for ``trip_summary_input.md``."""
    tz_lbl = report.tz_label
    lines = [
        "## Weather & Microclimate Summary",
    ]
    for src in report.sources:
        st = report.trip_extremes.get(src.config.id)
        if st is None:
            continue
        lines.append(
            f"- **{src.config.name} (`{src.config.id.upper()}`):** "
            f"Avg {st.temp_avg_f:.1f}°F / {st.rh_avg_pct:.1f}% RH | "
            f"Min **{st.temp_min_f:.1f}°F** ({st.temp_min_ts:%Y-%m-%d %H:%M}) | "
            f"Max **{st.temp_max_f:.1f}°F** ({st.temp_max_ts:%Y-%m-%d %H:%M}) | "
            f"Max RH **{st.rh_max_pct:.1f}%** ({st.rh_max_ts:%Y-%m-%d %H:%M})"
        )
    if report.calibration is not None:
        c = report.calibration
        lines.append(
            f"- **Calibration Baseline ({c.start_date}–{c.end_date}, {c.source}):** "
            f"Median `{c.sensor_a_id.upper()} − {c.sensor_b_id.upper()}` = "
            f"{c.median_dt_f:+.2f}°F, {c.median_drh_pct:+.2f}% RH, {c.median_dah_g_m3:+.2f} g/m³"
        )
    lines.extend([
        "",
        f"| Day | Date | Camp (Night) | Trail Peak ({tz_lbl}) | Overnight Low Out / In ({tz_lbl}) | Peak RH Out / In | Placement |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ])
    for d in report.days:
        n = report.night_by_evening_date(d.date_str)
        peak_s = " / ".join(
            f"{d.sensor_stats[s.config.id].temp_max_f:.1f}°F ({s.config.id.upper()})"
            for s in report.sources
            if s.config.id in d.sensor_stats
        ) or "-"
        if n is not None:
            out_ov = n.overnight_stats.get(n.outside_sensor_id) or n.full_stay_stats.get(n.outside_sensor_id)
            in_ov = (
                (n.overnight_stats.get(n.inside_sensor_id) or n.full_stay_stats.get(n.inside_sensor_id))
                if n.inside_sensor_id
                else None
            )
            if out_ov and in_ov:
                low_s = f"{out_ov.temp_min_f:.1f}°F / {in_ov.temp_min_f:.1f}°F"
                rh_s = f"{out_ov.rh_max_pct:.1f}% / {in_ov.rh_max_pct:.1f}%"
            elif out_ov:
                low_s = f"{out_ov.temp_min_f:.1f}°F"
                rh_s = f"{out_ov.rh_max_pct:.1f}%"
            else:
                low_s, rh_s = "-", "-"
            camp_s = n.camp_label
            role_s = n.role_label
        else:
            camp_s, low_s, rh_s, role_s = "(Exit)", "—", "—", "—"
        lines.append(
            f"| **Day{d.day_num:02d}** | {d.date_str} | {camp_s} | {peak_s} | {low_s} | {rh_s} | {role_s} |"
        )
    return lines


def render_weather_log_markdown(report: TripWeatherReport) -> str:
    """Render a complete standalone ``output/weather_log.md`` Markdown report."""
    tz_lbl = report.tz_label
    span_s = f"{report.trip_start:%Y-%m-%d %H:%M} – {report.trip_end:%Y-%m-%d %H:%M} {tz_lbl}"

    lines: list[str] = [
        f"# Weather & Microclimate Log — {report.trip_name}",
        "",
        f"**Source:** Exact 1-minute thermo-hygrometer telemetry aligned to trip GPX tracks (`{span_s}`).",
        "",
        "## Sensor Setup & Calibration",
        "",
    ]
    for src in report.sources:
        lines.append(
            f"- **Sensor `{src.config.id.upper()}` (`{src.config.name}`):** `{src.path}` ({src.scope} scope)"
        )
    lines.append(
        f"- **Time-Zone Alignment:** Export timestamps converted from `{report.export_timezone}` to `{tz_lbl}`."
    )
    if report.calibration is not None:
        c = report.calibration
        lines.append(
            f"- **Indoor Calibration Baseline ({c.start_date} – {c.end_date}, {c.source}, `n = {c.sample_count:,}` min):** "
            f"`{c.sensor_a_id.upper()}` mean **{c.mean_t_a:.2f}°F / {c.mean_rh_a:.2f}% RH** vs. "
            f"`{c.sensor_b_id.upper()}` mean **{c.mean_t_b:.2f}°F / {c.mean_rh_b:.2f}% RH** — "
            f"median offset **`{c.median_dt_f:+.2f}°F` (`σ = {c.std_dt_f:.2f}°F`), "
            f"`{c.median_drh_pct:+.2f}% RH` (`σ = {c.std_drh_pct:.2f}%`), `{c.median_dah_g_m3:+.2f} g/m³`**."
        )
    elif report.is_dual_sensor:
        lines.append("- **Indoor Calibration Baseline:** No quiet indoor window detected; raw unadjusted differences used.")
    else:
        lines.append("- **Mode:** Single-sensor telemetry (dual-sensor inside/outside placement detection skipped).")

    lines.extend(["", f"### Trip Sensor Summary ({span_s})", ""])
    if report.is_dual_sensor:
        sa_cfg, sb_cfg = report.sources[0].config, report.sources[1].config
        sa = report.trip_extremes[sa_cfg.id]
        sb = report.trip_extremes[sb_cfg.id]
        lines.extend([
            f"| Metric | {sa_cfg.name} (`{sa_cfg.id.upper()}`) | {sb_cfg.name} (`{sb_cfg.id.upper()}`) | Difference (`{sa_cfg.id.upper()} − {sb_cfg.id.upper()}`) |",
            "| :--- | :--- | :--- | :---: |",
            f"| **Trip Average Temp** | {sa.temp_avg_f:.1f}°F | {sb.temp_avg_f:.1f}°F | {sa.temp_avg_f - sb.temp_avg_f:+.1f}°F |",
            f"| **Trip Minimum Temp** | **{sa.temp_min_f:.1f}°F** ({sa.temp_min_ts:%a %b %d, %H:%M}) | **{sb.temp_min_f:.1f}°F** ({sb.temp_min_ts:%a %b %d, %H:%M}) | {sa.temp_min_f - sb.temp_min_f:+.1f}°F |",
            f"| **Trip Maximum Temp** | **{sa.temp_max_f:.1f}°F** ({sa.temp_max_ts:%a %b %d, %H:%M}) | **{sb.temp_max_f:.1f}°F** ({sb.temp_max_ts:%a %b %d, %H:%M}) | {sa.temp_max_f - sb.temp_max_f:+.1f}°F |",
            f"| **Trip Average RH** | {sa.rh_avg_pct:.1f}% | {sb.rh_avg_pct:.1f}% | {sa.rh_avg_pct - sb.rh_avg_pct:+.1f}% |",
            f"| **Trip Minimum RH** | **{sa.rh_min_pct:.1f}%** ({sa.rh_min_ts:%a %b %d, %H:%M}) | **{sb.rh_min_pct:.1f}%** ({sb.rh_min_ts:%a %b %d, %H:%M}) | {sa.rh_min_pct - sb.rh_min_pct:+.1f}% |",
            f"| **Trip Maximum RH** | **{sa.rh_max_pct:.1f}%** ({sa.rh_max_ts:%a %b %d, %H:%M}) | **{sb.rh_max_pct:.1f}%** ({sb.rh_max_ts:%a %b %d, %H:%M}) | {sa.rh_max_pct - sb.rh_max_pct:+.1f}% |",
        ])
    else:
        s0_cfg = report.sources[0].config
        s0 = report.trip_extremes[s0_cfg.id]
        lines.extend([
            f"| Metric | {s0_cfg.name} (`{s0_cfg.id.upper()}`) |",
            "| :--- | :--- |",
            f"| **Trip Average Temp / RH** | {s0.temp_avg_f:.1f}°F / {s0.rh_avg_pct:.1f}% RH |",
            f"| **Trip Minimum Temp** | **{s0.temp_min_f:.1f}°F** ({s0.temp_min_ts:%a %b %d, %H:%M}) |",
            f"| **Trip Maximum Temp** | **{s0.temp_max_f:.1f}°F** ({s0.temp_max_ts:%a %b %d, %H:%M}) |",
            f"| **Trip Minimum RH** | **{s0.rh_min_pct:.1f}%** ({s0.rh_min_ts:%a %b %d, %H:%M}) |",
            f"| **Trip Maximum RH** | **{s0.rh_max_pct:.1f}%** ({s0.rh_max_ts:%a %b %d, %H:%M}) |",
        ])

    lines.extend([
        "",
        "## Day-by-Day & Camp Weather Log",
        "",
        f"| Day & Date | Route & GPX Window ({tz_lbl}) | Night's Camp | Daytime Trail Peak | Overnight Low (Out / In) | Overnight Peak RH (Out / In) | Dew Point, Spread & Notes |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ])
    for d in report.days:
        n = report.night_by_evening_date(d.date_str)
        day_col = f"**Day {d.day_num}** ({d.date_str})"
        route_col = f"{d.route_title} ({d.start_local:%H:%M}–{d.end_local:%H:%M})"
        peak_col = " / ".join(
            f"**{d.sensor_stats[s.config.id].temp_max_f:.1f}°F** ({s.config.id.upper()} @ {d.sensor_stats[s.config.id].temp_max_ts:%H:%M})"
            for s in report.sources
            if s.config.id in d.sensor_stats
        ) or "—"
        if d.solar_spike_flagged and d.max_temp_diff_f is not None:
            peak_col += f" *(+{abs(d.max_temp_diff_f):.1f}°F solar split)*"

        if n is None:
            camp_col = "*(Exit)*"
            low_col = "—"
            rh_col = "—"
            note_col = d.exposed_slew_hint or "Final exit leg."
        else:
            ele_s = f" ({n.camp_ele_ft:,.0f} ft)" if n.camp_ele_ft is not None else ""
            camp_col = f"**{n.camp_label}**{ele_s}"
            out_ov = n.overnight_stats.get(n.outside_sensor_id) or n.full_stay_stats.get(n.outside_sensor_id)
            in_ov = (
                (n.overnight_stats.get(n.inside_sensor_id) or n.full_stay_stats.get(n.inside_sensor_id))
                if n.inside_sensor_id
                else None
            )
            if out_ov and in_ov:
                low_col = f"**{out_ov.temp_min_f:.1f}°F** ({out_ov.temp_min_ts:%H:%M}) / **{in_ov.temp_min_f:.1f}°F** ({in_ov.temp_min_ts:%H:%M})"
                rh_col = f"**{out_ov.rh_max_pct:.1f}%** ({out_ov.rh_max_ts:%H:%M}) / **{in_ov.rh_max_pct:.1f}%** ({in_ov.rh_max_ts:%H:%M})"
                notes_bits = [f"{n.role_label}; In DP {in_ov.rh_max_dp_f:.1f}°F (min spread {in_ov.min_spread_f:.1f}°F)"]
            elif out_ov:
                low_col = f"**{out_ov.temp_min_f:.1f}°F** ({out_ov.temp_min_ts:%H:%M})"
                rh_col = f"**{out_ov.rh_max_pct:.1f}%** ({out_ov.rh_max_ts:%H:%M})"
                notes_bits = [f"DP {out_ov.rh_max_dp_f:.1f}°F (min spread {out_ov.min_spread_f:.1f}°F)"]
            else:
                low_col, rh_col, notes_bits = "—", "—", []

            if n.has_post_dawn_shift:
                out_fs = n.full_stay_stats.get(n.outside_sensor_id)
                in_fs = n.full_stay_stats.get(n.inside_sensor_id) if n.inside_sensor_id else None
                if out_fs and in_fs:
                    low_col += f"; Shaded AM {out_fs.temp_min_f:.1f}°F / {in_fs.temp_min_f:.1f}°F"
                    rh_col += f"; AM {out_fs.rh_max_pct:.1f}% / {in_fs.rh_max_pct:.1f}%"
                elif out_fs:
                    low_col += f"; Shaded AM {out_fs.temp_min_f:.1f}°F"
                    rh_col += f"; AM {out_fs.rh_max_pct:.1f}%"
            if n.shelter:
                notes_bits.append(n.shelter)
            if n.anomalies:
                a0 = n.anomalies[0]
                notes_bits.append(f"Pulse: {a0.sensor_id.upper()} {a0.temp_f:.1f}°F/{a0.rh_pct:.1f}% @ {a0.ts_local:%H:%M}")
            note_col = ". ".join(notes_bits)

        lines.append(f"| {day_col} | {route_col} | {camp_col} | {peak_col} | {low_col} | {rh_col} | {note_col} |")

    if report.is_dual_sensor and report.nights:
        a_id = report.sources[0].config.id.upper()
        b_id = report.sources[1].config.id.upper()
        lines.extend([
            "",
            f"## Deep-Sleep Psychrometric Placement Audit (00:00–05:30 {tz_lbl})",
            "",
            f"| Night & Camp | Shelter | Median `ΔT` (`{a_id}−{b_id}`) | Median `ΔRH` (`{a_id}−{b_id}`) | Median `ΔAH` (`{a_id}−{b_id}`) | Min Interior DP Spread | Classification |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
        ])
        for n in report.nights:
            ele_s = f" ({n.camp_ele_ft:,.0f} ft)" if n.camp_ele_ft is not None else ""
            dt_s = f"{n.deep_sleep_dt_cal_f:+.2f}°F" if n.deep_sleep_dt_cal_f is not None else "—"
            drh_s = f"{n.deep_sleep_drh_cal_pct:+.1f}%" if n.deep_sleep_drh_cal_pct is not None else "—"
            dah_s = f"**{n.deep_sleep_dah_cal_g_m3:+.2f} g/m³**" if n.deep_sleep_dah_cal_g_m3 is not None else "—"
            in_ds = n.deep_sleep_stats.get(n.inside_sensor_id) if n.inside_sensor_id else None
            sp_s = f"{in_ds.min_spread_f:.1f}°F" if in_ds is not None else "—"
            src_tag = " *(override)*" if n.placement_source == "override" else ""
            lines.append(
                f"| **Night {n.night_num}:** {n.camp_label}{ele_s} | {n.shelter or '—'} | "
                f"{dt_s} | {drh_s} | {dah_s} | {sp_s} | {n.role_label}{src_tag} |"
            )

    lines.append("")
    return "\n".join(lines)
