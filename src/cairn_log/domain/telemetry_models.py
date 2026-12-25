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
import math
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


def parse_iso_utc(raw: object) -> datetime | None:
    """Parse an ISO-8601 timestamp string, datetime, or epoch number into an aware UTC ``datetime``."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            return None
        sec = (val / 1000.0) if abs(val) >= 10_000_000_000.0 else val
        try:
            return datetime.fromtimestamp(sec, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit() or (text.startswith(("+", "-")) and text[1:].isdigit()):
        ival = int(text)
        sec = (ival / 1000.0) if abs(ival) >= 10_000_000_000 else float(ival)
        try:
            return datetime.fromtimestamp(sec, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def iso_to_utc_ms(iso_str: str) -> int:
    """Parse an ISO-8601 timestamp string (including trailing ``Z``) into UTC epoch milliseconds."""
    cleaned = iso_str.strip()
    if not cleaned:
        raise ValueError("Empty ISO-8601 timestamp string.")
    parsed = parse_iso_utc(cleaned)
    if parsed is None:
        raise ValueError(f"Invalid ISO-8601 timestamp string: {iso_str!r}")
    return dt_to_utc_ms(parsed)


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
class TimelinePoint:
    """Single timestamped WGS84 breadcrumb or visit edge from Google Timeline."""

    lat: float
    lon: float
    time_utc: datetime
    ele_m: float | None = None
    accuracy_m: float | None = None
    source: str = "timeline_path"
    label: str | None = None

    @property
    def ts(self) -> float:
        """UTC Unix timestamp in floating-point seconds."""
        return self.time_utc.timestamp()


@dataclass(frozen=True)
class TimelineVisit:
    """Stationary place visit interval from ``semanticSegments`` or ``placeVisit``."""

    lat: float
    lon: float
    start_utc: datetime
    end_utc: datetime
    name: str | None = None
    semantic_type: str | None = None
    probability: float | None = None


@dataclass(frozen=True)
class TimelineActivity:
    """Travel-mode segment mapped to an OpenRouteService routing profile hint."""

    start_utc: datetime
    end_utc: datetime
    activity_type: str
    mapped_profile: str | None
    start_lat: float | None = None
    start_lon: float | None = None
    end_lat: float | None = None
    end_lon: float | None = None
    distance_m: float | None = None
    probability: float | None = None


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
