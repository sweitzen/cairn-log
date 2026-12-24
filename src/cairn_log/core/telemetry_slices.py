"""
cairn-log :: Tall UTC Telemetry Slice & Wide Resampled CSV Helpers
==================================================================

Centralizes reading and writing standalone trip-local tall UTC CSV slices
(``trips/<slug>/weather/weather_samples.csv`` and
``trips/<slug>/biometrics/biometrics_*.csv``) plus wide time-grid CSV exports
shared across ``weather.py`` and ``biometrics.py``.
"""

from __future__ import annotations

import csv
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
                    steps.append(BioStepRow(iso_to_utc_ms(s_utc), iso_to_utc_ms(e_utc), src, int(float(cnt))))
    if samples_csv.is_file():
        with samples_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                t_utc = _csv_col(row, "Timestamp_UTC", "ts_utc")
                src = _csv_col(row, "Source", "source")
                metric = _csv_col(row, "Metric", "metric")
                val = _csv_col(row, "Value", "value")
                if t_utc and src and metric and val:
                    samples.append(BioSampleRow(iso_to_utc_ms(t_utc), src, metric, float(val)))
    if sleep_csv.is_file():
        with sleep_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                s_utc = _csv_col(row, "Start_UTC", "start_time_utc")
                e_utc = _csv_col(row, "End_UTC", "end_time_utc")
                src = _csv_col(row, "Source", "source")
                stage = _csv_col(row, "Stage", "stage")
                if s_utc and e_utc and src and stage:
                    sleep.append(BioSleepRow(iso_to_utc_ms(s_utc), iso_to_utc_ms(e_utc), src, stage))
    if acts_csv.is_file():
        with acts_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                act_id = _csv_col(row, "Activity_ID", "activity_id")
                src = _csv_col(row, "Source", "source")
                s_utc = _csv_col(row, "Start_UTC", "start_time_utc")
                e_utc = _csv_col(row, "End_UTC", "end_time_utc")
                sport = _csv_col(row, "Sport", "sport")
                kcal_s = _csv_col(row, "Active_kcal", "active_kcal")
                pk_s = _csv_col(row, "Pack_Weight_kg", "pack_weight_kg")
                if act_id and src and s_utc and e_utc:
                    acts.append(
                        BioActivityRow(
                            activity_id=act_id,
                            source=src,
                            start_ms=iso_to_utc_ms(s_utc),
                            end_ms=iso_to_utc_ms(e_utc),
                            sport=sport or None,
                            pack_weight_kg=float(pk_s) if pk_s else None,
                            active_kcal=int(float(kcal_s)) if kcal_s else None,
                        )
                    )
    return steps, samples, sleep, acts


def write_biometrics_slices_dir(
    bdir: Path,
    steps: list[BioStepRow],
    samples: list[BioSampleRow],
    sleep: list[BioSleepRow],
    activities: list[BioActivityRow],
) -> list[Path]:
    """Write standalone tall UTC CSV slices into ``trips/<slug>/biometrics/``."""
    bdir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    if steps:
        p_st = bdir / "biometrics_steps.csv"
        with p_st.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Start_UTC", "End_UTC", "Source", "Steps"])
            for r in steps:
                w.writerow([utc_ms_to_iso(r.start_ms), utc_ms_to_iso(r.end_ms), r.source, r.steps])
        written.append(p_st)

    if samples:
        p_sm = bdir / "biometrics_samples.csv"
        with p_sm.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Timestamp_UTC", "Source", "Metric", "Value"])
            for r in samples:
                w.writerow([utc_ms_to_iso(r.ts_ms), r.source, r.metric, f"{r.value:.2f}"])
        written.append(p_sm)

    if sleep:
        p_sl = bdir / "biometrics_sleep.csv"
        with p_sl.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Start_UTC", "End_UTC", "Source", "Stage"])
            for r in sleep:
                w.writerow([utc_ms_to_iso(r.start_ms), utc_ms_to_iso(r.end_ms), r.source, r.stage])
        written.append(p_sl)

    if activities:
        p_ac = bdir / "biometrics_activities.csv"
        with p_ac.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Activity_ID", "Source", "Start_UTC", "End_UTC", "Sport", "Pack_Weight_kg", "Active_kcal"])
            for a in activities:
                w.writerow([
                    a.activity_id,
                    a.source,
                    utc_ms_to_iso(a.start_ms),
                    utc_ms_to_iso(a.end_ms),
                    a.sport or "",
                    f"{a.pack_weight_kg:.2f}" if a.pack_weight_kg is not None else "",
                    str(a.active_kcal) if a.active_kcal is not None else "",
                ])
        written.append(p_ac)

    return written
