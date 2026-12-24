"""
cairn-log :: Telemetry Value Models & UTC Epoch Helpers
=======================================================

Pure frozen value records for weather sensors, biometrics streams, activity
sessions, and ingestion audit rows shared across ``adapters/`` and ``core/``
without introducing SQLite or configuration dependencies into vendor adapters.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path


def dt_to_utc_ms(dt: datetime) -> int:
    """Convert a timezone-aware (or UTC-assumed naive) ``datetime`` to UTC epoch milliseconds."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return int(round(dt.timestamp() * 1000.0))


def utc_ms_to_dt(ts_ms: int) -> datetime:
    """Convert integer UTC epoch milliseconds to a timezone-aware UTC ``datetime``."""
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)


def utc_ms_to_iso(ts_ms: int) -> str:
    """Format integer UTC epoch milliseconds as ``YYYY-MM-DDTHH:MM:SSZ`` (or ``.mmmZ``)."""
    whole_sec, rem_ms = divmod(int(ts_ms), 1000)
    dt = datetime.fromtimestamp(whole_sec, tz=timezone.utc)
    if rem_ms:
        return f"{dt:%Y-%m-%dT%H:%M:%S}.{rem_ms:03d}Z"
    return f"{dt:%Y-%m-%dT%H:%M:%S}Z"


def iso_to_utc_ms(iso_str: str) -> int:
    """Parse an ISO-8601 timestamp string (including trailing ``Z``) into UTC epoch milliseconds."""
    cleaned = iso_str.strip()
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt_to_utc_ms(dt)


def compute_file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute hex SHA-256 digest of a file on disk using streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class DeviceRecord:
    """Metadata row describing a weather sensor or biometrics source in ``devices``."""

    device_id: str
    label: str
    domain: str
    vendor: str | None = None
    model: str | None = None
    meta_json: str | None = None


@dataclass(frozen=True)
class IngestLogRecord:
    """Audit row recording an idempotent file import in ``ingest_log``."""

    file_sha256: str
    source_path: str
    adapter: str
    ingested_at_utc: str
    row_count: int
    min_ts_ms: int | None = None
    max_ts_ms: int | None = None


@dataclass(frozen=True)
class WeatherRow:
    """Single temperature and relative-humidity observation in ``weather_samples``."""

    device_id: str
    ts_ms: int
    temp_f: float
    rh_pct: float


@dataclass(frozen=True)
class BioStepRow:
    """Step-count interval ``[start_ms, end_ms]`` in ``bio_steps``."""

    start_ms: int
    end_ms: int
    source: str
    steps: int


@dataclass(frozen=True)
class BioSampleRow:
    """Instantaneous scalar biometrics sample (HR, glucose, HRV, SpO2, stress) in ``bio_samples``."""

    ts_ms: int
    source: str
    metric: str
    value: float


@dataclass(frozen=True)
class BioSleepRow:
    """Sleep stage interval ``[start_ms, end_ms]`` in ``bio_sleep``."""

    start_ms: int
    end_ms: int
    source: str
    stage: str


@dataclass(frozen=True)
class BioActivityRow:
    """Recorded workout or hike session summary row in ``bio_activities``."""

    activity_id: str
    source: str
    start_ms: int
    end_ms: int
    sport: str | None = None
    sub_sport: str | None = None
    pack_weight_kg: float | None = None
    distance_m: float | None = None
    ascent_m: float | None = None
    descent_m: float | None = None
    active_kcal: int | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    avg_cadence_spm: float | None = None
    avg_power_w: float | None = None
    aerobic_te: float | None = None
    anaerobic_te: float | None = None
    training_load: float | None = None
    gpx_exported: str | None = None


@dataclass(frozen=True)
class BioActivityRecordRow:
    """High-frequency per-second activity stream sample in ``bio_activity_records``."""

    activity_id: str
    ts_ms: int
    lat: float | None = None
    lon: float | None = None
    ele_m: float | None = None
    hr_bpm: int | None = None
    cadence_spm: float | None = None
    speed_mps: float | None = None
    power_w: float | None = None
    grade_pct: float | None = None
    temp_c: float | None = None
    stamina_pct: float | None = None


@dataclass(frozen=True)
class BioDailyRow:
    """Daily physiological readiness and summary metrics in ``bio_daily``."""

    date_local: str
    source: str
    resting_hr: int | None = None
    hrv_avg_ms: float | None = None
    hrv_status: str | None = None
    sleep_score: int | None = None
    bb_min: int | None = None
    bb_max: int | None = None
    stress_avg: int | None = None
    training_readiness: int | None = None
    vo2_max: float | None = None
    active_kcal: int | None = None
    bmr_kcal: int | None = None


@dataclass(frozen=True)
class TelemetryDbStats:
    """Lightweight inventory summary of ``shared/telemetry.sqlite`` for ``cairn status``."""

    exists: bool
    db_path: Path
    schema_version: int = 0
    ingest_count: int = 0
    weather_device_count: int = 0
    weather_devices: tuple[str, ...] = ()
    weather_row_count: int = 0
    weather_min_ms: int | None = None
    weather_max_ms: int | None = None
    bio_step_rows: int = 0
    bio_sample_rows: int = 0
    bio_sleep_rows: int = 0
    bio_activity_rows: int = 0
    bio_daily_rows: int = 0
    bio_sources: tuple[str, ...] = ()
    bio_metrics: tuple[str, ...] = ()
    bio_min_ms: int | None = None
    bio_max_ms: int | None = None
