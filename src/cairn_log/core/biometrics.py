"""
cairn-log :: Core Biometrics, CGM & Movement Telemetry Engine
=============================================================

Pure standard-library biometrics and continuous glucose (CGM) analysis engine:
  - Two-tier loading: trip-local CSV slices (``trips/<slug>/biometrics/``) take
    precedence over ``shared/telemetry.sqlite`` (read-only).
  - Per-metric device priority resolution and exact step-interval pro-rating
    across arbitrary UTC grids (1-min, hourly, GPX rolling bins, story units).
  - GPX-coupled trail analytics: active vs. rest cadence classification,
    vehicle vs. foot screening, camp/off-track step counts, grade-band
    effective stride, and daily/hourly CGM summaries.
  - Idempotent SHA-256 ingestion (Google Fit ``.zip``, LibreView CGM ``.csv``,
    and Garmin Fenix ``.fit``/``.zip``), NAS CSV slice archival, and aligned
    wide CSV projection.
"""

from __future__ import annotations

import csv
import math
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from cairn_log.adapters.garmin_fit import (
    GarminFitParseResult,
    export_garmin_track_to_gpx,
    is_garmin_fit_file,
    is_garmin_fit_zip,
    parse_garmin_fit_file,
    parse_garmin_fit_zip,
)
from cairn_log.adapters.google_fit import (
    is_google_fit_takeout_zip,
    parse_google_fit_takeout_zip,
)
from cairn_log.adapters.libreview import (
    LibreViewTzWindow,
    is_libreview_glucose_csv,
    parse_libreview_csv,
    parse_libreview_window_bound,
)
from cairn_log.config import CairnConfig, resolve_timezone
from cairn_log.core.geo import FT_PER_M, FT_PER_MI, haversine_m, m_to_mi
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.tz_history import extract_timeline_tz_windows, load_shared_timezone_windows
from cairn_log.core.telemetry_db import (
    BioActivityRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    IngestLogRecord,
    TelemetryDB,
    compute_file_sha256,
    dt_to_utc_ms,
    utc_ms_to_iso,
)

STEPS_SLICE_FILENAME = "biometrics_steps.csv"
SAMPLES_SLICE_FILENAME = "biometrics_samples.csv"
SLEEP_SLICE_FILENAME = "biometrics_sleep.csv"
ACTIVITIES_SLICE_FILENAME = "biometrics_activities.csv"

STEPS_SLICE_HEADER = "start_time_utc,end_time_utc,duration_s,steps,source"
SAMPLES_SLICE_HEADER = "ts_utc,metric,value,quality,source"
SLEEP_SLICE_HEADER = "start_time_utc,end_time_utc,duration_min,stage,source"
ACTIVITIES_SLICE_HEADER = (
    "activity_id,start_time_utc,end_time_utc,sport,sub_sport,pack_weight_kg,"
    "active_kcal,avg_hr_bpm,max_hr_bpm,avg_cadence_spm,ascent_m,descent_m,gpx_exported,source"
)

WIDE_FENIX_COLUMNS = (
    "ts_utc",
    "steps",
    "cadence_spm",
    "hr_bpm",
    "stress",
    "body_battery",
    "resp_brpm",
    "spo2_pct",
    "hrv_ms",
    "glucose_mg_dl",
    "sleep_stage",
    "source",
)

GRADE_BANDS: tuple[tuple[str, str, float, float], ...] = (
    ("steep_down", "Steep Down (<-10%)", -1e9, -10.0),
    ("mod_down", "Mod Down (-10%..-3%)", -10.0, -3.0),
    ("flat", "Flat (-3%..+3%)", -3.0, 3.0),
    ("mod_up", "Mod Up (+3%..+10%)", 3.0, 10.0),
    ("steep_up", "Steep Up (>+10%)", 10.0, 1e9),
)



# =============================================================================
# Data Models
# =============================================================================

@dataclass(frozen=True)
class BiometricsIngestResult:
    """Summary of one ingested biometric archive/file into ``shared/telemetry.sqlite``."""

    source_path: Path
    target_db: Path
    adapter: str
    step_rows_new: int
    step_rows_total: int
    sample_rows_new: int
    sample_rows_total: int
    sleep_rows_new: int
    sleep_rows_total: int
    sources: tuple[str, ...]
    first_timestamp: str | None
    last_timestamp: str | None
    dry_run: bool
    skipped_by_hash: bool = False
    activity_rows_total: int = 0
    activity_record_rows_total: int = 0
    daily_rows_total: int = 0
    exported_gpx: Path | None = None
    tz_windows_summary: str | None = None


@dataclass(frozen=True)
class ResolvedBiometricsStore:
    """Describes where biometrics data for a trip is loaded from (``trip`` slice or ``sqlite``)."""

    scope: str  # "trip" | "sqlite"
    path: Path
    sources: tuple[str, ...]
    step_count: int
    sample_count: int
    sleep_count: int
    activity_count: int = 0


@dataclass(frozen=True)
class GradeBandStride:
    """Effective stride and cadence summary for one trail grade band (terrain roughness proxy)."""

    band_key: str
    band_label: str
    window_count: int
    distance_3d_m: float
    steps: float
    active_min: float
    effective_stride_m: float | None
    effective_stride_ft: float | None
    avg_cadence_spm: float | None


@dataclass(frozen=True)
class DayBiometrics:
    """Day-level biometrics & GPX-coupled movement summary."""

    day_num: int
    date_str: str
    route_title: str
    start_local: datetime
    end_local: datetime
    primary_source: str | None
    sources_used: tuple[str, ...]
    day_total_steps: int
    trail_steps: int
    off_trail_steps: int
    gpx_duration_min: float
    step_active_min: float
    step_rest_min: float
    step_rest_pct: float | None
    avg_active_cadence_spm: float | None
    peak_cadence_spm: float | None
    gpx_3d_distance_m: float
    effective_stride_m: float | None
    effective_stride_ft: float | None
    vehicle_flagged_min: float
    hr_sample_count: int = 0
    hr_avg_bpm: float | None = None
    hr_max_bpm: float | None = None
    sleep_total_min: float | None = None
    glucose_sample_count: int = 0
    glucose_avg_mg_dl: float | None = None
    glucose_min_mg_dl: float | None = None
    glucose_max_mg_dl: float | None = None
    glucose_tir_pct: float | None = None
    glucose_trail_avg_mg_dl: float | None = None
    glucose_over_350_count: int = 0
    grade_bands: tuple[GradeBandStride, ...] = ()


@dataclass(frozen=True)
class HourlyBiometricsRow:
    """One hourly aggregated biometric observation for Excel / charting."""

    hour_local: datetime
    phase: str  # "trail" | "camp"
    steps: int
    cadence_spm: float
    hr_avg_bpm: float | None
    hr_max_bpm: float | None
    source: str | None
    glucose_avg_mg_dl: float | None = None
    glucose_min_mg_dl: float | None = None
    glucose_max_mg_dl: float | None = None


@dataclass(frozen=True)
class TripBiometricsReport:
    """Complete biometrics & movement analysis across a trip's GPX span."""

    trip_name: str
    tz_label: str
    store: ResolvedBiometricsStore
    trip_start: datetime
    trip_end: datetime
    sources_used: tuple[str, ...]
    total_trip_steps: int
    total_trail_steps: int
    total_off_trail_steps: int
    days: tuple[DayBiometrics, ...]
    hourly_rows: tuple[HourlyBiometricsRow, ...]
    resolved_steps: tuple[BioStepRow, ...] = field(default_factory=tuple)
    resolved_hr: tuple[BioSampleRow, ...] = field(default_factory=tuple)
    resolved_sleep: tuple[BioSleepRow, ...] = field(default_factory=tuple)
    resolved_glucose: tuple[BioSampleRow, ...] = field(default_factory=tuple)
    resolved_activities: tuple[BioActivityRow, ...] = field(default_factory=tuple)

    def day_by_date(self, date_str: str) -> DayBiometrics | None:
        """Look up a ``DayBiometrics`` entry by ISO date string."""
        for d in self.days:
            if d.date_str == date_str:
                return d
        return None


# =============================================================================
# ISO Timestamp Parsing & Trip-Local CSV Slice I/O
# =============================================================================

def _parse_iso_utc_to_ms(raw: str) -> int | None:
    """Parse an ISO-8601 UTC string into integer epoch milliseconds."""
    s = raw.strip()
    if not s:
        return None
    try:
        dt_obj = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=timezone.utc)
        return dt_to_utc_ms(dt_obj)
    except ValueError:
        return None


