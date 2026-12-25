"""
cairn-log :: Tall UTC Telemetry Slice & Wide Resampled CSV Helpers
==================================================================

Centralizes reading and writing standalone trip-local tall UTC CSV slices
(``trips/<slug>/weather/weather_samples.csv`` and
``trips/<slug>/biometrics/biometrics_*.csv``) shared across ``weather.py`` and
``biometrics.py``.
"""

from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.domain.telemetry_models import (
    BioActivityRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    WeatherRow,
    dt_to_utc_ms,
    iso_to_utc_ms,
    utc_ms_to_iso,
)
from cairn_log.domain.time_windows import HOUR_MS, local_day_bounds_utc

WEATHER_SLICE_FILENAME = "weather_samples.csv"


def _csv_col(row: dict[str, Any], *candidates: str) -> str:
    """Return the stripped value of the first matching column name in ``row``."""
    for key in candidates:
        val = row.get(key)
        if val is not None:
            return str(val).strip()
    return ""


def _opt_float(row: dict[str, Any], *candidates: str) -> float | None:
    """Parse an optional floating-point column value from ``row``."""
    raw = _csv_col(row, *candidates)
    return float(raw) if raw else None


def _opt_int(row: dict[str, Any], *candidates: str) -> int | None:
    """Parse an optional integer column value from ``row``."""
    raw = _csv_col(row, *candidates)
    return int(round(float(raw))) if raw else None


def load_weather_slice_csv(slice_csv: Path) -> list[WeatherRow]:
    """Read tall UTC ``weather_samples.csv`` rows from ``trips/<slug>/weather/``."""
    rows: list[WeatherRow] = []
    with slice_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        for rec in csv.DictReader(handle):
            ts_s = _csv_col(rec, "Timestamp", "timestamp_utc")
            dev_s = _csv_col(rec, "Device", "device_id").lower()
            tf_s = _csv_col(rec, "Temperature_Fahrenheit", "temp_f")
            rh_s = _csv_col(rec, "Relative_Humidity", "rh_pct")
            if ts_s and dev_s and tf_s and rh_s:
                try:
                    rows.append(WeatherRow(dev_s, iso_to_utc_ms(ts_s), float(tf_s), float(rh_s)))
                except ValueError:
                    continue
    return rows


def write_weather_slice_csv(cfg: CairnConfig, *, tracks: list[dict[str, Any]] | None = None) -> Path | None:
    """Export tall UTC ``trips/<slug>/weather/weather_samples.csv`` with indoor calibration window."""
    resolved = tracks if tracks is not None else load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not resolved:
        return None
    dates = sorted({str(t["date_local"]) for t in resolved})
    s_utc, _ = local_day_bounds_utc(dates[0], cfg.trip.tz)
    _, e_utc = local_day_bounds_utc(dates[-1], cfg.trip.tz)
    s_ms = dt_to_utc_ms(s_utc) - 12 * HOUR_MS
    e_ms = dt_to_utc_ms(e_utc) + 12 * HOUR_MS

    db_path = cfg.paths.shared_telemetry_db
    if not db_path.is_file():
        existing = cfg.paths.weather_dir / WEATHER_SLICE_FILENAME
        return existing if existing.is_file() else None

    with TelemetryDB(db_path, create=False) as db:
        pad_ms = 10 * 86_400_000
        all_near = db.query_weather_samples(start_ms=s_ms - pad_ms, end_ms=e_ms + pad_ms)

    trip_rows = [r for r in all_near if s_ms <= r.ts_ms <= e_ms]
    if not trip_rows:
        return None
    outside_rows = [r for r in all_near if r.ts_ms > e_ms + 6 * HOUR_MS][:4000]
    if len(outside_rows) < 200:
        outside_rows = [r for r in all_near if r.ts_ms < s_ms - 6 * HOUR_MS][-4000:]

    combined = sorted(trip_rows + outside_rows, key=lambda r: (r.ts_ms, r.device_id))
    out_csv = cfg.paths.weather_dir / WEATHER_SLICE_FILENAME
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Timestamp", "Device", "Temperature_Fahrenheit", "Relative_Humidity"])
        for row in combined:
            writer.writerow([utc_ms_to_iso(row.ts_ms), row.device_id, f"{row.temp_f:.2f}", f"{row.rh_pct:.1f}"])
    return out_csv


