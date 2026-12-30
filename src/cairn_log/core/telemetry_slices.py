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
from typing import Any, Sequence

from cairn_log.domain.fs_io import unlink_force
from cairn_log.domain.telemetry_models import (
    BioActivityRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    WeatherRow,
    iso_to_utc_ms,
    utc_ms_to_iso,
)
from cairn_log.domain.yaml_io import coerce_opt_finite_float

WEATHER_SLICE_FILENAME = "weather_samples.csv"
BIO_STEPS_SLICE_FILENAME = "biometrics_steps.csv"
BIO_SAMPLES_SLICE_FILENAME = "biometrics_samples.csv"
BIO_SLEEP_SLICE_FILENAME = "biometrics_sleep.csv"
BIO_ACTIVITIES_SLICE_FILENAME = "biometrics_activities.csv"
BIO_SLICE_FILENAMES: tuple[str, ...] = (
    BIO_STEPS_SLICE_FILENAME,
    BIO_SAMPLES_SLICE_FILENAME,
    BIO_SLEEP_SLICE_FILENAME,
    BIO_ACTIVITIES_SLICE_FILENAME,
)


def _csv_col(row: dict[str, Any], *candidates: str) -> str:
    """Return the stripped value of the first matching column name in ``row``."""
    for key in candidates:
        val = row.get(key)
        if val is not None:
            return str(val).strip()
    return ""


def _opt_float(row: dict[str, Any], *candidates: str) -> float | None:
    """Parse an optional finite floating-point column value from ``row``."""
    raw = _csv_col(row, *candidates)
    return coerce_opt_finite_float(raw) if raw else None


def _opt_int(row: dict[str, Any], *candidates: str) -> int | None:
    """Parse an optional finite integer column value from ``row``."""
    fval = _opt_float(row, *candidates)
    return int(round(fval)) if fval is not None else None


