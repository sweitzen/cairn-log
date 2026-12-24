"""
cairn-log :: Multi-Source Biometrics, Stride & CGM Analytics Engine (`biometrics.py`)
=====================================================================================

Resolves overlapping step intervals, heart rate, sleep stages, LibreView CGM
glucose curves, and Garmin activity totals from two clean storage tiers:
  1. Standalone trip archive slices in ``trips/<slug>/biometrics/*.csv``
  2. Global SQLite store in ``shared/telemetry.sqlite``

Applies source-priority interval resolution with exact pro-rata step conservation,
terrain-grade stride/cadence binning, step-corroborated vehicle screening, and
DST-safe UTC-stepped hourly aggregation.
"""

from __future__ import annotations

import bisect
import csv
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.telemetry_db import (
    BioActivityRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    TelemetryDB,
    dt_to_utc_ms,
    utc_ms_to_iso,
)
from cairn_log.core.telemetry_slices import (
    load_biometrics_slices_dir,
    write_biometrics_slices_dir,
)
from cairn_log.domain.geo import FT_PER_MI
from cairn_log.domain.time_windows import HOUR_MS, iter_utc_hour_bins, local_day_bounds_utc

GRADE_BANDS: tuple[tuple[str, str, float, float], ...] = (
    ("steep_descent", "Steep Descent (≤ -8%)", -999.0, -8.0),
    ("gentle_descent", "Gentle Descent (-8% to -2%)", -8.0, -2.0),
    ("flat", "Flat / Rolling (-2% to +2%)", -2.0, 2.0),
    ("moderate_climb", "Moderate Climb (+2% to +8%)", 2.0, 8.0),
    ("steep_climb", "Steep Climb (> +8%)", 8.0, 999.0),
)


@dataclass(frozen=True)
class BiometricsStoreInfo:
    """Provenance metadata describing which storage tier supplied biometrics rows."""

    scope: str
    sources: tuple[str, ...]
    metrics: tuple[str, ...]


@dataclass(frozen=True)
class StrideGradeBand:
    """Effective stride length and cadence aggregated across a terrain grade band."""

    key: str
    label: str
    distance_mi: float
    steps: int
    moving_min: float
    stride_ft: float | None
    cadence_spm: float | None


@dataclass(frozen=True)
class DayBiometricsSummary:
    """Daily step, stride, heart rate, sleep, CGM glucose, and Garmin FIT summary."""

    day_num: int
    date_str: str
    route_title: str
    total_steps: int
    trail_steps: int
    camp_steps: int
    foot_distance_mi: float
    vehicle_distance_mi: float
    vehicle_min: float
    moving_trail_min: float
    rest_trail_min: float
    avg_cadence_spm: float | None
    avg_stride_ft: float | None
    trail_hr_avg: float | None
    trail_hr_max: float | None
    rest_hr_avg: float | None
    sleep_total_min: float
    sleep_deep_min: float
    sleep_rem_min: float
    sleep_light_min: float
    glucose_sample_count: int = 0
    glucose_avg_mg_dl: float | None = None
    glucose_min_mg_dl: float | None = None
    glucose_max_mg_dl: float | None = None
    glucose_tir_pct: float | None = None
    glucose_under_70_count: int = 0
    glucose_over_180_count: int = 0
    glucose_over_250_count: int = 0
    glucose_over_350_count: int = 0
    garmin_active_kcal: float | None = None


@dataclass(frozen=True)
class HourlyBiometricsRow:
    """DST-safe 60-minute UTC-binned biometrics row keyed by ``hour_start_ms``."""

    date_str: str
    hour_start_ms: int
    hour_local: datetime
    phase: str
    steps: int
    cadence_spm: float
    hr_avg_bpm: float | None = None
    hr_max_bpm: float | None = None
    glucose_avg_mg_dl: float | None = None
    glucose_min_mg_dl: float | None = None
    glucose_max_mg_dl: float | None = None


@dataclass
class TripBiometricsReport:
    """Complete multi-day biometrics, stride-by-grade, sleep, and CGM report."""

    trip_slug: str | None
    tz_label: str
    store: BiometricsStoreInfo
    total_trip_steps: int
    total_trail_steps: int
    total_camp_steps: int
    has_hr: bool
    has_sleep: bool
    has_cgm: bool
    has_garmin_activities: bool
    days: list[DayBiometricsSummary]
    grade_bands: list[StrideGradeBand]
    hourly_rows: list[HourlyBiometricsRow]
    resolved_steps: list[BioStepRow] = field(default_factory=list)
    resolved_samples: list[BioSampleRow] = field(default_factory=list)
    resolved_sleep: list[BioSleepRow] = field(default_factory=list)
    activities: list[BioActivityRow] = field(default_factory=list)