def load_biometrics_slices_dir(
    bdir: Path,
) -> tuple[list[BioStepRow], list[BioSampleRow], list[BioSleepRow], list[BioActivityRow]] | None:
    """Read tall UTC CSV slices from ``trips/<slug>/biometrics/`` if any exist."""
    steps_csv = bdir / "biometrics_steps.csv"
    samples_csv = bdir / "biometrics_samples.csv"
    sleep_csv = bdir / "biometrics_sleep.csv"
    acts_csv = bdir / "biometrics_activities.csv"
    if not any(p.is_file() for p in (steps_csv, samples_csv, sleep_csv, acts_csv)):
        return None

    steps: list[BioStepRow] = []
    samples: list[BioSampleRow] = []
    sleep: list[BioSleepRow] = []
    acts: list[BioActivityRow] = []

    if steps_csv.is_file():
        with steps_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                s_utc = _csv_col(row, "Start_UTC", "start_time_utc")
                e_utc = _csv_col(row, "End_UTC", "end_time_utc")
                src = _csv_col(row, "Source", "source")
                cnt = _csv_col(row, "Steps", "steps")
                if s_utc and e_utc and src and cnt:
                    try:
                        f_cnt = float(cnt)
                        if math.isfinite(f_cnt):
                            steps.append(BioStepRow(iso_to_utc_ms(s_utc), iso_to_utc_ms(e_utc), src, int(f_cnt)))
                    except ValueError:
                        continue
    if samples_csv.is_file():
        with samples_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                t_utc = _csv_col(row, "Timestamp_UTC", "ts_utc")
                src = _csv_col(row, "Source", "source")
                metric = _csv_col(row, "Metric", "metric")
                val = _csv_col(row, "Value", "value")
                if t_utc and src and metric and val:
                    try:
                        f_val = float(val)
                        if math.isfinite(f_val):
                            samples.append(BioSampleRow(iso_to_utc_ms(t_utc), src, metric, f_val))
                    except ValueError:
                        continue
    if sleep_csv.is_file():
        with sleep_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                s_utc = _csv_col(row, "Start_UTC", "start_time_utc")
                e_utc = _csv_col(row, "End_UTC", "end_time_utc")
                src = _csv_col(row, "Source", "source")
                stage = _csv_col(row, "Stage", "stage")
                if s_utc and e_utc and src and stage:
                    try:
                        sleep.append(BioSleepRow(iso_to_utc_ms(s_utc), iso_to_utc_ms(e_utc), src, stage))
                    except ValueError:
                        continue
    if acts_csv.is_file():
        with acts_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                act_id = _csv_col(row, "Activity_ID", "activity_id")
                src = _csv_col(row, "Source", "source")
                s_utc = _csv_col(row, "Start_UTC", "start_time_utc")
                e_utc = _csv_col(row, "End_UTC", "end_time_utc")
                if act_id and src and s_utc and e_utc:
                    try:
                        acts.append(
                            BioActivityRow(
                                activity_id=act_id,
                                source=src,
                                start_ms=iso_to_utc_ms(s_utc),
                                end_ms=iso_to_utc_ms(e_utc),
                                sport=_csv_col(row, "Sport", "sport") or None,
                                sub_sport=_csv_col(row, "Sub_Sport", "sub_sport") or None,
                                pack_weight_kg=_opt_float(row, "Pack_Weight_kg", "pack_weight_kg"),
                                distance_m=_opt_float(row, "Distance_m", "distance_m"),
                                ascent_m=_opt_float(row, "Ascent_m", "ascent_m"),
                                descent_m=_opt_float(row, "Descent_m", "descent_m"),
                                active_kcal=_opt_int(row, "Active_kcal", "active_kcal"),
                                avg_hr=_opt_int(row, "Avg_HR", "avg_hr"),
                                max_hr=_opt_int(row, "Max_HR", "max_hr"),
                                avg_cadence_spm=_opt_float(row, "Avg_Cadence_spm", "avg_cadence_spm"),
                                avg_power_w=_opt_float(row, "Avg_Power_W", "avg_power_w"),
                                aerobic_te=_opt_float(row, "Aerobic_TE", "aerobic_te"),
                                anaerobic_te=_opt_float(row, "Anaerobic_TE", "anaerobic_te"),
                                training_load=_opt_float(row, "Training_Load", "training_load"),
                                gpx_exported=_csv_col(row, "GPX_Exported", "gpx_exported") or None,
                            )
                        )
                    except ValueError:
                        continue
    return steps, samples, sleep, acts


