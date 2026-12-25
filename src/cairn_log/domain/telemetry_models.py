"""
cairn-log :: Telemetry Value Models & UTC Epoch Helpers
=======================================================

Pure frozen value records for weather sensors, biometrics streams, activity
sessions, and ingestion audit rows shared across ``adapters/`` and ``core/``
without introducing SQLite or configuration dependencies into vendor adapters.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
from pathlib import Path
from typing import Sequence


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


def source_priority_rank(source: str, priority: Sequence[str]) -> int:
    """Return integer priority rank for ``source`` (smaller index is preferred)."""
    p_list = list(priority)
    if source in p_list:
        return p_list.index(source)
    low = source.lower()
    for idx, tok in enumerate(p_list):
        if tok.lower() in low:
            return idx
    return len(p_list) + 1


def resolve_steps_by_priority(
    steps: Sequence[BioStepRow],
    priority: Sequence[str],
) -> list[BioStepRow]:
    """Resolve overlapping step intervals by awarding each elementary span to the top-ranked source."""
    valid = [s for s in steps if s.end_ms > s.start_ms and s.steps > 0]
    if not valid:
        return []
    cuts = sorted({pt for s in valid for pt in (s.start_ms, s.end_ms)})
    if len(cuts) < 2:
        return []

    ordered = sorted(valid, key=lambda s: (s.start_ms, source_priority_rank(s.source, priority)))
    out: list[BioStepRow] = []
    active: list[BioStepRow] = []
    ptr = 0
    carry_by_src: dict[str, float] = {}

    for i in range(len(cuts) - 1):
        c0, c1 = cuts[i], cuts[i + 1]
        if c1 <= c0:
            continue
        while ptr < len(ordered) and ordered[ptr].start_ms <= c0:
            if ordered[ptr].end_ms > c0:
                active.append(ordered[ptr])
            ptr += 1
        active = [a for a in active if a.end_ms > c0]
        if not active:
            continue

        winner = min(active, key=lambda a: (source_priority_rank(a.source, priority), a.end_ms - a.start_ms))
        frac = (c1 - c0) / float(winner.end_ms - winner.start_ms)
        exact = winner.steps * frac + carry_by_src.get(winner.source, 0.0)
        whole = int(round(exact))
        carry_by_src[winner.source] = exact - whole
        if whole <= 0:
            continue
        if out and out[-1].source == winner.source and out[-1].end_ms == c0:
            prev = out[-1]
            out[-1] = BioStepRow(prev.start_ms, c1, prev.source, prev.steps + whole)
        else:
            out.append(BioStepRow(c0, c1, winner.source, whole))
    return out


def resample_steps_to_bins(
    resolved_steps: Sequence[BioStepRow],
    bins_ms: Sequence[tuple[int, int]],
) -> list[float]:
    """Pro-rate non-overlapping ``resolved_steps`` across arbitrary ``(b0_ms, b1_ms)`` bins."""
    if not resolved_steps or not bins_ms:
        return [0.0] * len(bins_ms)
    ends = [s.end_ms for s in resolved_steps]
    totals: list[float] = []
    for b0, b1 in bins_ms:
        if b1 <= b0:
            totals.append(0.0)
            continue
        idx = bisect.bisect_right(ends, b0)
        acc = 0.0
        while idx < len(resolved_steps) and resolved_steps[idx].start_ms < b1:
            st = resolved_steps[idx]
            ov = min(b1, st.end_ms) - max(b0, st.start_ms)
            if ov > 0:
                acc += st.steps * (ov / float(st.end_ms - st.start_ms))
            idx += 1
        totals.append(acc)
    return totals


def resolve_samples_by_priority(
    samples: Sequence[BioSampleRow],
    priority: Sequence[str],
) -> list[BioSampleRow]:
    """Deduplicate identical ``(metric, ts_ms // 1000)`` observations by ``source_priority``."""
    chosen: dict[tuple[str, int], BioSampleRow] = {}
    for sm in samples:
        key = (sm.metric, sm.ts_ms // 1000)
        prev = chosen.get(key)
        if prev is None or source_priority_rank(sm.source, priority) < source_priority_rank(prev.source, priority):
            chosen[key] = sm
    return sorted(chosen.values(), key=lambda s: (s.ts_ms, s.metric))


def resolve_sleep_by_priority(
    sleep_rows: Sequence[BioSleepRow],
    priority: Sequence[str],
) -> list[BioSleepRow]:
    """Resolve overlapping multi-source sleep intervals by awarding each span to the top-ranked source."""
    valid = [
        s for s in sleep_rows
        if s.end_ms > s.start_ms and s.stage and s.stage.strip().lower() not in ("awake", "unmeasurable")
    ]
    if not valid:
        return []
    cuts = sorted({pt for s in valid for pt in (s.start_ms, s.end_ms)})
    ordered = sorted(valid, key=lambda s: (s.start_ms, source_priority_rank(s.source, priority)))
    out: list[BioSleepRow] = []
    active: list[BioSleepRow] = []
    ptr = 0
    for i in range(len(cuts) - 1):
        c0, c1 = cuts[i], cuts[i + 1]
        if c1 <= c0:
            continue
        while ptr < len(ordered) and ordered[ptr].start_ms <= c0:
            if ordered[ptr].end_ms > c0:
                active.append(ordered[ptr])
            ptr += 1
        active = [a for a in active if a.end_ms > c0]
        if not active:
            continue
        winner = min(active, key=lambda a: (source_priority_rank(a.source, priority), a.end_ms - a.start_ms))
        if out and out[-1].source == winner.source and out[-1].stage == winner.stage and out[-1].end_ms == c0:
            out[-1] = BioSleepRow(out[-1].start_ms, c1, out[-1].source, out[-1].stage)
        else:
            out.append(BioSleepRow(c0, c1, winner.source, winner.stage))
    return out


def resolve_activities_by_priority(
    activities: Sequence[BioActivityRow],
    priority: Sequence[str],
) -> list[BioActivityRow]:
    """Deduplicate overlapping cross-source workout/hike sessions in ``source_priority`` order."""
    valid = [a for a in activities if a.end_ms >= a.start_ms]
    ordered = sorted(
        valid,
        key=lambda a: (source_priority_rank(a.source, priority), -(a.end_ms - a.start_ms), a.start_ms, a.activity_id),
    )
    kept: list[BioActivityRow] = []
    for cand in ordered:
        c_dur = max(1, cand.end_ms - cand.start_ms)
        duplicate = False
        for k in kept:
            if k.source == cand.source:
                continue
            ov = min(cand.end_ms, k.end_ms) - max(cand.start_ms, k.start_ms)
            if ov > 0 and ov >= min(60_000.0, 0.25 * min(c_dur, max(1, k.end_ms - k.start_ms))):
                duplicate = True
                break
        if not duplicate:
            kept.append(cand)
    return sorted(kept, key=lambda a: (a.start_ms, a.end_ms, a.activity_id))
