"""
cairn-log :: Dual-Sensor Psychrometrics & Tent Microclimate Engine (`weather.py`)
=================================================================================

Analyzes 1-minute thermo-hygrometer observations from two clean storage tiers:
  1. Standalone trip archive slice: ``trips/<slug>/weather/weather_samples.csv``
  2. Global SQLite store: ``shared/telemetry.sqlite``

Computes Magnus-Tetens saturation/actual vapor pressure, dew point, vapor
pressure deficit (VPD), absolute humidity (g/m³), indoor baseline cross-sensor
calibration, overnight tent interior/exterior classification (with role-swap
detection), daytime solar pack-lid spikes, post-dawn shaded camp chill, and
DST-safe UTC-stepped hourly weather tables.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
from pathlib import Path
import statistics
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.core.telemetry_slices import WEATHER_SLICE_FILENAME, load_weather_slice_csv, write_weather_slice_rows
from cairn_log.domain.constants import TRIP_LOCK_FILENAME
from cairn_log.domain.telemetry_models import WeatherRow, dt_to_utc_ms, utc_ms_to_dt
from cairn_log.domain.time_windows import (
    HOUR_MS,
    event_tz_label,
    iter_utc_hour_bins,
    local_day_bounds_utc,
    parse_local_hhmm,
)


@dataclass(frozen=True)
class PsychroMetrics:
    """Derived Magnus-Tetens psychrometric quantities at a single observation."""

    dew_point_f: float
    vpd_kpa: float
    abs_humidity_gm3: float


@dataclass(frozen=True)
class WeatherSourceInfo:
    """Provenance summary for one active weather sensor stream."""

    device_id: str
    label: str
    scope: str
    format: str
    sample_count: int


@dataclass(frozen=True)
class CalibrationResult:
    """Cross-sensor baseline offset (Sensor A minus Sensor B) applied to Sensor B."""

    applied: bool
    source: str
    pair_count: int
    median_dt_f: float
    median_drh_pct: float


@dataclass(frozen=True)
class SolarSpikeEvent:
    """Daytime pack-lid or direct-sun temperature divergence event."""

    date_str: str
    peak_local: datetime
    hot_device: str
    ambient_temp_f: float
    spike_temp_f: float
    excess_f: float
    duration_min: int


@dataclass(frozen=True)
class NightMicroclimate:
    """Overnight camp microclimate summary and dual-sensor tent placement verdict."""

    night_num: int
    date_evening: str
    date_morning: str
    role_code: str
    role_label: str
    inside_device: str | None
    outside_device: str | None
    role_swapped: bool
    outside_low_f: float
    outside_low_local: datetime
    inside_low_f: float | None
    warmth_benefit_f: float | None
    rh_excess_pct: float | None
    ah_excess_gm3: float | None
    min_dew_spread_f: float
    condensation_risk: bool
    post_dawn_low_f: float | None
    post_dawn_low_local: datetime | None


@dataclass(frozen=True)
class DayWeatherSummary:
    """Daily ambient trail and full-day weather statistics."""

    day_num: int
    date_str: str
    route_title: str
    sample_count: int
    trail_min_f: float
    trail_max_f: float
    trail_avg_f: float
    trail_min_rh: float
    trail_max_rh: float
    trail_max_vpd_kpa: float
    day_min_f: float
    day_max_f: float
    min_dew_spread_f: float
    solar_spikes: list[SolarSpikeEvent] = field(default_factory=list)


@dataclass(frozen=True)
class HourlyWeatherRow:
    """DST-safe 60-minute UTC-binned weather summary row."""

    date_str: str
    hour_start_ms: int
    hour_local: datetime
    phase: str
    ambient_temp_f: float
    ambient_rh_pct: float
    dew_point_f: float
    vpd_kpa: float
    abs_humidity_gm3: float
    sensor_a_temp_f: float | None = None
    sensor_b_temp_f: float | None = None
    sensor_a_rh_pct: float | None = None
    sensor_b_rh_pct: float | None = None


@dataclass
class TripWeatherReport:
    """Complete multi-day weather and tent microclimate report for a trip."""

    trip_slug: str | None
    tz_label: str
    sources: list[WeatherSourceInfo]
    is_dual_sensor: bool
    primary_id: str
    secondary_id: str | None
    calibration: CalibrationResult
    days: list[DayWeatherSummary]
    nights: list[NightMicroclimate]
    hourly_rows: list[HourlyWeatherRow]
    ambient_by_minute_ms: dict[int, tuple[float, float, PsychroMetrics]] = field(default_factory=dict)


def calc_psychrometrics(temp_f: float, rh_pct: float) -> PsychroMetrics:
    """Compute dew point (°F), VPD (kPa), and absolute humidity (g/m³) via Magnus-Tetens."""
    t_c = max(-100.0, min(100.0, (temp_f - 32.0) * 5.0 / 9.0))
    rh = max(1.0, min(100.0, rh_pct))
    es_hpa = 6.112 * math.exp((17.67 * t_c) / (t_c + 243.5))
    ea_hpa = es_hpa * (rh / 100.0)
    ln_ea = math.log(max(1e-6, ea_hpa / 6.112))
    dp_c = (243.5 * ln_ea) / max(1e-6, 17.67 - ln_ea)
    dp_f = dp_c * 9.0 / 5.0 + 32.0
    vpd_kpa = max(0.0, (es_hpa - ea_hpa) * 0.1)
    ah_gm3 = 216.7 * ea_hpa / (t_c + 273.15)
    return PsychroMetrics(dew_point_f=round(dp_f, 2), vpd_kpa=round(vpd_kpa, 3), abs_humidity_gm3=round(ah_gm3, 2))


def _query_sqlite_weather(db_path: Path, start_ms: int, end_ms: int) -> dict[str, list[WeatherRow]] | None:
    """Query ``TelemetryDB`` weather rows in ``[start_ms, end_ms]``, or return ``None`` when absent/empty."""
    if not db_path.is_file():
        return None
    with TelemetryDB(db_path, create=False) as db:
        q_rows = db.query_weather_samples(start_ms=start_ms, end_ms=end_ms)
    by_dev: dict[str, list[WeatherRow]] = {}
    for r in q_rows:
        by_dev.setdefault(r.device_id, []).append(r)
    return by_dev if by_dev else None


def _load_weather_rows(
    cfg: CairnConfig,
    trip_start_ms: int,
    trip_end_ms: int,
    *,
    prefer_sqlite: bool = False,
) -> tuple[dict[str, list[WeatherRow]], str, str]:
    """Load weather rows from trip-local tall CSV slice or SQLite across the ±10-day calibration window."""
    pad_ms = 10 * 86_400_000
    win_start_ms = trip_start_ms - pad_ms
    win_end_ms = trip_end_ms + pad_ms
    is_locked_archive = cfg.trip_root is not None and (cfg.trip_root / TRIP_LOCK_FILENAME).is_file()

    if prefer_sqlite:
        from_db = _query_sqlite_weather(cfg.paths.shared_telemetry_db, win_start_ms, win_end_ms)
        if from_db is not None:
            return from_db, "sqlite", "sqlite"

    slice_path = cfg.paths.weather_dir / WEATHER_SLICE_FILENAME
    if slice_path.is_file():
        raw_rows = load_weather_slice_csv(slice_path, start_ms=win_start_ms, end_ms=win_end_ms)
        by_dev: dict[str, list[WeatherRow]] = {}
        for r in raw_rows:
            by_dev.setdefault(r.device_id, []).append(r)
        if by_dev:
            for dev in by_dev:
                by_dev[dev].sort(key=lambda x: x.ts_ms)
            return by_dev, "trip", "slice_csv"
        return {}, "none", "none"

    if not prefer_sqlite and not is_locked_archive:
        from_db = _query_sqlite_weather(cfg.paths.shared_telemetry_db, win_start_ms, win_end_ms)
        if from_db is not None:
            return from_db, "sqlite", "sqlite"

    return {}, "none", "none"


def _estimate_calibration(rows_a: list[WeatherRow], rows_b: list[WeatherRow], trip_start_ms: int, trip_end_ms: int, cfg: CairnConfig) -> CalibrationResult:
    """Estimate Sensor A minus Sensor B offset over quiet co-located indoor periods."""
    wx = cfg.weather
    if wx.calibration_temp_offset_f is not None or wx.calibration_rh_offset_pct is not None:
        return CalibrationResult(True, "manual", 0, float(wx.calibration_temp_offset_f or 0.0), float(wx.calibration_rh_offset_pct or 0.0))
    if not wx.auto_calibrate:
        return CalibrationResult(False, "disabled", 0, 0.0, 0.0)

    map_a = {(r.ts_ms // 60_000): r for r in rows_a}
    map_b = {(r.ts_ms // 60_000): r for r in rows_b}
    common_mins = sorted(set(map_a.keys()) & set(map_b.keys()))
    if len(common_mins) < 60:
        return CalibrationResult(False, "insufficient_overlap", len(common_mins), 0.0, 0.0)

    # Prefer outside-trip quiet indoor windows; fall back to quietest in-window pairs
    outside_mins = [
        m for m in common_mins
        if (m * 60_000 < trip_start_ms - 6 * HOUR_MS) or (m * 60_000 > trip_end_ms + 6 * HOUR_MS)
    ]
    pool = outside_mins if len(outside_mins) >= 120 else common_mins

    dt_vals: list[float] = []
    drh_vals: list[float] = []
    for idx in range(15, len(pool) - 15):
        m_cur = pool[idx]
        if pool[idx + 15] - pool[idx - 15] > 40:
            continue
        ra, rb = map_a[m_cur], map_b[m_cur]
        win_temps = [map_a[pool[k]].temp_f for k in range(idx - 15, idx + 16)]
        if (max(win_temps) - min(win_temps)) <= 1.2 and 58.0 <= ra.temp_f <= 82.0:
            dt = ra.temp_f - rb.temp_f
            drh = ra.rh_pct - rb.rh_pct
            if abs(dt) <= 3.0 and abs(drh) <= 10.0:
                dt_vals.append(dt)
                drh_vals.append(drh)

    if len(dt_vals) < 30:
        return CalibrationResult(False, "no_quiet_baseline", len(dt_vals), 0.0, 0.0)

    return CalibrationResult(True, "auto_indoor", len(dt_vals), round(statistics.median(dt_vals), 4), round(statistics.median(drh_vals), 4))


def _classify_overnight_microclimates(
    dates: list[str], all_min_ms: list[int], min_a: dict[int, WeatherRow],
    min_b: dict[int, WeatherRow], primary_id: str, secondary_id: str | None, cfg: CairnConfig,
) -> tuple[list[NightMicroclimate], dict[str, str | None]]:
    """Classify overnight camp shelter placement, warmth benefit, and post-dawn chill across trip nights."""
    local_tz = cfg.trip.tz
    is_dual = secondary_id is not None
    nights: list[NightMicroclimate] = []
    prev_inside: str | None = None
    tent_inside_by_night_morning: dict[str, str | None] = {}

    for n_idx in range(len(dates) - 1):
        d_eve, d_morn = dates[n_idx], dates[n_idx + 1]
        deep_s_ms = dt_to_utc_ms(parse_local_hhmm(d_morn, "00:00", local_tz))
        deep_e_ms = dt_to_utc_ms(parse_local_hhmm(d_morn, "05:30", local_tz))
        camp_s_ms = dt_to_utc_ms(parse_local_hhmm(d_eve, "19:00", local_tz))
        camp_e_ms = dt_to_utc_ms(parse_local_hhmm(d_morn, "06:30", local_tz))
        dawn_e_ms = dt_to_utc_ms(parse_local_hhmm(d_morn, "09:30", local_tz))

        paired_deep = [
            (m, min_a[m], min_b[m])
            for m in all_min_ms
            if deep_s_ms <= m <= deep_e_ms and m in min_a and m in min_b
        ]
        inside_dev: str | None = None
        outside_dev: str | None = None
        warmth_f = rh_ex = ah_ex = None
        role_swapped = False

        if is_dual and len(paired_deep) >= 15 and secondary_id is not None:
            med_dt = statistics.median(ra.temp_f - rb.temp_f for _, ra, rb in paired_deep)
            med_drh = statistics.median(ra.rh_pct - rb.rh_pct for _, ra, rb in paired_deep)
            med_dah = statistics.median(
                calc_psychrometrics(ra.temp_f, ra.rh_pct).abs_humidity_gm3
                - calc_psychrometrics(rb.temp_f, rb.rh_pct).abs_humidity_gm3
                for _, ra, rb in paired_deep
            )
            a_tent = med_drh >= cfg.weather.tent_rh_excess_pct and med_dah >= cfg.weather.tent_ah_excess_gm3
            b_tent = (-med_drh) >= cfg.weather.tent_rh_excess_pct and (-med_dah) >= cfg.weather.tent_ah_excess_gm3

            if a_tent:
                inside_dev, outside_dev = primary_id, secondary_id
                role_code, role_label = "a_inside", f"{primary_id.upper()} inside / {secondary_id.upper()} outside"
                warmth_f, rh_ex, ah_ex = round(med_dt, 2), round(med_drh, 1), round(med_dah, 2)
            elif b_tent:
                inside_dev, outside_dev = secondary_id, primary_id
                role_code, role_label = "b_inside", f"{secondary_id.upper()} inside / {primary_id.upper()} outside"
                warmth_f, rh_ex, ah_ex = round(-med_dt, 2), round(-med_drh, 1), round(-med_dah, 2)
            elif abs(med_dt) >= 1.0 or abs(med_drh) >= 3.0:
                role_code, role_label = "open_air_near_gear", "Open-air bivy (slight gear warmth offset)"
                outside_dev = secondary_id if med_dt >= 0 else primary_id
            else:
                role_code, role_label, outside_dev = "open_air_converged", "Open-air bivy (sensors converged)", primary_id

            if inside_dev is not None and prev_inside is not None and inside_dev != prev_inside:
                role_swapped = True
                role_label += " (ROLE SWAP)"
            if inside_dev is not None:
                prev_inside = inside_dev
        else:
            role_code, role_label, outside_dev = "single_sensor", f"Single sensor ({primary_id.upper()})", primary_id

        tent_inside_by_night_morning[d_morn] = inside_dev
        out_map = min_b if (outside_dev == secondary_id and secondary_id is not None) else min_a
        in_map = (min_a if inside_dev == primary_id else min_b) if inside_dev is not None else None

        camp_out = [(m, out_map[m]) for m in all_min_ms if camp_s_ms <= m <= camp_e_ms and m in out_map]
        if not camp_out:
            continue
        low_m, low_row = min(camp_out, key=lambda pair: pair[1].temp_f)
        camp_in = [in_map[m].temp_f for m in all_min_ms if camp_s_ms <= m <= camp_e_ms and m in in_map] if in_map else []
        in_low = round(min(camp_in), 2) if camp_in else None
        min_spread = round(min(r.temp_f - calc_psychrometrics(r.temp_f, r.rh_pct).dew_point_f for _, r in camp_out), 2)

        dawn_pts = [(m, out_map[m]) for m in all_min_ms if camp_e_ms <= m <= dawn_e_ms and m in out_map]
        pd_low_f: float | None = None
        pd_low_dt: datetime | None = None
        if dawn_pts:
            dm, drow = min(dawn_pts, key=lambda pair: pair[1].temp_f)
            if drow.temp_f <= low_row.temp_f + 1.0:
                pd_low_f, pd_low_dt = round(drow.temp_f, 2), utc_ms_to_dt(dm).astimezone(local_tz)

        nights.append(NightMicroclimate(
            night_num=n_idx + 1, date_evening=d_eve, date_morning=d_morn,
            role_code=role_code, role_label=role_label, inside_device=inside_dev,
            outside_device=outside_dev, role_swapped=role_swapped,
            outside_low_f=round(low_row.temp_f, 2), outside_low_local=utc_ms_to_dt(low_m).astimezone(local_tz),
            inside_low_f=in_low, warmth_benefit_f=warmth_f, rh_excess_pct=rh_ex, ah_excess_gm3=ah_ex,
            min_dew_spread_f=min_spread, condensation_risk=(min_spread <= cfg.weather.condensation_dew_spread_f),
            post_dawn_low_f=pd_low_f, post_dawn_low_local=pd_low_dt,
        ))
    return nights, tent_inside_by_night_morning


def _build_ambient_minute_stream(
    all_min_ms: list[int], min_a: dict[int, WeatherRow], min_b: dict[int, WeatherRow],
    primary_id: str, secondary_id: str | None, tent_inside_by_night_morning: dict[str, str | None], cfg: CairnConfig,
) -> tuple[dict[int, tuple[float, float, PsychroMetrics]], dict[str, list[tuple[int, str, float, float]]]]:
    """Build calibrated minute-aligned exterior ambient stream while isolating daytime solar pack-lid spikes."""
    local_tz = cfg.trip.tz
    ambient_by_min: dict[int, tuple[float, float, PsychroMetrics]] = {}
    solar_by_date: dict[str, list[tuple[int, str, float, float]]] = {}

    for m_ms in all_min_ms:
        ra, rb = min_a.get(m_ms), min_b.get(m_ms)
        dt_loc = utc_ms_to_dt(m_ms).astimezone(local_tz)
        d_str = dt_loc.strftime("%Y-%m-%d")
        if ra is not None and rb is not None and secondary_id is not None:
            morn_key = (dt_loc + timedelta(days=1)).strftime("%Y-%m-%d") if dt_loc.hour >= 18 else d_str
            in_dev = tent_inside_by_night_morning.get(morn_key) if (dt_loc.hour >= 18 or dt_loc.hour < 9) else None
            if in_dev == primary_id:
                amb_t, amb_rh = rb.temp_f, rb.rh_pct
            elif in_dev == secondary_id:
                amb_t, amb_rh = ra.temp_f, ra.rh_pct
            else:
                diff = ra.temp_f - rb.temp_f
                if abs(diff) >= cfg.weather.solar_divergence_f and 7 <= dt_loc.hour <= 19:
                    if diff > 0:
                        amb_t, amb_rh = rb.temp_f, rb.rh_pct
                        solar_by_date.setdefault(d_str, []).append((m_ms, primary_id, rb.temp_f, ra.temp_f))
                    else:
                        amb_t, amb_rh = ra.temp_f, ra.rh_pct
                        solar_by_date.setdefault(d_str, []).append((m_ms, secondary_id, ra.temp_f, rb.temp_f))
                else:
                    amb_t, amb_rh = 0.5 * (ra.temp_f + rb.temp_f), 0.5 * (ra.rh_pct + rb.rh_pct)
        elif ra is not None:
            amb_t, amb_rh = ra.temp_f, ra.rh_pct
        elif rb is not None:
            amb_t, amb_rh = rb.temp_f, rb.rh_pct
        else:
            continue
        ambient_by_min[m_ms] = (round(amb_t, 2), round(amb_rh, 2), calc_psychrometrics(amb_t, amb_rh))
    return ambient_by_min, solar_by_date


def analyze_trip_weather(
    cfg: CairnConfig,
    *,
    gpx_tracks: list[dict[str, Any]] | None = None,
    prefer_sqlite: bool = False,
) -> TripWeatherReport | None:
    """Analyze trip weather, cross-sensor calibration, tent nights, and hourly tables."""
    if not cfg.weather.enabled:
        return None
    tracks = gpx_tracks if gpx_tracks is not None else load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not tracks:
        return None

    local_tz = cfg.trip.tz
    dates = sorted({str(t["date_local"]) for t in tracks})
    first_start_utc, _ = local_day_bounds_utc(dates[0], local_tz)
    _, last_end_utc = local_day_bounds_utc(dates[-1], local_tz)
    trip_start_ms = dt_to_utc_ms(first_start_utc)
    trip_end_ms = dt_to_utc_ms(last_end_utc)

    by_dev, scope, fmt = _load_weather_rows(cfg, trip_start_ms, trip_end_ms, prefer_sqlite=prefer_sqlite)
    if not by_dev:
        return None

    configured_order = [s.id.lower() for s in cfg.weather.sensors]
    label_by_id = {s.id.lower(): s.label for s in cfg.weather.sensors}
    dev_ids = sorted(
        by_dev.keys(),
        key=lambda d: (configured_order.index(d) if d in configured_order else 99, d),
    )
    primary_id = dev_ids[0]
    secondary_id = dev_ids[1] if len(dev_ids) >= 2 else None
    is_dual = secondary_id is not None

    rows_a_raw = by_dev[primary_id]
    rows_b_raw = by_dev[secondary_id] if secondary_id is not None else []
    cal = (
        _estimate_calibration(rows_a_raw, rows_b_raw, trip_start_ms, trip_end_ms, cfg)
        if is_dual
        else CalibrationResult(False, "single_sensor", 0, 0.0, 0.0)
    )
    a_wt = -0.5 if (cal.applied and cal.source == "auto_indoor") else 0.0
    b_wt = 0.5 if (cal.applied and cal.source == "auto_indoor") else (1.0 if cal.applied else 0.0)
    rows_a = [
        WeatherRow(r.device_id, r.ts_ms, round(r.temp_f + a_wt * cal.median_dt_f, 3), round(max(1.0, min(100.0, r.rh_pct + a_wt * cal.median_drh_pct)), 2))
        for r in rows_a_raw
    ]
    rows_b = [
        WeatherRow(r.device_id, r.ts_ms, round(r.temp_f + b_wt * cal.median_dt_f, 3), round(max(1.0, min(100.0, r.rh_pct + b_wt * cal.median_drh_pct)), 2))
        for r in rows_b_raw
    ]

    min_a: dict[int, WeatherRow] = {(r.ts_ms // 60_000) * 60_000: r for r in rows_a}
    min_b: dict[int, WeatherRow] = {(r.ts_ms // 60_000) * 60_000: r for r in rows_b}
    all_min_ms = sorted(
        m for m in (set(min_a.keys()) | set(min_b.keys()))
        if (trip_start_ms - 12 * HOUR_MS) <= m <= (trip_end_ms + 12 * HOUR_MS)
    )
    if not all_min_ms:
        return None

    sources = [
        WeatherSourceInfo(
            device_id=d_id,
            label=label_by_id.get(d_id, f"Sensor {d_id.upper()}"),
            scope=scope,
            format=fmt,
            sample_count=sum(1 for r in by_dev[d_id] if trip_start_ms <= r.ts_ms <= trip_end_ms),
        )
        for d_id in (primary_id, secondary_id)
        if d_id is not None
    ]

    nights, tent_inside_by_night_morning = _classify_overnight_microclimates(
        dates, all_min_ms, min_a, min_b, primary_id, secondary_id, cfg
    )
    gpx_by_date = {str(t["date_local"]): t for t in tracks}
    ambient_by_min, solar_by_date = _build_ambient_minute_stream(
        all_min_ms, min_a, min_b, primary_id, secondary_id, tent_inside_by_night_morning, cfg
    )

    day_summaries: list[DayWeatherSummary] = []
    hourly_rows: list[HourlyWeatherRow] = []

    for day_num, d_str in enumerate(dates, start=1):
        trk = gpx_by_date[d_str]
        d_s_utc, d_e_utc = local_day_bounds_utc(d_str, local_tz)
        d_s_ms, d_e_ms = dt_to_utc_ms(d_s_utc), dt_to_utc_ms(d_e_utc)
        pts = trk.get("points") or []
        trk_s_ms = int(round(pts[0]["ts"] * 1000.0)) if pts else d_s_ms
        trk_e_ms = int(round(pts[-1]["ts"] * 1000.0)) if pts else d_e_ms

        day_mins = [m for m in all_min_ms if d_s_ms <= m < d_e_ms and m in ambient_by_min]
        if not day_mins:
            continue
        trail_mins = [m for m in day_mins if trk_s_ms <= m <= trk_e_ms] or day_mins
        t_temps = [ambient_by_min[m][0] for m in trail_mins]
        t_rhs = [ambient_by_min[m][1] for m in trail_mins]
        t_vpds = [ambient_by_min[m][2].vpd_kpa for m in trail_mins]
        d_temps = [ambient_by_min[m][0] for m in day_mins]
        d_spreads = [ambient_by_min[m][0] - ambient_by_min[m][2].dew_point_f for m in day_mins]

        spikes: list[SolarSpikeEvent] = []
        raw_sp = solar_by_date.get(d_str, [])
        if raw_sp:
            peak_m, hot_d, amb_v, sp_v = max(raw_sp, key=lambda x: x[3] - x[2])
            spikes.append(SolarSpikeEvent(
                date_str=d_str, peak_local=utc_ms_to_dt(peak_m).astimezone(local_tz),
                hot_device=hot_d, ambient_temp_f=round(amb_v, 1),
                spike_temp_f=round(sp_v, 1), excess_f=round(sp_v - amb_v, 1), duration_min=len(raw_sp),
            ))

        day_summaries.append(DayWeatherSummary(
            day_num=day_num, date_str=d_str, route_title=str(trk.get("route_title") or d_str),
            sample_count=len(day_mins), trail_min_f=round(min(t_temps), 1),
            trail_max_f=round(max(t_temps), 1), trail_avg_f=round(sum(t_temps) / len(t_temps), 1),
            trail_min_rh=round(min(t_rhs), 1), trail_max_rh=round(max(t_rhs), 1),
            trail_max_vpd_kpa=round(max(t_vpds), 2), day_min_f=round(min(d_temps), 1),
            day_max_f=round(max(d_temps), 1), min_dew_spread_f=round(min(d_spreads), 1), solar_spikes=spikes,
        ))

        for b0_ms, b1_ms, hr_loc in iter_utc_hour_bins(d_str, local_tz):
            b_mins = [m for m in day_mins if b0_ms <= m < b1_ms]
            if not b_mins:
                continue
            avg_t = sum(ambient_by_min[m][0] for m in b_mins) / len(b_mins)
            avg_rh = sum(ambient_by_min[m][1] for m in b_mins) / len(b_mins)
            psy = calc_psychrometrics(avg_t, avg_rh)
            a_ts = [min_a[m].temp_f for m in b_mins if m in min_a]
            b_ts = [min_b[m].temp_f for m in b_mins if m in min_b]
            a_rhs = [min_a[m].rh_pct for m in b_mins if m in min_a]
            b_rhs = [min_b[m].rh_pct for m in b_mins if m in min_b]
            hourly_rows.append(HourlyWeatherRow(
                date_str=d_str, hour_start_ms=b0_ms, hour_local=hr_loc,
                phase="trail" if not (b1_ms <= trk_s_ms or b0_ms >= trk_e_ms) else "camp",
                ambient_temp_f=round(avg_t, 1), ambient_rh_pct=round(avg_rh, 1),
                dew_point_f=psy.dew_point_f, vpd_kpa=psy.vpd_kpa, abs_humidity_gm3=psy.abs_humidity_gm3,
                sensor_a_temp_f=round(sum(a_ts) / len(a_ts), 1) if a_ts else None,
                sensor_b_temp_f=round(sum(b_ts) / len(b_ts), 1) if b_ts else None,
                sensor_a_rh_pct=round(sum(a_rhs) / len(a_rhs), 1) if a_rhs else None,
                sensor_b_rh_pct=round(sum(b_rhs) / len(b_rhs), 1) if b_rhs else None,
            ))

    if not day_summaries:
        return None

    return TripWeatherReport(
        trip_slug=cfg.trip_slug, tz_label=cfg.trip.tz_label_for_dates(dates),
        sources=sources, is_dual_sensor=is_dual, primary_id=primary_id, secondary_id=secondary_id,
        calibration=cal, days=day_summaries, nights=nights,
        hourly_rows=hourly_rows, ambient_by_minute_ms=ambient_by_min,
    )


def slice_unit_weather_metrics(report: TripWeatherReport | None, date_str: str, ts_start: float, ts_end: float) -> dict[str, Any] | None:
    """Slice ambient temperature, RH, VPD, and post-dawn chill notes over ``[ts_start, ts_end]``."""
    if report is None or not report.ambient_by_minute_ms:
        return None
    s_ms = int(round((ts_start - 180.0) * 1000.0))
    e_ms = int(round((ts_end + 180.0) * 1000.0))
    hits = [(m, vals) for m, vals in report.ambient_by_minute_ms.items() if s_ms <= m <= e_ms]
    if not hits:
        return None
    hits.sort(key=lambda pair: pair[0])
    temps = [v[0] for _, v in hits]
    rhs = [v[1] for _, v in hits]
    vpds = [v[2].vpd_kpa for _, v in hits]

    post_dawn_note: str | None = None
    for night in report.nights:
        if night.date_morning == date_str and night.post_dawn_low_f is not None and night.post_dawn_low_local is not None:
            pd_ms = dt_to_utc_ms(night.post_dawn_low_local)
            if (s_ms - HOUR_MS) <= pd_ms <= (e_ms + HOUR_MS):
                pd_tz = event_tz_label(night.post_dawn_low_local, report.tz_label)
                post_dawn_note = (
                    f"Post-dawn shaded camp chill {night.post_dawn_low_f:.1f}°F at "
                    f"{night.post_dawn_low_local:%H:%M} {pd_tz}"
                )
                break

    return {"t_start_f": temps[0], "t_end_f": temps[-1], "t_min_f": min(temps), "t_max_f": max(temps), "rh_avg_pct": sum(rhs) / len(rhs), "vpd_max_kpa": max(vpds), "post_dawn_note": post_dawn_note}


def archive_weather_slice(cfg: CairnConfig, *, tracks: list[dict[str, Any]] | None = None) -> Path | None:
    """Query ``TelemetryDB`` and export tall UTC ``trips/<slug>/weather/weather_samples.csv`` with calibration rows."""
    resolved = tracks if tracks is not None else load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not resolved:
        return None
    dates = sorted({str(t["date_local"]) for t in resolved})
    s_utc, _ = local_day_bounds_utc(dates[0], cfg.trip.tz)
    _, e_utc = local_day_bounds_utc(dates[-1], cfg.trip.tz)
    s_ms = dt_to_utc_ms(s_utc) - 12 * HOUR_MS
    e_ms = dt_to_utc_ms(e_utc) + 12 * HOUR_MS

    out_csv = cfg.paths.weather_dir / WEATHER_SLICE_FILENAME
    db_path = cfg.paths.shared_telemetry_db
    if not db_path.is_file():
        return out_csv if out_csv.is_file() else None

    pad_ms = 10 * 86_400_000
    with TelemetryDB(db_path, create=False) as db:
        all_near = db.query_weather_samples(start_ms=s_ms - pad_ms, end_ms=e_ms + pad_ms)

    trip_rows = [r for r in all_near if s_ms <= r.ts_ms <= e_ms]
    if not trip_rows:
        return None
    outside_rows = [r for r in all_near if r.ts_ms > e_ms + 6 * HOUR_MS][:4000]
    if len(outside_rows) < 200:
        outside_rows = [r for r in all_near if r.ts_ms < s_ms - 6 * HOUR_MS][-4000:]
    return write_weather_slice_rows(out_csv, trip_rows + outside_rows)