def _read_steps_slice_csv(
    csv_path: Path,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[BioStepRow]:
    """Read ``biometrics_steps.csv`` into ``BioStepRow`` records."""
    if not csv_path.is_file():
        return []
    out: list[BioStepRow] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            s_ms = _parse_iso_utc_to_ms(row.get("start_time_utc") or "")
            e_ms = _parse_iso_utc_to_ms(row.get("end_time_utc") or "")
            if s_ms is None or e_ms is None or e_ms < s_ms:
                continue
            if start_ms is not None and e_ms < start_ms:
                continue
            if end_ms is not None and s_ms > end_ms:
                continue
            try:
                steps = int(float(row.get("steps") or "0"))
            except ValueError:
                continue
            if steps < 0:
                continue
            src = (row.get("source") or "unknown").strip() or "unknown"
            out.append(BioStepRow(start_ms=s_ms, end_ms=e_ms, source=src, steps=steps))
    out.sort(key=lambda r: (r.start_ms, r.end_ms, r.source))
    return out


def _read_samples_slice_csv(
    csv_path: Path,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[BioSampleRow]:
    """Read ``biometrics_samples.csv`` into ``BioSampleRow`` records."""
    if not csv_path.is_file():
        return []
    out: list[BioSampleRow] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            ts_ms = _parse_iso_utc_to_ms(row.get("ts_utc") or "")
            metric = (row.get("metric") or "").strip()
            if ts_ms is None or not metric:
                continue
            if start_ms is not None and ts_ms < start_ms:
                continue
            if end_ms is not None and ts_ms > end_ms:
                continue
            try:
                val = float(row.get("value") or "")
            except ValueError:
                continue
            q_raw = (row.get("quality") or "").strip()
            qual = int(q_raw) if q_raw else None
            src = (row.get("source") or "unknown").strip() or "unknown"
            out.append(BioSampleRow(metric=metric, ts_ms=ts_ms, source=src, value=val, quality=qual))
    out.sort(key=lambda r: (r.ts_ms, r.metric, r.source))
    return out


def _read_sleep_slice_csv(
    csv_path: Path,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[BioSleepRow]:
    """Read ``biometrics_sleep.csv`` into ``BioSleepRow`` records."""
    if not csv_path.is_file():
        return []
    out: list[BioSleepRow] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            s_ms = _parse_iso_utc_to_ms(row.get("start_time_utc") or "")
            e_ms = _parse_iso_utc_to_ms(row.get("end_time_utc") or "")
            stage = (row.get("stage") or "unknown").strip().lower()
            if s_ms is None or e_ms is None or e_ms <= s_ms:
                continue
            if start_ms is not None and e_ms < start_ms:
                continue
            if end_ms is not None and s_ms > end_ms:
                continue
            src = (row.get("source") or "unknown").strip() or "unknown"
            out.append(BioSleepRow(start_ms=s_ms, end_ms=e_ms, source=src, stage=stage))
    out.sort(key=lambda r: (r.start_ms, r.end_ms, r.source))
    return out


def _read_activities_slice_csv(
    csv_path: Path,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[BioActivityRow]:
    """Read ``biometrics_activities.csv`` into ``BioActivityRow`` records."""
    if not csv_path.is_file():
        return []
    out: list[BioActivityRow] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            s_ms = _parse_iso_utc_to_ms(row.get("start_time_utc") or "")
            e_ms = _parse_iso_utc_to_ms(row.get("end_time_utc") or "")
            aid = (row.get("activity_id") or "").strip()
            if s_ms is None or e_ms is None or e_ms < s_ms or not aid:
                continue
            if start_ms is not None and e_ms < start_ms:
                continue
            if end_ms is not None and s_ms > end_ms:
                continue
            src = (row.get("source") or "unknown").strip() or "unknown"
            sport = (row.get("sport") or "hiking").strip().lower() or "hiking"
            sub_sp = (row.get("sub_sport") or "").strip().lower() or None
            gpx_ex = (row.get("gpx_exported") or "").strip() or None

            def _opt_float(col: str) -> float | None:
                """Parse an optional float column from a CSV row."""
                raw_v = (row.get(col) or "").strip()
                if not raw_v:
                    return None
                try:
                    return float(raw_v)
                except ValueError:
                    return None

            def _opt_int(col: str) -> int | None:
                """Parse an optional integer column from a CSV row."""
                fv = _opt_float(col)
                return int(round(fv)) if fv is not None else None

            out.append(
                BioActivityRow(
                    activity_id=aid,
                    source=src,
                    start_ms=s_ms,
                    end_ms=e_ms,
                    sport=sport,
                    sub_sport=sub_sp,
                    pack_weight_kg=_opt_float("pack_weight_kg"),
                    active_kcal=_opt_int("active_kcal"),
                    avg_hr_bpm=_opt_float("avg_hr_bpm"),
                    max_hr_bpm=_opt_int("max_hr_bpm"),
                    avg_cadence_spm=_opt_float("avg_cadence_spm"),
                    ascent_m=_opt_float("ascent_m"),
                    descent_m=_opt_float("descent_m"),
                    gpx_exported=gpx_ex,
                )
            )
    out.sort(key=lambda r: (r.start_ms, r.end_ms, r.activity_id))
    return out


# =============================================================================
# Two-Tier Store Resolution & Loading
# =============================================================================

def resolve_biometrics_store(cfg: CairnConfig) -> ResolvedBiometricsStore | None:
    """Resolve biometrics source store: trip-local CSV slice takes precedence over SQLite.

    Returns ``None`` silently when biometrics are disabled or no data exists.
    Never creates ``shared/telemetry.sqlite``.
    """
    if not cfg.biometrics.enabled:
        return None

    bio_dir = cfg.paths.biometrics_dir
    steps_p = bio_dir / STEPS_SLICE_FILENAME
    samples_p = bio_dir / SAMPLES_SLICE_FILENAME
    sleep_p = bio_dir / SLEEP_SLICE_FILENAME
    acts_p = bio_dir / ACTIVITIES_SLICE_FILENAME
    if steps_p.is_file() or samples_p.is_file() or sleep_p.is_file() or acts_p.is_file():
        st_rows = _read_steps_slice_csv(steps_p)
        sa_rows = _read_samples_slice_csv(samples_p)
        sl_rows = _read_sleep_slice_csv(sleep_p)
        ac_rows = _read_activities_slice_csv(acts_p)
        srcs = sorted(
            {r.source for r in st_rows}
            | {r.source for r in sa_rows}
            | {r.source for r in sl_rows}
            | {r.source for r in ac_rows}
        )
        if st_rows or sa_rows or sl_rows or ac_rows:
            return ResolvedBiometricsStore(
                scope="trip",
                path=bio_dir,
                sources=tuple(srcs),
                step_count=len(st_rows),
                sample_count=len(sa_rows),
                sleep_count=len(sl_rows),
                activity_count=len(ac_rows),
            )

    db_p = cfg.paths.telemetry_db
    if db_p.is_file():
        with TelemetryDB(db_p, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
            src_sum = db.get_bio_source_summary()
            act_cnt = len(db.query_bio_activities())
            if src_sum:
                tot_st = sum(v[0] for v in src_sum.values())
                tot_sa = sum(v[1] for v in src_sum.values())
                tot_sl = sum(v[2] for v in src_sum.values())
                return ResolvedBiometricsStore(
                    scope="sqlite",
                    path=db_p,
                    sources=tuple(sorted(src_sum.keys())),
                    step_count=tot_st,
                    sample_count=tot_sa,
                    sleep_count=tot_sl,
                    activity_count=act_cnt,
                )

    return None


def _load_biometrics_window(
    cfg: CairnConfig,
    store: ResolvedBiometricsStore,
    start_ms: int,
    end_ms: int,
) -> tuple[list[BioStepRow], list[BioSampleRow], list[BioSleepRow], list[BioActivityRow]]:
    """Load raw steps, samples, sleep, and activities overlapping ``[start_ms, end_ms]`` from ``store``."""
    if store.scope == "trip":
        bio_dir = store.path
        return (
            _read_steps_slice_csv(bio_dir / STEPS_SLICE_FILENAME, start_ms=start_ms, end_ms=end_ms),
            _read_samples_slice_csv(bio_dir / SAMPLES_SLICE_FILENAME, start_ms=start_ms, end_ms=end_ms),
            _read_sleep_slice_csv(bio_dir / SLEEP_SLICE_FILENAME, start_ms=start_ms, end_ms=end_ms),
            _read_activities_slice_csv(bio_dir / ACTIVITIES_SLICE_FILENAME, start_ms=start_ms, end_ms=end_ms),
        )

    with TelemetryDB(store.path, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
        return (
            db.query_bio_steps(start_ms=start_ms, end_ms=end_ms),
            db.query_bio_samples(start_ms=start_ms, end_ms=end_ms),
            db.query_bio_sleep(start_ms=start_ms, end_ms=end_ms),
            db.query_bio_activities(start_ms=start_ms, end_ms=end_ms),
        )


# =============================================================================
# Source-Priority Resolution & Exact Interval Pro-Rating
# =============================================================================

def _source_rank(source: str, priority: Sequence[str]) -> tuple[int, str]:
    """Return a sort key placing configured priority sources ahead of unknown ones."""
    try:
        idx = list(priority).index(source)
        return (idx, source)
    except ValueError:
        return (len(priority), source)


def _merge_covered_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge sorted/unsorted ``(start_ms, end_ms)`` intervals."""
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            if e > pe:
                merged[-1] = (ps, e)
        else:
            merged.append((s, e))
    return merged


def _subtract_covered(start_ms: int, end_ms: int, covered: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return uncovered sub-intervals of ``[start_ms, end_ms]`` after removing ``covered``."""
    if not covered:
        return [(start_ms, end_ms)]
    if end_ms == start_ms:
        for cs, ce in covered:
            if cs <= start_ms <= ce:
                return []
        return [(start_ms, end_ms)]

    rem: list[tuple[int, int]] = []
    cur = start_ms
    for cs, ce in covered:
        if ce <= cur:
            continue
        if cs >= end_ms:
            break
        if cs > cur:
            rem.append((cur, cs))
        cur = max(cur, ce)
        if cur >= end_ms:
            break
    if cur < end_ms:
        rem.append((cur, end_ms))
    return rem


def resolve_steps_by_priority(
    rows: Sequence[BioStepRow],
    source_priority: Sequence[str],
) -> list[BioStepRow]:
    """Resolve overlapping multi-device step intervals using ``source_priority``.

    Higher-priority sources win wherever they have coverage; lower-priority
    sources fill uncovered time gaps (proportionally scaling steps if a
    lower-priority interval is partially clipped).
    """
    if not rows:
        return []
    by_src: dict[str, list[BioStepRow]] = {}
    for r in rows:
        by_src.setdefault(r.source, []).append(r)

    if len(by_src) == 1:
        return sorted(rows, key=lambda r: (r.start_ms, r.end_ms))

    ranked_sources = sorted(by_src.keys(), key=lambda s: _source_rank(s, source_priority))
    accepted: list[BioStepRow] = []
    covered: list[tuple[int, int]] = []

    for src in ranked_sources:
        src_rows = sorted(by_src[src], key=lambda r: (r.start_ms, r.end_ms))
        new_spans: list[tuple[int, int]] = []
        for r in src_rows:
            pieces = _subtract_covered(r.start_ms, r.end_ms, covered)
            if not pieces:
                continue
            total_dur = r.end_ms - r.start_ms
            if len(pieces) == 1 and pieces[0] == (r.start_ms, r.end_ms):
                accepted.append(r)
                new_spans.append((r.start_ms, r.end_ms))
            elif total_dur > 0:
                for ps, pe in pieces:
                    frac = (pe - ps) / total_dur
                    st_scaled = int(round(r.steps * frac))
                    if st_scaled > 0:
                        accepted.append(BioStepRow(start_ms=ps, end_ms=pe, source=r.source, steps=st_scaled))
                    new_spans.append((ps, pe))
        if new_spans:
            covered = _merge_covered_spans(covered + new_spans)

    accepted.sort(key=lambda r: (r.start_ms, r.end_ms, r.source))
    return accepted


def resolve_samples_by_priority(
    rows: Sequence[BioSampleRow],
    source_priority: Sequence[str],
    suppress_window_ms: int = 300_000,
) -> list[BioSampleRow]:
    """Resolve multi-device point samples per metric; suppress lower-priority points near primary coverage."""
    if not rows:
        return []
    by_metric: dict[str, list[BioSampleRow]] = {}
    for r in rows:
        by_metric.setdefault(r.metric, []).append(r)

    accepted: list[BioSampleRow] = []
    for metric_rows in by_metric.values():
        by_src: dict[str, list[BioSampleRow]] = {}
        for r in metric_rows:
            by_src.setdefault(r.source, []).append(r)
        if len(by_src) == 1:
            accepted.extend(metric_rows)
            continue

        ranked = sorted(by_src.keys(), key=lambda s: _source_rank(s, source_priority))
        covered: list[tuple[int, int]] = []
        for src in ranked:
            src_rows = sorted(by_src[src], key=lambda r: r.ts_ms)
            new_spans: list[tuple[int, int]] = []
            for r in src_rows:
                if _subtract_covered(r.ts_ms, r.ts_ms, covered):
                    accepted.append(r)
                    new_spans.append((r.ts_ms - suppress_window_ms, r.ts_ms + suppress_window_ms))
            if new_spans:
                covered = _merge_covered_spans(covered + new_spans)

    accepted.sort(key=lambda r: (r.ts_ms, r.metric, r.source))
    return accepted


def resolve_sleep_by_priority(
    rows: Sequence[BioSleepRow],
    source_priority: Sequence[str],
) -> list[BioSleepRow]:
    """Resolve overlapping multi-device sleep stage intervals using ``source_priority``."""
    if not rows:
        return []
    by_src: dict[str, list[BioSleepRow]] = {}
    for r in rows:
        by_src.setdefault(r.source, []).append(r)
    if len(by_src) == 1:
        return sorted(rows, key=lambda r: (r.start_ms, r.end_ms))

    ranked = sorted(by_src.keys(), key=lambda s: _source_rank(s, source_priority))
    accepted: list[BioSleepRow] = []
    covered: list[tuple[int, int]] = []
    for src in ranked:
        src_rows = sorted(by_src[src], key=lambda r: (r.start_ms, r.end_ms))
        new_spans: list[tuple[int, int]] = []
        for r in src_rows:
            pieces = _subtract_covered(r.start_ms, r.end_ms, covered)
            for ps, pe in pieces:
                if pe > ps:
                    accepted.append(BioSleepRow(start_ms=ps, end_ms=pe, source=r.source, stage=r.stage))
                    new_spans.append((ps, pe))
        if new_spans:
            covered = _merge_covered_spans(covered + new_spans)

    accepted.sort(key=lambda r: (r.start_ms, r.end_ms, r.source))
    return accepted



def resolve_activities_by_priority(
    rows: Sequence[BioActivityRow],
    priority: Sequence[str],
) -> list[BioActivityRow]:
    """Deduplicate overlapping recorded activity sessions across sources by ``priority``."""
    if not rows:
        return []
    by_src: dict[str, list[BioActivityRow]] = {}
    for r in rows:
        by_src.setdefault(r.source, []).append(r)

    ordered_sources = sorted(by_src.keys(), key=lambda s: _source_rank(s, priority))
    covered: list[tuple[int, int]] = []
    out: list[BioActivityRow] = []

    for src in ordered_sources:
        src_spans: list[tuple[int, int]] = []
        for r in sorted(by_src[src], key=lambda x: (x.start_ms, x.end_ms)):
            dur = max(1, r.end_ms - r.start_ms)
            unclaimed = _subtract_covered(r.start_ms, r.end_ms, covered)
            unclaimed_ms = sum(max(0, ue - us) for us, ue in unclaimed)
            if unclaimed_ms >= 0.5 * dur:
                out.append(r)
                src_spans.append((r.start_ms, max(r.start_ms + 1, r.end_ms)))
        if src_spans:
            covered = _merge_covered_spans(covered + src_spans)

    out.sort(key=lambda r: (r.start_ms, r.end_ms, r.activity_id))
    return out

def resample_steps_to_bins(
    steps_rows: Sequence[BioStepRow],
    bins: Sequence[tuple[int, int]],
) -> list[float]:
    """Pro-rate variable-length step intervals onto ordered ``(bin_start_ms, bin_end_ms)`` bins.

    Conserves total steps exactly across contiguous bins in ``O(N + M)`` time.
    """
    n_bins = len(bins)
    if n_bins == 0:
        return []
    totals = [0.0] * n_bins
    if not steps_rows:
        return totals

    ordered = sorted(steps_rows, key=lambda r: (r.start_ms, r.end_ms))
    b_idx = 0
    for r in ordered:
        if r.steps <= 0:
            continue
        s_ms = r.start_ms
        e_ms = r.end_ms
        while b_idx < n_bins and bins[b_idx][1] <= s_ms:
            b_idx += 1
        if b_idx >= n_bins:
            break

        dur = e_ms - s_ms
        if dur <= 0:
            if bins[b_idx][0] <= s_ms < bins[b_idx][1]:
                totals[b_idx] += float(r.steps)
            continue

        j = b_idx
        while j < n_bins and bins[j][0] < e_ms:
            ov_start = s_ms if s_ms > bins[j][0] else bins[j][0]
            ov_end = e_ms if e_ms < bins[j][1] else bins[j][1]
            if ov_end > ov_start:
                totals[j] += r.steps * ((ov_end - ov_start) / dur)
            j += 1
    return totals


def sum_steps_in_window(steps_rows: Sequence[BioStepRow], win_start_ms: int, win_end_ms: int) -> float:
    """Return exact pro-rated step count inside ``[win_start_ms, win_end_ms]``."""
    if not steps_rows or win_end_ms <= win_start_ms:
        return 0.0
    total = 0.0
    for r in steps_rows:
        if r.end_ms < win_start_ms or r.start_ms > win_end_ms:
            continue
        dur = r.end_ms - r.start_ms
        if dur <= 0:
            if win_start_ms <= r.start_ms < win_end_ms:
                total += float(r.steps)
        else:
            ov = min(r.end_ms, win_end_ms) - max(r.start_ms, win_start_ms)
            if ov > 0:
                total += r.steps * (ov / dur)
    return total


# =============================================================================
# Ingestion into SQLite (Google Fit, LibreView CGM, and Fenix 9 .FIT)
# =============================================================================

def parse_tz_window_cli_spec(spec: str) -> LibreViewTzWindow:
    """Parse a CLI ``--tz-window`` token of the form ``START..END=TIMEZONE``."""
    raw = spec.strip()
    if "=" not in raw or ".." not in raw:
        raise ValueError(
            f"Invalid --tz-window {spec!r}; expected 'START..END=TIMEZONE' "
            "(e.g., '2026-11-21 06:55..2026-11-30 11:45=America/Phoenix')."
        )
    span_part, tz_part = raw.rsplit("=", 1)
    start_s, end_s = span_part.split("..", 1)
    start_dt = parse_libreview_window_bound(start_s, is_end=False)
    end_dt = parse_libreview_window_bound(end_s, is_end=True)
    if end_dt < start_dt:
        raise ValueError(f"Invalid --tz-window {spec!r}: end timestamp precedes start timestamp.")
    tz_name, tz_obj, _lbl = resolve_timezone(tz_part.strip())
    return LibreViewTzWindow(start_naive=start_dt, end_naive=end_dt, tz=tz_obj, tz_name=tz_name)


def _resolve_libreview_tz_windows(
    cfg: CairnConfig,
    extra_tz_windows: Sequence[LibreViewTzWindow] | None = None,
    use_timeline_tz: bool | None = None,
) -> tuple[list[LibreViewTzWindow], str | None]:
    """Assemble LibreView travel timezone windows in precedence order:
    1. CLI ``--tz-window`` overrides
    2. Active ``trip.yml`` / config ``biometrics.libreview.timezone_windows``
    3. Gitignored ``shared/timezone_windows.yml`` (for pre-Timeline trips)
    4. Auto-inferred travel spans from ``shared/Timeline.json`` (snappable to CSV flips)
    """
    resolved: list[LibreViewTzWindow] = []
    counts: list[str] = []

    cli_list = list(extra_tz_windows or ())
    if cli_list:
        resolved.extend(cli_list)
        counts.append(f"{len(cli_list)} CLI")

    cfg_list = [
        LibreViewTzWindow(
            start_naive=parse_libreview_window_bound(w.start, is_end=False),
            end_naive=parse_libreview_window_bound(w.end, is_end=True),
            tz=w.tz,
            tz_name=w.timezone_name,
            snappable=False,
            source="config",
        )
        for w in cfg.biometrics.libreview_timezone_windows
    ]
    if cfg_list:
        resolved.extend(cfg_list)
        counts.append(f"{len(cfg_list)} config/trip")

    shared_list = load_shared_timezone_windows(cfg.paths.shared_timezone_windows)
    if shared_list:
        resolved.extend(shared_list)
        counts.append(f"{len(shared_list)} shared_yml")

    allow_tl = cfg.biometrics.libreview_use_timeline_tz if use_timeline_tz is None else use_timeline_tz
    if allow_tl:
        tl_path = cfg.paths.timeline_json or cfg.paths.shared_timeline_json
        tl_list = extract_timeline_tz_windows(tl_path, cfg.biometrics.libreview_home_tz)
        if tl_list:
            resolved.extend(tl_list)
            counts.append(f"{len(tl_list)} Timeline.json")

    return resolved, (", ".join(counts) if counts else None)


def ingest_biometrics_file_to_db(
    cfg: CairnConfig,
    source_path: Path,
    force: bool = False,
    dry_run: bool = False,
    tz_windows: Sequence[LibreViewTzWindow] | None = None,
    use_timeline_tz: bool | None = None,
) -> BiometricsIngestResult:
    """Ingest one biometric export (Google Fit ``.zip``, LibreView ``.csv``, or Fenix ``.fit``/``.zip``)."""
    if not source_path.is_file():
        raise FileNotFoundError(f"Biometrics source file not found: {source_path.resolve()}")

    db_path = cfg.paths.telemetry_db
    sha256 = compute_file_sha256(source_path)

    if not force and db_path.is_file():
        with TelemetryDB(db_path, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
            prev = db.is_ingested(sha256)
            if prev is not None:
                return BiometricsIngestResult(
                    source_path=source_path,
                    target_db=db_path,
                    adapter=prev.adapter,
                    step_rows_new=0,
                    step_rows_total=prev.row_count,
                    sample_rows_new=0,
                    sample_rows_total=0,
                    sleep_rows_new=0,
                    sleep_rows_total=0,
                    sources=(),
                    first_timestamp=utc_ms_to_iso(prev.min_ts_ms, omit_zero_ms=True) if prev.min_ts_ms is not None else None,
                    last_timestamp=utc_ms_to_iso(prev.max_ts_ms, omit_zero_ms=True) if prev.max_ts_ms is not None else None,
                    dry_run=dry_run,
                    skipped_by_hash=True,
                )

    garmin_parsed: GarminFitParseResult | None = None
    tz_win_summary: str | None = None
    if is_google_fit_takeout_zip(source_path):
        parsed = parse_google_fit_takeout_zip(
            source_path,
            drop_zero_steps=cfg.biometrics.google_fit_drop_zero_steps,
            include_hr=cfg.biometrics.google_fit_include_hr,
            include_sleep=cfg.biometrics.google_fit_include_sleep,
        )
        adapter_name = "google_fit_takeout"
    elif is_garmin_fit_file(source_path):
        garmin_parsed = parse_garmin_fit_file(source_path)
        parsed = garmin_parsed
        adapter_name = "garmin_fit"
    elif is_garmin_fit_zip(source_path):
        garmin_parsed = parse_garmin_fit_zip(source_path)
        parsed = garmin_parsed
        adapter_name = "garmin_fit_zip"
    elif is_libreview_glucose_csv(source_path):
        eff_windows, tz_win_summary = _resolve_libreview_tz_windows(
            cfg, extra_tz_windows=tz_windows, use_timeline_tz=use_timeline_tz
        )
        parsed = parse_libreview_csv(
            source_path,
            home_tz=cfg.biometrics.libreview_home_tz,
            timezone_windows=eff_windows,
            include_scans=cfg.biometrics.libreview_include_scans,
            source_id=cfg.biometrics.libreview_source_id,
        )
        adapter_name = "libreview_csv"
    else:
        raise ValueError(
            f"Unsupported biometrics file {source_path.name} "
            "(expected a Google Fit Takeout .zip, Abbott LibreView glucose .csv, or Garmin Fenix .fit/.zip file)."
        )

    first_iso = utc_ms_to_iso(parsed.min_ts_ms, omit_zero_ms=True) if parsed.min_ts_ms is not None else None
    last_iso = utc_ms_to_iso(parsed.max_ts_ms, omit_zero_ms=True) if parsed.max_ts_ms is not None else None
    src_ids = tuple(d.device_id for d in parsed.devices)

    act_rows = garmin_parsed.activities if garmin_parsed is not None else ()
    actrec_rows = garmin_parsed.activity_records if garmin_parsed is not None else ()
    daily_rows = garmin_parsed.daily if garmin_parsed is not None else ()

    if dry_run:
        return BiometricsIngestResult(
            source_path=source_path,
            target_db=db_path,
            adapter=adapter_name,
            step_rows_new=len(parsed.steps),
            step_rows_total=len(parsed.steps),
            sample_rows_new=len(parsed.samples),
            sample_rows_total=len(parsed.samples),
            sleep_rows_new=len(parsed.sleep),
            sleep_rows_total=len(parsed.sleep),
            sources=src_ids,
            first_timestamp=first_iso,
            last_timestamp=last_iso,
            dry_run=True,
            skipped_by_hash=False,
            activity_rows_total=len(act_rows),
            activity_record_rows_total=len(actrec_rows),
            daily_rows_total=len(daily_rows),
            tz_windows_summary=tz_win_summary,
        )

    with TelemetryDB(db_path, journal_mode=cfg.telemetry_db.journal_mode, create=True) as db:
        for dev in parsed.devices:
            db.register_device(dev)
        st_new, _st_dup, st_tot = db.upsert_bio_steps(parsed.steps)
        sa_new, _sa_dup, sa_tot = db.upsert_bio_samples(parsed.samples)
        sl_new, _sl_dup, sl_tot = db.upsert_bio_sleep(parsed.sleep)
        act_tot = db.upsert_bio_activities(act_rows) if act_rows else 0
        rec_tot = db.upsert_bio_activity_records(actrec_rows) if actrec_rows else 0
        day_tot = db.upsert_bio_daily(daily_rows) if daily_rows else 0
        db.record_ingest(
            IngestLogRecord(
                file_sha256=sha256,
                filename=source_path.name,
                adapter=adapter_name,
                ingested_ts_ms=dt_to_utc_ms(datetime.now(timezone.utc)),
                row_count=len(parsed.steps) + len(parsed.samples) + len(parsed.sleep) + act_tot + rec_tot + day_tot,
                min_ts_ms=parsed.min_ts_ms,
                max_ts_ms=parsed.max_ts_ms,
            )
        )

    return BiometricsIngestResult(
        source_path=source_path,
        target_db=db_path,
        adapter=adapter_name,
        step_rows_new=st_new,
        step_rows_total=st_tot,
        sample_rows_new=sa_new,
        sample_rows_total=sa_tot,
        sleep_rows_new=sl_new,
        sleep_rows_total=sl_tot,
        sources=src_ids,
        first_timestamp=first_iso,
        last_timestamp=last_iso,
        dry_run=False,
        skipped_by_hash=False,
        activity_rows_total=act_tot,
        activity_record_rows_total=rec_tot,
        daily_rows_total=day_tot,
        tz_windows_summary=tz_win_summary,
    )


def ingest_biometrics_sources(
    cfg: CairnConfig,
    source_paths: list[Path] | None = None,
    force: bool = False,
    dry_run: bool = False,
    tz_windows: Sequence[LibreViewTzWindow] | None = None,
    use_timeline_tz: bool | None = None,
) -> list[BiometricsIngestResult]:
    """Ingest explicit ``--source`` files or auto-discovered Google Fit, LibreView CGM, and Garmin exports."""
    results: list[BiometricsIngestResult] = []
    if source_paths:
        for sp in source_paths:
            results.append(
                ingest_biometrics_file_to_db(
                    cfg, sp, force=force, dry_run=dry_run, tz_windows=tz_windows, use_timeline_tz=use_timeline_tz
                )
            )
        return results

    seen: set[Path] = set()
    slice_names = {STEPS_SLICE_FILENAME, SAMPLES_SLICE_FILENAME, SLEEP_SLICE_FILENAME}
    search_dirs = [cfg.paths.shared_biometrics_dir]
    if cfg.paths.biometrics_dir != cfg.paths.shared_biometrics_dir:
        search_dirs.append(cfg.paths.biometrics_dir)

    for s_dir in search_dirs:
        if not s_dir.is_dir():
            continue
        for zp in sorted(s_dir.glob("*.zip")):
            if zp.resolve() in seen:
                continue
            if is_google_fit_takeout_zip(zp) or is_garmin_fit_zip(zp):
                seen.add(zp.resolve())
                results.append(
                    ingest_biometrics_file_to_db(cfg, zp, force=force, dry_run=dry_run, tz_windows=tz_windows)
                )
        for fp in sorted(
            list(s_dir.glob("*.fit"))
            + (list((s_dir / "garmin").rglob("*.fit")) if (s_dir / "garmin").is_dir() else [])
        ):
            if fp.resolve() in seen:
                continue
            if is_garmin_fit_file(fp):
                seen.add(fp.resolve())
                results.append(
                    ingest_biometrics_file_to_db(cfg, fp, force=force, dry_run=dry_run, tz_windows=tz_windows)
                )
        for cp in sorted(
            list(s_dir.glob("*.csv"))
            + (list((s_dir / "libreview").rglob("*.csv")) if (s_dir / "libreview").is_dir() else [])
        ):
            if cp.name in slice_names or cp.resolve() in seen:
                continue
            if is_libreview_glucose_csv(cp):
                seen.add(cp.resolve())
                results.append(
                    ingest_biometrics_file_to_db(
                        cfg, cp, force=force, dry_run=dry_run, tz_windows=tz_windows, use_timeline_tz=use_timeline_tz
                    )
                )
    return results


def export_garmin_gpx_for_trip(
    cfg: CairnConfig,
    source_paths: list[Path] | None = None,
    dry_run: bool = False,
) -> list[Path]:
    """Export GPS + barometric tracks from Garmin ``.fit``/``.zip`` files into ``cfg.paths.gpx_dir``."""
    candidates: list[Path] = []
    if source_paths:
        candidates = list(source_paths)
    else:
        for s_dir in (cfg.paths.biometrics_dir, cfg.paths.shared_biometrics_dir):
            if not s_dir.is_dir():
                continue
            for fp in sorted(list(s_dir.glob("*.fit")) + list((s_dir / "garmin").rglob("*.fit") if (s_dir / "garmin").is_dir() else [])):
                if is_garmin_fit_file(fp):
                    candidates.append(fp)
            for zp in sorted(s_dir.glob("*.zip")):
                if is_garmin_fit_zip(zp):
                    candidates.append(zp)

    exported: list[Path] = []
    seen: set[Path] = set()
    for src in candidates:
        res_p = src.resolve()
        if res_p in seen:
            continue
        seen.add(res_p)
        if is_garmin_fit_file(src):
            parsed = parse_garmin_fit_file(src)
        elif is_garmin_fit_zip(src):
            parsed = parse_garmin_fit_zip(src)
        else:
            continue
        out_p = export_garmin_track_to_gpx(parsed, cfg.paths.gpx_dir, cfg.trip.tz, dry_run=dry_run)
        if out_p is not None:
            exported.append(out_p)
    return exported


# =============================================================================
# GPX-Coupled Trail Biometrics Analysis
# =============================================================================

def _extract_track_points_ms(track: dict[str, Any]) -> list[tuple[int, float, float, float | None]]:
    """Normalize trackpoints from either ``load_gpx_file`` or ``parse_gpx_track`` to ``(ts_ms, lat, lon, ele_m)``."""
    pts_out: list[tuple[int, float, float, float | None]] = []
    for p in track.get("points") or []:
        ts_val = p.get("ts")
        if ts_val is not None:
            ts_ms = int(round(float(ts_val) * 1000.0))
        elif p.get("time_utc") is not None:
            ts_ms = dt_to_utc_ms(p["time_utc"])
        else:
            continue
        lat = p.get("lat")
        lon = p.get("lon")
        if lat is None or lon is None:
            continue
        ele_ft = p.get("smooth_ele_ft")
        if ele_ft is None:
            ele_ft = p.get("ele_ft")
        ele_m = (float(ele_ft) / FT_PER_M) if ele_ft is not None else None
        pts_out.append((ts_ms, float(lat), float(lon), ele_m))
    pts_out.sort(key=lambda x: x[0])
    return pts_out


def _compute_gpx_bin_kinematics(
    pts: Sequence[tuple[int, float, float, float | None]],
    bins: Sequence[tuple[int, int]],
) -> list[tuple[float, float, float]]:
    """Pro-rate GPX ``(dist_2d_m, dist_3d_m, net_ele_m)`` across overlapping rolling bins."""
    n = len(bins)
    res_2d = [0.0] * n
    res_3d = [0.0] * n
    res_dz = [0.0] * n
    if len(pts) < 2 or n == 0:
        return [(0.0, 0.0, 0.0)] * n

    b_idx = 0
    for (t0, lat0, lon0, z0), (t1, lat1, lon1, z1) in zip(pts, pts[1:]):
        seg_dur = t1 - t0
        if seg_dur <= 0:
            continue
        while b_idx < n and bins[b_idx][1] <= t0:
            b_idx += 1
        if b_idx >= n:
            break
        if t1 <= bins[b_idx][0]:
            continue
        d2 = haversine_m(lat0, lon0, lat1, lon1)
        dz = (z1 - z0) if (z0 is not None and z1 is not None) else 0.0
        d3 = math.hypot(d2, dz)
        j = b_idx
        while j < n and bins[j][0] < t1:
            ov = min(t1, bins[j][1]) - max(t0, bins[j][0])
            if ov > 0:
                frac = ov / seg_dur
                res_2d[j] += d2 * frac
                res_3d[j] += d3 * frac
                res_dz[j] += dz * frac
            j += 1

    return list(zip(res_2d, res_3d, res_dz))


def _grade_band_for_pct(grade_pct: float) -> tuple[str, str]:
    """Map a terrain grade percentage to its ``(band_key, band_label)``."""
    for key, label, lo, hi in GRADE_BANDS:
        if lo <= grade_pct < hi:
            return key, label
    return GRADE_BANDS[-1][0], GRADE_BANDS[-1][1]


def analyze_trip_biometrics(
    cfg: CairnConfig,
    gpx_tracks: list[dict[str, Any]] | None = None,
) -> TripBiometricsReport | None:
    """Analyze biometrics telemetry across a trip's GPX tracks.

    Returns ``None`` silently if biometrics are disabled, no store exists,
    no GPX tracks are available, or no biometric records fall in the trip span.
    """
    if not cfg.biometrics.enabled:
        return None

    store = resolve_biometrics_store(cfg)
    if store is None:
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

    trip_tz = cfg.trip.tz
    first_day_start = datetime.combine(trip_start.date(), datetime.min.time(), tzinfo=trip_tz) - timedelta(hours=12)
    last_day_end = datetime.combine(trip_end.date() + timedelta(days=1), datetime.min.time(), tzinfo=trip_tz) + timedelta(hours=6)

    raw_steps, raw_samples, raw_sleep, raw_activities = _load_biometrics_window(
        cfg,
        store,
        start_ms=dt_to_utc_ms(first_day_start),
        end_ms=dt_to_utc_ms(last_day_end),
    )

    prio = cfg.biometrics.source_priority
    steps_res = resolve_steps_by_priority(raw_steps, prio)
    samples_res = resolve_samples_by_priority(raw_samples, prio)
    sleep_res = resolve_sleep_by_priority(raw_sleep, prio)
    acts_res = resolve_activities_by_priority(raw_activities, prio)

    hr_res = [s for s in samples_res if s.metric == "hr_bpm"]
    glucose_res = [s for s in samples_res if s.metric == "glucose_mg_dl"]

    cal_start_ms = dt_to_utc_ms(datetime.combine(trip_start.date(), datetime.min.time(), tzinfo=trip_tz))
    cal_end_ms = dt_to_utc_ms(datetime.combine(trip_end.date() + timedelta(days=1), datetime.min.time(), tzinfo=trip_tz))
    in_trip_steps = [r for r in steps_res if r.end_ms >= cal_start_ms and r.start_ms <= cal_end_ms]
    in_trip_hr = [r for r in hr_res if cal_start_ms <= r.ts_ms <= cal_end_ms]
    in_trip_glucose = [r for r in glucose_res if cal_start_ms <= r.ts_ms <= cal_end_ms]
    in_trip_acts = [r for r in acts_res if r.end_ms >= cal_start_ms and r.start_ms <= cal_end_ms]
    if not in_trip_steps and not in_trip_hr and not in_trip_glucose and not in_trip_acts:
        return None

    b_cfg = cfg.biometrics
    active_win_ms = int(round(b_cfg.active_window_min * 60_000))
    rough_win_ms = int(round(b_cfg.roughness_window_min * 60_000))

    day_results: list[DayBiometrics] = []
    all_sources_used: set[str] = set()
    total_trip_steps = 0
    total_trail_steps = 0
    total_off_trail_steps = 0

    for day_idx, trk in enumerate(tracks, start=1):
        d_start: datetime = trk["start_local"]
        d_end: datetime = trk["end_local"]
        d_str: str = trk["date_local"]
        t_start_ms = dt_to_utc_ms(d_start)
        t_end_ms = dt_to_utc_ms(d_end)

        day_cal_start = datetime.combine(d_start.date(), datetime.min.time(), tzinfo=trip_tz)
        day_cal_end = day_cal_start + timedelta(days=1)
        d_cal_s_ms = dt_to_utc_ms(day_cal_start)
        d_cal_e_ms = dt_to_utc_ms(day_cal_end)

        day_steps_rows = [r for r in steps_res if r.end_ms >= d_cal_s_ms and r.start_ms <= d_cal_e_ms]
        day_srcs = sorted({r.source for r in day_steps_rows})
        all_sources_used.update(day_srcs)
        primary_src = sorted(day_srcs, key=lambda s: _source_rank(s, prio))[0] if day_srcs else None

        day_tot = int(round(sum_steps_in_window(day_steps_rows, d_cal_s_ms, d_cal_e_ms)))
        trail_tot = int(round(sum_steps_in_window(day_steps_rows, t_start_ms, t_end_ms)))
        off_tot = max(0, day_tot - trail_tot)

        total_trip_steps += day_tot
        total_trail_steps += trail_tot
        total_off_trail_steps += off_tot

        gpx_dur_min = max(0.0, (t_end_ms - t_start_ms) / 60_000.0)
        pts = _extract_track_points_ms(trk)
        active_bins: list[tuple[int, int]] = []
        cur = t_start_ms
        while cur < t_end_ms:
            nxt = min(t_end_ms, cur + active_win_ms)
            if nxt > cur:
                active_bins.append((cur, nxt))
            cur = nxt

        bin_steps = resample_steps_to_bins(day_steps_rows, active_bins)
        bin_kin = _compute_gpx_bin_kinematics(pts, active_bins)

        active_min = 0.0
        rest_min = 0.0
        active_steps_sum = 0.0
        peak_cadence = 0.0
        vehicle_min = 0.0

        for (bs, be), st_val, (d2_m, _d3_m, _dz_m) in zip(active_bins, bin_steps, bin_kin):
            dur_m = (be - bs) / 60_000.0
            if dur_m <= 0:
                continue
            cad = st_val / dur_m
            if cad > peak_cadence:
                peak_cadence = cad
            dist_mi = m_to_mi(d2_m)
            spd_mph = (dist_mi / (dur_m / 60.0)) if dur_m > 0 else 0.0
            spm_dist = (st_val / dist_mi) if dist_mi >= 0.05 else 9999.0
            if spd_mph >= b_cfg.vehicle_min_speed_mph and spm_dist <= b_cfg.vehicle_max_steps_per_mile:
                vehicle_min += dur_m
                rest_min += dur_m
            elif cad >= b_cfg.active_min_cadence_spm:
                active_min += dur_m
                active_steps_sum += st_val
            else:
                rest_min += dur_m

        avg_act_cad = (active_steps_sum / active_min) if active_min > 0.5 else None
        rest_pct = (rest_min / gpx_dur_min) if gpx_dur_min > 0 else None

        gpx_3d_m = sum(k[1] for k in bin_kin)
        eff_stride_m = (gpx_3d_m / trail_tot) if (trail_tot >= 50 and gpx_3d_m > 10.0) else None
        eff_stride_ft = (eff_stride_m * FT_PER_M) if eff_stride_m is not None else None

        rough_bins: list[tuple[int, int]] = []
        cur = t_start_ms
        while cur < t_end_ms:
            nxt = min(t_end_ms, cur + rough_win_ms)
            if nxt > cur:
                rough_bins.append((cur, nxt))
            cur = nxt
        r_steps = resample_steps_to_bins(day_steps_rows, rough_bins)
        r_kin = _compute_gpx_bin_kinematics(pts, rough_bins)

        band_accum: dict[str, list[float]] = {}
        for (bs, be), st_val, (d2_m, d3_m, dz_m) in zip(rough_bins, r_steps, r_kin):
            dur_m = (be - bs) / 60_000.0
            if dur_m < 0.5:
                continue
            cad = st_val / dur_m
            if cad < b_cfg.active_min_cadence_spm or d2_m < 15.0 or st_val < 20.0:
                continue
            dist_mi = m_to_mi(d2_m)
            spd_mph = dist_mi / (dur_m / 60.0)
            if spd_mph >= b_cfg.vehicle_min_speed_mph and (st_val / dist_mi) <= b_cfg.vehicle_max_steps_per_mile:
                continue
            grade_pct = max(-100.0, min(100.0, (dz_m / d2_m) * 100.0))
            b_key, _b_lbl = _grade_band_for_pct(grade_pct)
            acc = band_accum.setdefault(b_key, [0.0, 0.0, 0.0, 0.0])
            acc[0] += 1.0
            acc[1] += d3_m
            acc[2] += st_val
            acc[3] += dur_m

        grade_bands: list[GradeBandStride] = []
        for b_key, b_lbl, _lo, _hi in GRADE_BANDS:
            acc = band_accum.get(b_key)
            if not acc or acc[2] <= 0:
                continue
            s_m = acc[1] / acc[2]
            grade_bands.append(
                GradeBandStride(
                    band_key=b_key,
                    band_label=b_lbl,
                    window_count=int(acc[0]),
                    distance_3d_m=acc[1],
                    steps=acc[2],
                    active_min=acc[3],
                    effective_stride_m=s_m,
                    effective_stride_ft=s_m * FT_PER_M,
                    avg_cadence_spm=acc[2] / acc[3] if acc[3] > 0 else None,
                )
            )

        day_hr = [h.value for h in hr_res if t_start_ms <= h.ts_ms <= t_end_ms]
        hr_avg = statistics.fmean(day_hr) if day_hr else None
        hr_max = max(day_hr) if day_hr else None

        day_gluc_rows = [g for g in glucose_res if d_cal_s_ms <= g.ts_ms < d_cal_e_ms]
        day_gluc_vals = [g.value for g in day_gluc_rows]
        trail_gluc_vals = [g.value for g in day_gluc_rows if t_start_ms <= g.ts_ms <= t_end_ms]
        if day_gluc_rows:
            gluc_srcs = {g.source for g in day_gluc_rows}
            all_sources_used.update(gluc_srcs)
            day_srcs = sorted(set(day_srcs) | gluc_srcs)
            if primary_src is None:
                primary_src = sorted(day_srcs, key=lambda s: _source_rank(s, prio))[0]
        gluc_avg = statistics.fmean(day_gluc_vals) if day_gluc_vals else None
        gluc_min = min(day_gluc_vals) if day_gluc_vals else None
        gluc_max = max(day_gluc_vals) if day_gluc_vals else None
        gluc_tir = (
            sum(1 for v in day_gluc_vals if 70.0 <= v <= 180.0) / len(day_gluc_vals)
            if day_gluc_vals
            else None
        )
        gluc_trail_avg = statistics.fmean(trail_gluc_vals) if trail_gluc_vals else None
        gluc_over_350 = sum(1 for v in day_gluc_vals if v > 350.0)

        sl_win_s = dt_to_utc_ms(day_cal_start - timedelta(hours=6))
        sl_win_e = dt_to_utc_ms(day_cal_start + timedelta(hours=12))
        sleep_min_tot = 0.0
        for sl in sleep_res:
            if sl.stage == "awake":
                continue
            ov = min(sl.end_ms, sl_win_e) - max(sl.start_ms, sl_win_s)
            if ov > 0:
                sleep_min_tot += ov / 60_000.0

        day_results.append(
            DayBiometrics(
                day_num=day_idx,
                date_str=d_str,
                route_title=trk["route_title"],
                start_local=d_start,
                end_local=d_end,
                primary_source=primary_src,
                sources_used=tuple(day_srcs),
                day_total_steps=day_tot,
                trail_steps=trail_tot,
                off_trail_steps=off_tot,
                gpx_duration_min=gpx_dur_min,
                step_active_min=active_min,
                step_rest_min=rest_min,
                step_rest_pct=rest_pct,
                avg_active_cadence_spm=avg_act_cad,
                peak_cadence_spm=peak_cadence if peak_cadence > 0 else None,
                gpx_3d_distance_m=gpx_3d_m,
                effective_stride_m=eff_stride_m,
                effective_stride_ft=eff_stride_ft,
                vehicle_flagged_min=vehicle_min,
                hr_sample_count=len(day_hr),
                hr_avg_bpm=hr_avg,
                hr_max_bpm=hr_max,
                sleep_total_min=sleep_min_tot if sleep_min_tot > 0 else None,
                glucose_sample_count=len(day_gluc_vals),
                glucose_avg_mg_dl=gluc_avg,
                glucose_min_mg_dl=gluc_min,
                glucose_max_mg_dl=gluc_max,
                glucose_tir_pct=gluc_tir,
                glucose_trail_avg_mg_dl=gluc_trail_avg,
                glucose_over_350_count=gluc_over_350,
                grade_bands=tuple(grade_bands),
            )
        )

    h_start = trip_start.replace(minute=0, second=0, microsecond=0)
    h_end = trip_end.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    hour_bins: list[tuple[int, int]] = []
    hour_dts: list[datetime] = []
    cur_h = h_start
    while cur_h < h_end:
        nxt_h = cur_h + timedelta(hours=1)
        hour_dts.append(cur_h)
        hour_bins.append((dt_to_utc_ms(cur_h), dt_to_utc_ms(nxt_h)))
        cur_h = nxt_h

    hour_steps = resample_steps_to_bins(steps_res, hour_bins)
    track_spans = [(dt_to_utc_ms(t["start_local"]), dt_to_utc_ms(t["end_local"])) for t in tracks]

    hourly_rows: list[HourlyBiometricsRow] = []
    for h_dt, (hs, he), h_st in zip(hour_dts, hour_bins, hour_steps):
        is_trail = any(min(he, te) > max(hs, ts) for ts, te in track_spans)
        h_hr = [r.value for r in hr_res if hs <= r.ts_ms < he]
        h_gluc = [r.value for r in glucose_res if hs <= r.ts_ms < he]
        h_srcs = [r.source for r in steps_res if r.end_ms > hs and r.start_ms < he]
        h_src = sorted(set(h_srcs), key=lambda s: _source_rank(s, prio))[0] if h_srcs else None
        st_int = int(round(h_st))
        hourly_rows.append(
            HourlyBiometricsRow(
                hour_local=h_dt,
                phase="trail" if is_trail else "camp",
                steps=st_int,
                cadence_spm=st_int / 60.0,
                hr_avg_bpm=statistics.fmean(h_hr) if h_hr else None,
                hr_max_bpm=max(h_hr) if h_hr else None,
                source=h_src,
                glucose_avg_mg_dl=statistics.fmean(h_gluc) if h_gluc else None,
                glucose_min_mg_dl=min(h_gluc) if h_gluc else None,
                glucose_max_mg_dl=max(h_gluc) if h_gluc else None,
            )
        )

    trip_name = cfg.trip_root.name if cfg.trip_root else cfg.paths.gpx_dir.parent.name
    return TripBiometricsReport(
        trip_name=trip_name,
        tz_label=cfg.trip.tz_label,
        store=store,
        trip_start=trip_start,
        trip_end=trip_end,
        sources_used=tuple(sorted(all_sources_used, key=lambda s: _source_rank(s, prio))),
        total_trip_steps=total_trip_steps,
        total_trail_steps=total_trail_steps,
        total_off_trail_steps=total_off_trail_steps,
        days=tuple(day_results),
        hourly_rows=tuple(hourly_rows),
        resolved_steps=tuple(in_trip_steps),
        resolved_hr=tuple(in_trip_hr),
        resolved_sleep=tuple(sleep_res),
        resolved_glucose=tuple(in_trip_glucose),
        resolved_activities=tuple(in_trip_acts),
    )


# =============================================================================
# NAS Archive Slice & On-Demand Wide Fenix-Native CSV Export
# =============================================================================

def archive_biometrics_slice(
    cfg: CairnConfig,
    report: TripBiometricsReport,
    dry_run: bool = False,
) -> list[tuple[Path, int]]:
    """Write human-readable UTC CSV slices into ``trips/<slug>/biometrics/`` for NAS archival."""
    buf = timedelta(days=cfg.biometrics.archive_buffer_days)
    win_start_ms = dt_to_utc_ms(report.trip_start - buf)
    win_end_ms = dt_to_utc_ms(report.trip_end + buf)

    raw_steps, raw_samples, raw_sleep, raw_activities = _load_biometrics_window(
        cfg,
        report.store,
        start_ms=win_start_ms,
        end_ms=win_end_ms,
    )

    dst_dir = cfg.paths.biometrics_dir
    written: list[tuple[Path, int]] = []

    if raw_steps:
        p_steps = dst_dir / STEPS_SLICE_FILENAME
        if not dry_run:
            dst_dir.mkdir(parents=True, exist_ok=True)
            with p_steps.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(STEPS_SLICE_HEADER + "\n")
                for r in raw_steps:
                    dur_s = (r.end_ms - r.start_ms) / 1000.0
                    fh.write(
                        f"{utc_ms_to_iso(r.start_ms)},{utc_ms_to_iso(r.end_ms)},{dur_s:.3f},{r.steps},{r.source}\n"
                    )
        written.append((p_steps, len(raw_steps)))

    if raw_samples:
        p_samples = dst_dir / SAMPLES_SLICE_FILENAME
        if not dry_run:
            dst_dir.mkdir(parents=True, exist_ok=True)
            with p_samples.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(SAMPLES_SLICE_HEADER + "\n")
                for r in raw_samples:
                    q_s = "" if r.quality is None else str(r.quality)
                    fh.write(f"{utc_ms_to_iso(r.ts_ms)},{r.metric},{r.value:.3f},{q_s},{r.source}\n")
        written.append((p_samples, len(raw_samples)))

    if raw_sleep:
        p_sleep = dst_dir / SLEEP_SLICE_FILENAME
        if not dry_run:
            dst_dir.mkdir(parents=True, exist_ok=True)
            with p_sleep.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(SLEEP_SLICE_HEADER + "\n")
                for r in raw_sleep:
                    dur_m = (r.end_ms - r.start_ms) / 60_000.0
                    fh.write(
                        f"{utc_ms_to_iso(r.start_ms)},{utc_ms_to_iso(r.end_ms)},{dur_m:.2f},{r.stage},{r.source}\n"
                    )
        written.append((p_sleep, len(raw_sleep)))

    if raw_activities:
        p_acts = dst_dir / ACTIVITIES_SLICE_FILENAME
        if not dry_run:
            dst_dir.mkdir(parents=True, exist_ok=True)
            with p_acts.open("w", encoding="utf-8", newline="\n") as fh:
                w = csv.writer(fh, lineterminator="\n")
                w.writerow(ACTIVITIES_SLICE_HEADER.split(","))
                for r in raw_activities:
                    w.writerow([
                        r.activity_id,
                        utc_ms_to_iso(r.start_ms),
                        utc_ms_to_iso(r.end_ms),
                        r.sport,
                        r.sub_sport or "",
                        f"{r.pack_weight_kg:.3f}" if r.pack_weight_kg is not None else "",
                        str(r.active_kcal) if r.active_kcal is not None else "",
                        f"{r.avg_hr_bpm:.1f}" if r.avg_hr_bpm is not None else "",
                        str(r.max_hr_bpm) if r.max_hr_bpm is not None else "",
                        f"{r.avg_cadence_spm:.1f}" if r.avg_cadence_spm is not None else "",
                        f"{r.ascent_m:.1f}" if r.ascent_m is not None else "",
                        f"{r.descent_m:.1f}" if r.descent_m is not None else "",
                        r.gpx_exported or "",
                        r.source,
                    ])
        written.append((p_acts, len(raw_activities)))

    return written


def _parse_freq_ms(freq: str) -> int:
    """Parse frequency token (``1min``, ``5min``, ``15min``, ``1h``) into milliseconds."""
    tok = freq.strip().lower()
    if tok.endswith("min"):
        return max(1, int(tok[:-3])) * 60_000
    if tok.endswith("m"):
        return max(1, int(tok[:-1])) * 60_000
    if tok.endswith("h"):
        return max(1, int(tok[:-1])) * 3_600_000
    if tok.endswith("s"):
        return max(1, int(tok[:-1])) * 1_000
    raise ValueError(f"Unsupported --freq value {freq!r}; use e.g. 1min, 5min, 15min, or 1h.")


def export_wide_trip_csv(
    cfg: CairnConfig,
    report: TripBiometricsReport,
    out_csv: Path,
    freq: str = "1min",
    include_weather: bool = False,
    dry_run: bool = False,
) -> int:
    """Export an aligned Fenix-9-schema wide CSV across the trip span (blank for missing streams)."""
    step_ms = _parse_freq_ms(freq)
    start_ms = (dt_to_utc_ms(report.trip_start) // step_ms) * step_ms
    end_ms = ((dt_to_utc_ms(report.trip_end) + step_ms - 1) // step_ms) * step_ms

    bins: list[tuple[int, int]] = []
    cur = start_ms
    while cur < end_ms:
        bins.append((cur, cur + step_ms))
        cur += step_ms

    if not bins:
        return 0

    bin_steps = resample_steps_to_bins(report.resolved_steps, bins)
    step_min = step_ms / 60_000.0

    _, raw_samples, _, _ = _load_biometrics_window(cfg, report.store, start_ms=start_ms, end_ms=end_ms)
    res_samples = resolve_samples_by_priority(raw_samples, cfg.biometrics.source_priority)
    sample_bins: dict[tuple[int, str], list[float]] = {}
    for s in res_samples:
        idx = (s.ts_ms - start_ms) // step_ms
        if 0 <= idx < len(bins):
            sample_bins.setdefault((idx, s.metric), []).append(s.value)

    sleep_by_bin: dict[int, str] = {}
    for sl in report.resolved_sleep:
        i0 = max(0, (sl.start_ms - start_ms) // step_ms)
        i1 = min(len(bins) - 1, (sl.end_ms - 1 - start_ms) // step_ms)
        for bi in range(i0, i1 + 1):
            sleep_by_bin[bi] = sl.stage

    wx_dev_ids: list[str] = []
    wx_by_bin: dict[tuple[int, str], tuple[float, float]] = {}
    if include_weather and cfg.paths.telemetry_db.is_file():
        with TelemetryDB(cfg.paths.telemetry_db, journal_mode=cfg.telemetry_db.journal_mode, create=False) as db:
            wx_grouped = db.query_weather_samples(start_ms=start_ms, end_ms=end_ms)
        wx_dev_ids = sorted(wx_grouped.keys())
        for did, wrows in wx_grouped.items():
            for wr in wrows:
                idx = (wr.ts_ms - start_ms) // step_ms
                if 0 <= idx < len(bins):
                    wx_by_bin[(idx, did)] = (wr.temp_f, wr.rh_pct)

    header = list(WIDE_FENIX_COLUMNS)
    for did in wx_dev_ids:
        header.extend([f"temp_f_{did}", f"rh_pct_{did}"])

    primary_src = report.sources_used[0] if report.sources_used else ""
    if not dry_run:
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        with out_csv.open("w", encoding="utf-8", newline="\n") as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            for idx, (bs, _be) in enumerate(bins):
                st_val = bin_steps[idx]
                cad = st_val / step_min if step_min > 0 else 0.0

                def _m(name: str) -> str:
                    """Format the mean of binned sample values for ``name``."""
                    vals = sample_bins.get((idx, name))
                    return f"{statistics.fmean(vals):.2f}" if vals else ""

                row = [
                    utc_ms_to_iso(bs, omit_zero_ms=True),
                    f"{st_val:.2f}",
                    f"{cad:.2f}",
                    _m("hr_bpm"),
                    _m("stress"),
                    _m("body_battery"),
                    _m("resp_brpm"),
                    _m("spo2_pct"),
                    _m("hrv_ms"),
                    _m("glucose_mg_dl"),
                    sleep_by_bin.get(idx, ""),
                    primary_src if st_val > 0 else "",
                ]
                for did in wx_dev_ids:
                    wp = wx_by_bin.get((idx, did))
                    if wp is not None:
                        row.extend([f"{wp[0]:.2f}", f"{wp[1]:.2f}"])
                    else:
                        row.extend(["", ""])
                writer.writerow(row)
    return len(bins)


# =============================================================================
# Markdown Formatters (manifest.md, trip_summary_input.md, biometrics_log.md)
# =============================================================================

def format_manifest_biometrics_section(
    report: TripBiometricsReport,
    day_num: int,
    date_str: str,
    units: list[dict[str, Any]] | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    """Build compact ``## Biometrics & Movement`` manifest lines and per-unit cues."""
    d_bio = report.day_by_date(date_str)
    if d_bio is None:
        return [], {}

    lines: list[str] = [
        "## Biometrics & Movement",
        (
            f"- **Day {day_num} Steps ({d_bio.primary_source or 'unknown'}):** "
            f"**{d_bio.day_total_steps:,}** total (**{d_bio.trail_steps:,}** on-trail / "
            f"**{d_bio.off_trail_steps:,}** camp & off-track)"
        ),
    ]

    rest_s = f"{d_bio.step_rest_pct * 100.0:.0f}%" if d_bio.step_rest_pct is not None else "n/a"
    cad_s = f"{d_bio.avg_active_cadence_spm:.0f} spm avg" if d_bio.avg_active_cadence_spm is not None else "n/a"
    stride_s = (
        f" | effective stride **{d_bio.effective_stride_ft:.2f} ft** ({d_bio.effective_stride_m:.2f} m/step)"
        if d_bio.effective_stride_ft is not None and d_bio.effective_stride_m is not None
        else ""
    )
    lines.append(
        f"- **Trail Pacing (Step-Corroborated):** **{d_bio.step_active_min:.0f}m** active / "
        f"**{d_bio.step_rest_min:.0f}m** rest ({rest_s}) | cadence **{cad_s}**{stride_s}"
    )

    if d_bio.vehicle_flagged_min >= 2.0:
        lines.append(
            f"- **Vehicle / Conveyance Flag:** ~{d_bio.vehicle_flagged_min:.0f} min of high-speed low-step GPX movement detected."
        )
    if d_bio.hr_avg_bpm is not None and d_bio.hr_max_bpm is not None:
        lines.append(
            f"- **Heart Rate:** avg **{d_bio.hr_avg_bpm:.0f} bpm**, peak **{d_bio.hr_max_bpm:.0f} bpm** "
            f"(`n = {d_bio.hr_sample_count:,}`)"
        )
    if d_bio.sleep_total_min is not None:
        lines.append(f"- **Prior-Night Sleep:** **{d_bio.sleep_total_min / 60.0:.1f} hr**")
    if d_bio.glucose_sample_count > 0 and d_bio.glucose_avg_mg_dl is not None:
        trail_bit = (
            f" (trail avg **{d_bio.glucose_trail_avg_mg_dl:.0f}**)"
            if d_bio.glucose_trail_avg_mg_dl is not None
            else ""
        )
        tir_bit = f" | TIR 70–180 **{d_bio.glucose_tir_pct * 100.0:.0f}%**" if d_bio.glucose_tir_pct is not None else ""
        over_bit = f" | `>350`: {d_bio.glucose_over_350_count} pts" if d_bio.glucose_over_350_count > 0 else ""
        lines.append(
            f"- **Blood Glucose (CGM):** avg **{d_bio.glucose_avg_mg_dl:.0f} mg/dL**{trail_bit}, "
            f"range **{d_bio.glucose_min_mg_dl:.0f}–{d_bio.glucose_max_mg_dl:.0f} mg/dL**{tir_bit}{over_bit}"
        )

    unit_cues: dict[str, list[str]] = {}
    if units and report.resolved_steps:
        for u in units:
            t0 = u.get("time_start") or u.get("start_local")
            t1 = u.get("time_end") or u.get("end_local")
            if t0 is None or t1 is None:
                continue
            u_s_ms = dt_to_utc_ms(t0)
            u_e_ms = dt_to_utc_ms(t1)
            dur_m = (u_e_ms - u_s_ms) / 60_000.0
            if dur_m < 2.0:
                continue
            u_steps = int(round(sum_steps_in_window(report.resolved_steps, u_s_ms, u_e_ms)))
            if u_steps <= 0:
                continue
            cad = u_steps / dur_m
            mi_span = abs(float(u.get("mile_end", 0.0)) - float(u.get("mile_start", 0.0)))
            stride_bit = ""
            if mi_span >= 0.15 and u_steps >= 80:
                eff_ft = (mi_span * FT_PER_MI) / u_steps
                stride_bit = f", ~{eff_ft:.2f} ft/step"
            unit_cues.setdefault(u["unit_id"], []).append(
                f"{u_steps:,} steps ({cad:.0f} spm{stride_bit})"
            )

    return lines, unit_cues


def format_summary_input_biometrics_section(report: TripBiometricsReport) -> list[str]:
    """Build a compact trip biometrics table for ``output/_bundles/trip_summary_input.md``."""
    has_cgm = any(d.glucose_sample_count > 0 for d in report.days)
    lines: list[str] = [
        "## Biometrics & Movement Summary",
        (
            f"- **Totals ({report.store.scope} | {', '.join(report.sources_used)}):** "
            f"**{report.total_trip_steps:,}** steps (**{report.total_trail_steps:,}** on-trail / "
            f"**{report.total_off_trail_steps:,}** camp & off-track)"
        ),
    ]
    if has_cgm and report.resolved_glucose:
        g_vals = [g.value for g in report.resolved_glucose]
        g_tir = sum(1 for v in g_vals if 70.0 <= v <= 180.0) / len(g_vals) * 100.0
        lines.append(
            f"- **CGM Summary (`n = {len(g_vals):,}`):** mean **{statistics.fmean(g_vals):.0f} mg/dL**, "
            f"range **{min(g_vals):.0f}–{max(g_vals):.0f} mg/dL**, TIR 70–180 **{g_tir:.1f}%**"
        )
    lines.append("")
    if has_cgm:
        lines.extend([
            "| Day | Date | Total Steps | Trail Steps | Camp/Off | Active / Rest | Avg Cadence | Eff. Stride | CGM Avg (Range) |",
            "| :--- | :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: |",
        ])
    else:
        lines.extend([
            "| Day | Date | Total Steps | Trail Steps | Camp/Off | Active / Rest | Avg Cadence | Eff. Stride |",
            "| :--- | :--- | ---: | ---: | ---: | :---: | ---: | ---: |",
        ])
    for d in report.days:
        rest_s = f"{d.step_active_min:.0f}m / {d.step_rest_min:.0f}m"
        cad_s = f"{d.avg_active_cadence_spm:.0f} spm" if d.avg_active_cadence_spm is not None else "-"
        str_s = f"{d.effective_stride_ft:.2f} ft" if d.effective_stride_ft is not None else "-"
        if has_cgm:
            cgm_s = (
                f"{d.glucose_avg_mg_dl:.0f} ({d.glucose_min_mg_dl:.0f}–{d.glucose_max_mg_dl:.0f})"
                if d.glucose_avg_mg_dl is not None
                else "-"
            )
            lines.append(
                f"| **Day{d.day_num:02d}** | {d.date_str} | {d.day_total_steps:,} | "
                f"{d.trail_steps:,} | {d.off_trail_steps:,} | {rest_s} | {cad_s} | {str_s} | {cgm_s} |"
            )
        else:
            lines.append(
                f"| **Day{d.day_num:02d}** | {d.date_str} | {d.day_total_steps:,} | "
                f"{d.trail_steps:,} | {d.off_trail_steps:,} | {rest_s} | {cad_s} | {str_s} |"
            )
    return lines


def render_biometrics_log_markdown(report: TripBiometricsReport) -> str:
    """Render a complete standalone ``output/biometrics_log.md`` Markdown report."""
    tz_lbl = report.tz_label
    span_s = f"{report.trip_start:%Y-%m-%d %H:%M} – {report.trip_end:%Y-%m-%d %H:%M} {tz_lbl}"
    lines: list[str] = [
        f"# Biometrics & Movement Log — {report.trip_name}",
        "",
        f"**Source:** `{report.store.path}` ({report.store.scope} scope | sources: `{', '.join(report.sources_used)}`) aligned to trip GPX tracks (`{span_s}`).",
        "",
        "## Trip Summary",
        "",
        f"- **Total Steps:** **{report.total_trip_steps:,}** (**{report.total_trail_steps:,}** on-trail, **{report.total_off_trail_steps:,}** camp/off-track)",
        f"- **Heart Rate Samples in Trip Span:** {len(report.resolved_hr):,}",
        f"- **CGM Glucose Samples in Trip Span:** {len(report.resolved_glucose):,}",
        f"- **Sleep Segments Loaded:** {len(report.resolved_sleep):,}",
        "",
        "| Day | Date | Route | Total Steps | Trail | Camp/Off | Active | Rest (%) | Avg Cadence | Eff. Stride | Vehicle |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for d in report.days:
        rest_pct_s = f"{d.step_rest_pct * 100.0:.0f}%" if d.step_rest_pct is not None else "-"
        cad_s = f"{d.avg_active_cadence_spm:.0f} spm" if d.avg_active_cadence_spm is not None else "-"
        str_s = (
            f"{d.effective_stride_ft:.2f} ft ({d.effective_stride_m:.2f} m)"
            if d.effective_stride_ft is not None and d.effective_stride_m is not None
            else "-"
        )
        veh_s = f"{d.vehicle_flagged_min:.0f}m" if d.vehicle_flagged_min > 0 else "-"
        lines.append(
            f"| **Day{d.day_num:02d}** | {d.date_str} | {d.route_title} | {d.day_total_steps:,} | "
            f"{d.trail_steps:,} | {d.off_trail_steps:,} | {d.step_active_min:.0f}m | "
            f"{d.step_rest_min:.0f}m ({rest_pct_s}) | {cad_s} | {str_s} | {veh_s} |"
        )

    has_cgm = any(d.glucose_sample_count > 0 for d in report.days)
    if has_cgm:
        lines.extend([
            "",
            "## Continuous Glucose (CGM) Summary",
            "",
            "| Day | Date | Readings | Mean (mg/dL) | Trail Mean | Min | Max | TIR 70–180 | >350 pts |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for d in report.days:
            if d.glucose_sample_count <= 0:
                lines.append(f"| **Day{d.day_num:02d}** | {d.date_str} | 0 | - | - | - | - | - | - |")
                continue
            tr_s = f"{d.glucose_trail_avg_mg_dl:.1f}" if d.glucose_trail_avg_mg_dl is not None else "-"
            tir_s = f"{d.glucose_tir_pct * 100.0:.1f}%" if d.glucose_tir_pct is not None else "-"
            lines.append(
                f"| **Day{d.day_num:02d}** | {d.date_str} | {d.glucose_sample_count:,} | "
                f"{d.glucose_avg_mg_dl:.1f} | {tr_s} | {d.glucose_min_mg_dl:.0f} | "
                f"{d.glucose_max_mg_dl:.0f} | {tir_s} | {d.glucose_over_350_count:,} |"
            )

    has_bands = any(d.grade_bands for d in report.days)
    if has_bands:
        lines.extend(["", "## Effective Stride & Cadence by Terrain Grade", ""])
        lines.append(
            "*Computed strictly from smoothed GPX 3D distance divided by step counts over active rolling windows "
            "(Google Fit synthetic `distance_m` is excluded). Shorter stride at a given grade suggests rougher footing or steeper steps.*"
        )
        lines.append("")
        for d in report.days:
            if not d.grade_bands:
                continue
            lines.extend([
                f"### Day {d.day_num} ({d.date_str}) — {d.route_title}",
                "",
                "| Grade Band | Windows | 3D Dist (mi) | Steps | Active (min) | Eff. Stride | Avg Cadence |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ])
            for gb in d.grade_bands:
                str_s = (
                    f"{gb.effective_stride_ft:.2f} ft ({gb.effective_stride_m:.2f} m)"
                    if gb.effective_stride_ft is not None and gb.effective_stride_m is not None
                    else "-"
                )
                cad_s = f"{gb.avg_cadence_spm:.0f} spm" if gb.avg_cadence_spm is not None else "-"
                lines.append(
                    f"| {gb.band_label} | {gb.window_count} | {m_to_mi(gb.distance_3d_m):.2f} | "
                    f"{int(round(gb.steps)):,} | {gb.active_min:.1f} | {str_s} | {cad_s} |"
                )
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"