def _source_rank(source: str, priority: tuple[str, ...] | list[str]) -> int:
    """Return integer priority rank for ``source`` (smaller is preferred)."""
    p_list = list(priority)
    if source in p_list:
        return p_list.index(source)
    low = source.lower()
    for idx, tok in enumerate(p_list):
        if tok.lower() in low:
            return idx
    return len(p_list) + 1


def resolve_steps_by_priority(
    steps: list[BioStepRow],
    priority: tuple[str, ...] | list[str],
) -> list[BioStepRow]:
    """Resolve overlapping step intervals by awarding each elementary span to the top-ranked source."""
    valid = [s for s in steps if s.end_ms > s.start_ms and s.steps > 0]
    if not valid:
        return []

    cuts = sorted({pt for s in valid for pt in (s.start_ms, s.end_ms)})
    if len(cuts) < 2:
        return []

    # Index intervals by sorted start_ms
    ordered = sorted(valid, key=lambda s: (s.start_ms, _source_rank(s.source, priority)))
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

        winner = min(active, key=lambda a: (_source_rank(a.source, priority), a.end_ms - a.start_ms))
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
    resolved_steps: list[BioStepRow],
    bins_ms: list[tuple[int, int]],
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


def _resolve_samples_by_priority(
    samples: list[BioSampleRow],
    priority: tuple[str, ...] | list[str],
) -> list[BioSampleRow]:
    """Deduplicate identical ``(metric, ts_ms // 1000)`` observations by ``source_priority``."""
    chosen: dict[tuple[str, int], BioSampleRow] = {}
    for sm in samples:
        key = (sm.metric, sm.ts_ms // 1000)
        prev = chosen.get(key)
        if prev is None or _source_rank(sm.source, priority) < _source_rank(prev.source, priority):
            chosen[key] = sm
    return sorted(chosen.values(), key=lambda s: (s.ts_ms, s.metric))


def _query_sqlite_biometrics(
    db_path: Path,
    start_ms: int,
    end_ms: int,
) -> tuple[list[BioStepRow], list[BioSampleRow], list[BioSleepRow], list[BioActivityRow]] | None:
    """Query ``shared/telemetry.sqlite`` biometrics rows within ``[start_ms, end_ms]`` if populated."""
    if not db_path.is_file():
        return None
    with TelemetryDB(db_path, create=False) as db:
        steps = db.query_bio_steps(start_ms=start_ms, end_ms=end_ms)
        samples = db.query_bio_samples(start_ms=start_ms, end_ms=end_ms)
        sleep = db.query_bio_sleep(start_ms=start_ms, end_ms=end_ms)
        acts = db.query_bio_activities(start_ms=start_ms, end_ms=end_ms)
    if steps or samples or sleep or acts:
        return steps, samples, sleep, acts
    return None


def _load_biometrics_tier(
    cfg: CairnConfig,
    start_ms: int,
    end_ms: int,
    *,
    prefer_sqlite: bool = False,
) -> tuple[list[BioStepRow], list[BioSampleRow], list[BioSleepRow], list[BioActivityRow], str]:
    """Load biometrics rows from trip-local CSV slices or SQLite (preferring SQLite during ``cairn archive``)."""
    if prefer_sqlite:
        from_db = _query_sqlite_biometrics(cfg.paths.shared_telemetry_db, start_ms, end_ms)
        if from_db is not None:
            return (*from_db, "sqlite")

    sliced = load_biometrics_slices_dir(cfg.paths.biometrics_dir)
    if sliced is not None:
        return (*sliced, "trip")

    if not prefer_sqlite:
        from_db = _query_sqlite_biometrics(cfg.paths.shared_telemetry_db, start_ms, end_ms)
        if from_db is not None:
            return (*from_db, "sqlite")

    return [], [], [], [], "none"


def analyze_trip_biometrics(
    cfg: CairnConfig,
    *,
    gpx_tracks: list[dict[str, Any]] | None = None,
    prefer_sqlite: bool = False,
) -> TripBiometricsReport | None:
    """Analyze multi-source steps, terrain-grade stride, HR, sleep, CGM, and Garmin sessions."""
    if not cfg.biometrics.enabled:
        return None
    tracks = gpx_tracks if gpx_tracks is not None else load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not tracks:
        return None

    local_tz = cfg.trip.tz
    dates = sorted({str(t["date_local"]) for t in tracks})
    s_utc, _ = local_day_bounds_utc(dates[0], local_tz)
    _, e_utc = local_day_bounds_utc(dates[-1], local_tz)
    q_start_ms = dt_to_utc_ms(s_utc) - 12 * HOUR_MS
    q_end_ms = dt_to_utc_ms(e_utc) + 12 * HOUR_MS

    raw_steps, raw_samples, raw_sleep, acts, scope = _load_biometrics_tier(
        cfg, q_start_ms, q_end_ms, prefer_sqlite=prefer_sqlite
    )
    if scope == "none":
        return None

    prio = cfg.biometrics.source_priority
    res_steps = resolve_steps_by_priority(raw_steps, prio)
    res_samples = _resolve_samples_by_priority(raw_samples, prio)
    res_sleep = sorted(raw_sleep, key=lambda s: s.start_ms)

    sources_seen = sorted(
        {s.source for s in res_steps}
        | {s.source for s in res_samples}
        | {s.source for s in res_sleep}
        | {a.source for a in acts}
    )
    metrics_seen = tuple(sorted({s.metric for s in res_samples}))

    hr_samples = [s for s in res_samples if s.metric == "hr_bpm"]
    cgm_samples = [s for s in res_samples if s.metric == "glucose_mg_dl"]

    gpx_by_date = {str(t["date_local"]): t for t in tracks}
    band_acc: dict[str, list[float]] = {k: [0.0, 0.0, 0.0] for k, _, _, _ in GRADE_BANDS}

    day_summaries: list[DayBiometricsSummary] = []
    hourly_rows: list[HourlyBiometricsRow] = []

    for day_num, d_str in enumerate(dates, start=1):
        trk = gpx_by_date[d_str]
        d_s_utc, d_e_utc = local_day_bounds_utc(d_str, local_tz)
        d_s_ms, d_e_ms = dt_to_utc_ms(d_s_utc), dt_to_utc_ms(d_e_utc)
        pts = trk.get("points") or []
        trk_s_ms = int(round(pts[0]["ts"] * 1000.0)) if pts else d_s_ms
        trk_e_ms = int(round(pts[-1]["ts"] * 1000.0)) if pts else d_e_ms

        day_total_steps = int(round(resample_steps_to_bins(res_steps, [(d_s_ms, d_e_ms)])[0]))
        trail_steps = int(round(resample_steps_to_bins(res_steps, [(trk_s_ms, trk_e_ms)])[0])) if trk_e_ms > trk_s_ms else 0
        camp_steps = max(0, day_total_steps - trail_steps)

        # Evaluate per-segment GPX foot vs. vehicle screening and terrain grade bands
        seg_bins = [
            (int(round(pts[i - 1]["ts"] * 1000.0)), int(round(pts[i]["ts"] * 1000.0)))
            for i in range(1, len(pts))
        ]
        seg_steps = resample_steps_to_bins(res_steps, seg_bins) if seg_bins else []

        foot_mi = 0.0
        veh_mi = 0.0
        veh_min = 0.0
        mov_min = 0.0
        rest_min = 0.0
        foot_steps_sum = 0.0

        for idx, st_cnt in enumerate(seg_steps, start=1):
            pt = pts[idx]
            dt_s = float(pt.get("step_dt_sec", 0.0))
            d_mi = float(pt.get("step_dist_m", 0.0)) / 1609.344
            spd_mph = float(pt.get("speed_mph", 0.0))
            grade = float(pt.get("grade_pct", 0.0))
            if dt_s <= 0.0:
                continue
            steps_per_mi = (st_cnt / d_mi) if d_mi > 1e-4 else (st_cnt * 1000.0)
            is_veh = (
                spd_mph >= cfg.biometrics.vehicle_speed_mph
                and steps_per_mi <= cfg.biometrics.vehicle_max_steps_per_mi
            )
            if is_veh:
                veh_mi += d_mi
                veh_min += dt_s / 60.0
                continue

            foot_mi += d_mi
            cad = st_cnt / (dt_s / 60.0)
            if cad > cfg.biometrics.rest_cadence_max_spm or (not res_steps and bool(pt.get("is_moving"))):
                mov_min += dt_s / 60.0
                foot_steps_sum += st_cnt
                for b_key, _, g_lo, g_hi in GRADE_BANDS:
                    if g_lo < grade <= g_hi:
                        band_acc[b_key][0] += d_mi
                        band_acc[b_key][1] += st_cnt
                        band_acc[b_key][2] += dt_s / 60.0
                        break
            else:
                rest_min += dt_s / 60.0

        avg_cad = round(foot_steps_sum / mov_min, 1) if (mov_min > 0.5 and foot_steps_sum > 0) else None
        avg_str = round((foot_mi * FT_PER_MI) / foot_steps_sum, 2) if (foot_mi > 0.05 and foot_steps_sum > 50) else None

        # Heart rate split into moving trail vs. low-cadence trail rest
        day_hrs = [s for s in hr_samples if trk_s_ms <= s.ts_ms <= trk_e_ms]
        mov_hrs: list[float] = []
        rst_hrs: list[float] = []
        if day_hrs:
            hr_bins = [(s.ts_ms - 30_000, s.ts_ms + 30_000) for s in day_hrs]
            near_steps = resample_steps_to_bins(res_steps, hr_bins)
            for sm, st_near in zip(day_hrs, near_steps):
                if st_near <= cfg.biometrics.rest_cadence_max_spm and res_steps:
                    rst_hrs.append(sm.value)
                else:
                    mov_hrs.append(sm.value)

        # Overnight sleep ending on morning of d_str (18:00 prior evening .. 12:00 noon d_str)
        sl_win_s = d_s_ms - 6 * HOUR_MS
        sl_win_e = d_s_ms + 12 * HOUR_MS
        sl_tot = sl_deep = sl_rem = sl_light = 0.0
        for sl in res_sleep:
            ov_ms = min(sl_win_e, sl.end_ms) - max(sl_win_s, sl.start_ms)
            if ov_ms <= 0 or sl.stage == "awake":
                continue
            mins = ov_ms / 60_000.0
            sl_tot += mins
            if sl.stage == "deep":
                sl_deep += mins
            elif sl.stage == "rem":
                sl_rem += mins
            else:
                sl_light += mins

        # Continuous Glucose (CGM) daily metrics
        day_cgm = [s.value for s in cgm_samples if d_s_ms <= s.ts_ms < d_e_ms]
        lo_g = cfg.biometrics.glucose_low_mg_dl
        hi_g = cfg.biometrics.glucose_high_mg_dl
        vhi_g = cfg.biometrics.glucose_very_high_mg_dl
        tir = (
            round(100.0 * sum(1 for v in day_cgm if lo_g <= v <= hi_g) / len(day_cgm), 1)
            if day_cgm
            else None
        )

        # Garmin FIT recorded activity net active kcal on d_str
        day_acts = [a for a in acts if d_s_ms <= a.start_ms < d_e_ms and a.active_kcal is not None]
        g_kcal = float(sum(int(a.active_kcal or 0) for a in day_acts)) if day_acts else None

        day_summaries.append(
            DayBiometricsSummary(
                day_num=day_num,
                date_str=d_str,
                route_title=str(trk.get("route_title") or d_str),
                total_steps=day_total_steps,
                trail_steps=trail_steps,
                camp_steps=camp_steps,
                foot_distance_mi=round(foot_mi, 2),
                vehicle_distance_mi=round(veh_mi, 2),
                vehicle_min=round(veh_min, 1),
                moving_trail_min=round(mov_min, 1),
                rest_trail_min=round(rest_min, 1),
                avg_cadence_spm=avg_cad,
                avg_stride_ft=avg_str,
                trail_hr_avg=round(sum(mov_hrs) / len(mov_hrs), 1) if mov_hrs else None,
                trail_hr_max=round(max(s.value for s in day_hrs), 1) if day_hrs else None,
                rest_hr_avg=round(sum(rst_hrs) / len(rst_hrs), 1) if rst_hrs else None,
                sleep_total_min=round(sl_tot, 1),
                sleep_deep_min=round(sl_deep, 1),
                sleep_rem_min=round(sl_rem, 1),
                sleep_light_min=round(sl_light, 1),
                glucose_sample_count=len(day_cgm),
                glucose_avg_mg_dl=round(sum(day_cgm) / len(day_cgm), 1) if day_cgm else None,
                glucose_min_mg_dl=round(min(day_cgm), 1) if day_cgm else None,
                glucose_max_mg_dl=round(max(day_cgm), 1) if day_cgm else None,
                glucose_tir_pct=tir,
                glucose_under_70_count=sum(1 for v in day_cgm if v < lo_g),
                glucose_over_180_count=sum(1 for v in day_cgm if v > hi_g),
                glucose_over_250_count=sum(1 for v in day_cgm if v > vhi_g),
                glucose_over_350_count=sum(1 for v in day_cgm if v > 350.0),
                garmin_active_kcal=g_kcal,
            )
        )

        # DST-safe UTC-stepped hourly bins
        utc_bins = iter_utc_hour_bins(d_str, local_tz)
        bin_steps = resample_steps_to_bins(res_steps, [(b0, b1) for b0, b1, _ in utc_bins])
        for (b0_ms, b1_ms, hr_loc), st_val in zip(utc_bins, bin_steps):
            st_int = int(round(st_val))
            b_hrs = [s.value for s in hr_samples if b0_ms <= s.ts_ms < b1_ms]
            b_cgm = [s.value for s in cgm_samples if b0_ms <= s.ts_ms < b1_ms]
            dur_min = max(1.0, (b1_ms - b0_ms) / 60_000.0)
            overlaps_trail = not (b1_ms <= trk_s_ms or b0_ms >= trk_e_ms)
            hourly_rows.append(
                HourlyBiometricsRow(
                    date_str=d_str,
                    hour_start_ms=b0_ms,
                    hour_local=hr_loc,
                    phase="trail" if overlaps_trail else "camp",
                    steps=st_int,
                    cadence_spm=round(st_int / dur_min, 1),
                    hr_avg_bpm=round(sum(b_hrs) / len(b_hrs), 1) if b_hrs else None,
                    hr_max_bpm=round(max(b_hrs), 1) if b_hrs else None,
                    glucose_avg_mg_dl=round(sum(b_cgm) / len(b_cgm), 1) if b_cgm else None,
                    glucose_min_mg_dl=round(min(b_cgm), 1) if b_cgm else None,
                    glucose_max_mg_dl=round(max(b_cgm), 1) if b_cgm else None,
                )
            )

    grade_bands: list[StrideGradeBand] = []
    for b_key, b_lbl, _, _ in GRADE_BANDS:
        d_mi_b, st_b, min_b = band_acc[b_key]
        st_i = int(round(st_b))
        str_ft = round((d_mi_b * FT_PER_MI) / st_b, 2) if (d_mi_b > 0.02 and st_b >= 20) else None
        cad_b = round(st_b / min_b, 1) if (min_b > 0.5 and st_b >= 10) else None
        grade_bands.append(
            StrideGradeBand(
                key=b_key,
                label=b_lbl,
                distance_mi=round(d_mi_b, 2),
                steps=st_i,
                moving_min=round(min_b, 1),
                stride_ft=str_ft,
                cadence_spm=cad_b,
            )
        )

    return TripBiometricsReport(
        trip_slug=cfg.trip_slug,
        tz_label=cfg.trip.tz_label,
        store=BiometricsStoreInfo(scope=scope, sources=tuple(sources_seen), metrics=metrics_seen),
        total_trip_steps=sum(d.total_steps for d in day_summaries),
        total_trail_steps=sum(d.trail_steps for d in day_summaries),
        total_camp_steps=sum(d.camp_steps for d in day_summaries),
        has_hr=bool(hr_samples),
        has_sleep=any(d.sleep_total_min > 0 for d in day_summaries),
        has_cgm=bool(cgm_samples),
        has_garmin_activities=any(d.garmin_active_kcal is not None for d in day_summaries),
        days=day_summaries,
        grade_bands=grade_bands,
        hourly_rows=hourly_rows,
        resolved_steps=res_steps,
        resolved_samples=res_samples,
        resolved_sleep=res_sleep,
        activities=acts,
    )


def slice_unit_biometrics_metrics(
    report: TripBiometricsReport | None,
    ts_start: float,
    ts_end: float,
    mile_span: float,
) -> dict[str, Any] | None:
    """Slice steps, stride, cadence, HR, and CGM glucose over a story unit's ``[ts_start, ts_end]``."""
    if report is None:
        return None
    s_ms = int(round(ts_start * 1000.0))
    e_ms = int(round(max(ts_start + 60.0, ts_end) * 1000.0))
    steps_u = int(round(resample_steps_to_bins(report.resolved_steps, [(s_ms, e_ms)])[0]))
    dur_min = max(1.0, (e_ms - s_ms) / 60_000.0)
    cad_u = round(steps_u / dur_min, 1) if steps_u > 0 else None
    stride_u = round((mile_span * FT_PER_MI) / steps_u, 2) if (mile_span >= 0.05 and steps_u >= 40) else None

    hrs = [s.value for s in report.resolved_samples if s.metric == "hr_bpm" and (s_ms - 60_000) <= s.ts_ms <= (e_ms + 60_000)]
    cgms = [s.value for s in report.resolved_samples if s.metric == "glucose_mg_dl" and (s_ms - 300_000) <= s.ts_ms <= (e_ms + 300_000)]
    if steps_u == 0 and not hrs and not cgms:
        return None

    return {
        "steps": steps_u,
        "cadence_spm": cad_u,
        "stride_ft": stride_u,
        "hr_avg": round(sum(hrs) / len(hrs), 1) if hrs else None,
        "hr_max": round(max(hrs), 1) if hrs else None,
        "cgm_start": round(cgms[0], 0) if cgms else None,
        "cgm_end": round(cgms[-1], 0) if cgms else None,
        "cgm_max": round(max(cgms), 0) if cgms else None,
    }


def archive_biometrics_slice(
    cfg: CairnConfig,
    *,
    report: TripBiometricsReport | None = None,
) -> list[Path]:
    """Export resolved biometrics rows into ``trips/<slug>/biometrics/*.csv`` slices."""
    rep = report if report is not None else analyze_trip_biometrics(cfg, prefer_sqlite=True)
    if rep is None:
        return []
    return write_biometrics_slices_dir(
        cfg.paths.biometrics_dir,
        rep.resolved_steps,
        rep.resolved_samples,
        rep.resolved_sleep,
        rep.activities,
    )


def _parse_freq_ms(freq_spec: str) -> int:
    """Parse a resampling interval token such as ``'5min'``, ``'30min'``, or ``'1h'`` into milliseconds."""
    text = freq_spec.strip().lower()
    if text.endswith("min"):
        return max(1, int(float(text[:-3]))) * 60_000
    if text.endswith("m"):
        return max(1, int(float(text[:-1]))) * 60_000
    if text.endswith("h"):
        return max(1, int(float(text[:-1]))) * HOUR_MS
    if text.endswith("s"):
        return max(1, int(float(text[:-1]))) * 1000
    return max(1, int(float(text))) * 60_000


def export_wide_biometrics_csv(
    report: TripBiometricsReport,
    out_path: Path,
    *,
    freq_spec: str = "5min",
) -> Path:
    """Export regular-grid wide CSV containing steps and all non-spatial biometrics metrics."""
    step_ms = _parse_freq_ms(freq_spec)
    all_ts: list[int] = [s.ts_ms for s in report.resolved_samples]
    for st in report.resolved_steps:
        all_ts.extend((st.start_ms, st.end_ms))
    if not all_ts:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("timestamp_utc,steps\n", encoding="utf-8")
        return out_path

    t0 = (min(all_ts) // step_ms) * step_ms
    t1 = ((max(all_ts) // step_ms) + 1) * step_ms
    bins = [(ms, ms + step_ms) for ms in range(t0, t1, step_ms)]
    prorated_steps = resample_steps_to_bins(report.resolved_steps, bins)

    # Guarantee hr_bpm and stress columns plus any other present scalar metrics (never spatial distance_m)
    base_metrics = ["hr_bpm", "stress"]
    for m_name in report.store.metrics:
        if m_name not in base_metrics and m_name != "distance_m":
            base_metrics.append(m_name)

    samples_by_bin_metric: dict[tuple[int, str], list[float]] = {}
    for sm in report.resolved_samples:
        if sm.metric == "distance_m":
            continue
        b_idx = (sm.ts_ms - t0) // step_ms
        if 0 <= b_idx < len(bins):
            samples_by_bin_metric.setdefault((int(b_idx), sm.metric), []).append(sm.value)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp_utc", "steps", *base_metrics])
        for idx, ((b0, _), st_v) in enumerate(zip(bins, prorated_steps)):
            row: list[str] = [utc_ms_to_iso(b0), f"{st_v:.1f}"]
            has_any = st_v > 0.0
            for m_name in base_metrics:
                vals = samples_by_bin_metric.get((idx, m_name))
                if vals:
                    has_any = True
                    row.append(f"{sum(vals) / len(vals):.2f}")
                else:
                    row.append("")
            if has_any:
                writer.writerow(row)
    return out_path