def _fmt_opt_num(val: float | int | None, decimals: int | None = None) -> str:
    """Format an optional numeric value for CSV output."""
    if val is None:
        return ""
    if decimals is None:
        return str(int(val))
    return f"{float(val):.{decimals}f}"


def write_biometrics_slices_dir(
    bdir: Path,
    steps: list[BioStepRow],
    samples: list[BioSampleRow],
    sleep: list[BioSleepRow],
    activities: list[BioActivityRow],
) -> list[Path]:
    """Write standalone tall UTC CSV slices into ``trips/<slug>/biometrics/``, removing stale empty slices."""
    bdir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    p_st = bdir / "biometrics_steps.csv"
    if steps:
        with p_st.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Start_UTC", "End_UTC", "Source", "Steps"])
            for r in steps:
                w.writerow([utc_ms_to_iso(r.start_ms), utc_ms_to_iso(r.end_ms), r.source, r.steps])
        written.append(p_st)
    elif p_st.is_file():
        p_st.unlink()

    p_sm = bdir / "biometrics_samples.csv"
    if samples:
        with p_sm.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Timestamp_UTC", "Source", "Metric", "Value"])
            for r in samples:
                w.writerow([utc_ms_to_iso(r.ts_ms), r.source, r.metric, f"{r.value:.2f}"])
        written.append(p_sm)
    elif p_sm.is_file():
        p_sm.unlink()

    p_sl = bdir / "biometrics_sleep.csv"
    if sleep:
        with p_sl.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Start_UTC", "End_UTC", "Source", "Stage"])
            for r in sleep:
                w.writerow([utc_ms_to_iso(r.start_ms), utc_ms_to_iso(r.end_ms), r.source, r.stage])
        written.append(p_sl)
    elif p_sl.is_file():
        p_sl.unlink()

    p_ac = bdir / "biometrics_activities.csv"
    if activities:
        with p_ac.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow([
                "Activity_ID",
                "Source",
                "Start_UTC",
                "End_UTC",
                "Sport",
                "Sub_Sport",
                "Pack_Weight_kg",
                "Distance_m",
                "Ascent_m",
                "Descent_m",
                "Active_kcal",
                "Avg_HR",
                "Max_HR",
                "Avg_Cadence_spm",
                "Avg_Power_W",
                "Aerobic_TE",
                "Anaerobic_TE",
                "Training_Load",
                "GPX_Exported",
            ])
            for a in activities:
                w.writerow([
                    a.activity_id,
                    a.source,
                    utc_ms_to_iso(a.start_ms),
                    utc_ms_to_iso(a.end_ms),
                    a.sport or "",
                    a.sub_sport or "",
                    _fmt_opt_num(a.pack_weight_kg, 2),
                    _fmt_opt_num(a.distance_m, 2),
                    _fmt_opt_num(a.ascent_m, 2),
                    _fmt_opt_num(a.descent_m, 2),
                    _fmt_opt_num(a.active_kcal),
                    _fmt_opt_num(a.avg_hr),
                    _fmt_opt_num(a.max_hr),
                    _fmt_opt_num(a.avg_cadence_spm, 1),
                    _fmt_opt_num(a.avg_power_w, 1),
                    _fmt_opt_num(a.aerobic_te, 2),
                    _fmt_opt_num(a.anaerobic_te, 2),
                    _fmt_opt_num(a.training_load, 1),
                    a.gpx_exported or "",
                ])
        written.append(p_ac)
    elif p_ac.is_file():
        p_ac.unlink()

    return written