def load_weather_slice_csv(
    slice_csv: Path,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[WeatherRow]:
    """Read tall UTC ``weather_samples.csv`` rows optionally filtered to ``[start_ms, end_ms]``."""
    rows: list[WeatherRow] = []
    with slice_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        for rec in csv.DictReader(handle):
            ts_s = _csv_col(rec, "Timestamp", "timestamp_utc")
            dev_s = _csv_col(rec, "Device", "device_id").lower()
            tf_s = _csv_col(rec, "Temperature_Fahrenheit", "temp_f")
            rh_s = _csv_col(rec, "Relative_Humidity", "rh_pct")
            if ts_s and dev_s and tf_s and rh_s:
                try:
                    ts_ms = iso_to_utc_ms(ts_s)
                    temp_f = float(tf_s)
                    rh_pct = float(rh_s)
                except ValueError:
                    continue
                if not (math.isfinite(temp_f) and math.isfinite(rh_pct)):
                    continue
                if start_ms is not None and ts_ms < start_ms:
                    continue
                if end_ms is not None and ts_ms > end_ms:
                    continue
                rows.append(WeatherRow(dev_s, ts_ms, temp_f, rh_pct))
    return rows


def write_weather_slice_rows(out_csv: Path, rows: Sequence[WeatherRow]) -> Path:
    """Serialize pre-resolved ``WeatherRow`` items to tall UTC ``weather_samples.csv``."""
    ordered = sorted(rows, key=lambda r: (r.ts_ms, r.device_id))
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Timestamp", "Device", "Temperature_Fahrenheit", "Relative_Humidity"])
        for row in ordered:
            writer.writerow([utc_ms_to_iso(row.ts_ms), row.device_id, f"{row.temp_f:.2f}", f"{row.rh_pct:.1f}"])
    return out_csv



def load_biometrics_slices_dir(
    bdir: Path,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[list[BioStepRow], list[BioSampleRow], list[BioSleepRow], list[BioActivityRow]] | None:
    """Read tall UTC CSV slices from ``trips/<slug>/biometrics/`` filtered to ``[start_ms, end_ms]``."""
    steps_csv = bdir / BIO_STEPS_SLICE_FILENAME
    samples_csv = bdir / BIO_SAMPLES_SLICE_FILENAME
    sleep_csv = bdir / BIO_SLEEP_SLICE_FILENAME
    acts_csv = bdir / BIO_ACTIVITIES_SLICE_FILENAME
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
                        s_ms = iso_to_utc_ms(s_utc)
                        e_ms = iso_to_utc_ms(e_utc)
                    except ValueError:
                        continue
                    if not math.isfinite(f_cnt):
                        continue
                    if start_ms is not None and e_ms <= start_ms:
                        continue
                    if end_ms is not None and s_ms >= end_ms:
                        continue
                    steps.append(BioStepRow(s_ms, e_ms, src, int(f_cnt)))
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
                        t_ms = iso_to_utc_ms(t_utc)
                    except ValueError:
                        continue
                    if not math.isfinite(f_val):
                        continue
                    if start_ms is not None and t_ms < start_ms:
                        continue
                    if end_ms is not None and t_ms > end_ms:
                        continue
                    samples.append(BioSampleRow(t_ms, src, metric, f_val))
    if sleep_csv.is_file():
        with sleep_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                s_utc = _csv_col(row, "Start_UTC", "start_time_utc")
                e_utc = _csv_col(row, "End_UTC", "end_time_utc")
                src = _csv_col(row, "Source", "source")
                stage = _csv_col(row, "Stage", "stage")
                if s_utc and e_utc and src and stage:
                    try:
                        s_ms = iso_to_utc_ms(s_utc)
                        e_ms = iso_to_utc_ms(e_utc)
                    except ValueError:
                        continue
                    if start_ms is not None and e_ms <= start_ms:
                        continue
                    if end_ms is not None and s_ms >= end_ms:
                        continue
                    sleep.append(BioSleepRow(s_ms, e_ms, src, stage))
    if acts_csv.is_file():
        with acts_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                act_id = _csv_col(row, "Activity_ID", "activity_id")
                src = _csv_col(row, "Source", "source")
                s_utc = _csv_col(row, "Start_UTC", "start_time_utc")
                e_utc = _csv_col(row, "End_UTC", "end_time_utc")
                if act_id and src and s_utc and e_utc:
                    try:
                        s_ms = iso_to_utc_ms(s_utc)
                        e_ms = iso_to_utc_ms(e_utc)
                        if start_ms is not None and e_ms < start_ms:
                            continue
                        if end_ms is not None and s_ms > end_ms:
                            continue
                        acts.append(
                            BioActivityRow(
                                activity_id=act_id,
                                source=src,
                                start_ms=s_ms,
                                end_ms=e_ms,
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

    p_st = bdir / BIO_STEPS_SLICE_FILENAME
    if steps:
        with p_st.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Start_UTC", "End_UTC", "Source", "Steps"])
            for r in steps:
                w.writerow([utc_ms_to_iso(r.start_ms), utc_ms_to_iso(r.end_ms), r.source, r.steps])
        written.append(p_st)
    elif p_st.is_file():
        unlink_force(p_st)

    p_sm = bdir / BIO_SAMPLES_SLICE_FILENAME
    if samples:
        with p_sm.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Timestamp_UTC", "Source", "Metric", "Value"])
            for r in samples:
                w.writerow([utc_ms_to_iso(r.ts_ms), r.source, r.metric, f"{r.value:.2f}"])
        written.append(p_sm)
    elif p_sm.is_file():
        unlink_force(p_sm)

    p_sl = bdir / BIO_SLEEP_SLICE_FILENAME
    if sleep:
        with p_sl.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Start_UTC", "End_UTC", "Source", "Stage"])
            for r in sleep:
                w.writerow([utc_ms_to_iso(r.start_ms), utc_ms_to_iso(r.end_ms), r.source, r.stage])
        written.append(p_sl)
    elif p_sl.is_file():
        unlink_force(p_sl)

    p_ac = bdir / BIO_ACTIVITIES_SLICE_FILENAME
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
        unlink_force(p_ac)

    return written
