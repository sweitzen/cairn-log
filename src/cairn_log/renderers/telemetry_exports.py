"""
cairn-log :: Wide Telemetry CSV Table Exporters (`telemetry_exports.py`)
========================================================================

Serializes resolved ``TripWeatherReport``, ``TripBiometricsReport``, and
``TripEnergyReport`` models into regular-grid wide CSV tables for ``--csv-out``
inspection without embedding presentation file writers inside ``core/`` engines.
"""

from __future__ import annotations

import csv
from pathlib import Path

from cairn_log.core.biometrics import TripBiometricsReport
from cairn_log.core.energy import TripEnergyReport
from cairn_log.core.weather import TripWeatherReport
from cairn_log.domain.bio_resolution import resample_steps_to_bins
from cairn_log.domain.telemetry_models import utc_ms_to_iso
from cairn_log.domain.time_windows import HOUR_MS
from cairn_log.domain.yaml_io import coerce_yaml_finite_float


def parse_resample_freq_ms(freq_spec: str) -> int:
    """Parse a resampling interval token such as ``'5min'``, ``'30min'``, or ``'1h'`` into milliseconds."""
    text = freq_spec.strip().lower()
    if text.endswith("min"):
        num, scale = coerce_yaml_finite_float(text[:-3], "--freq"), 60_000
    elif text.endswith("m"):
        num, scale = coerce_yaml_finite_float(text[:-1], "--freq"), 60_000
    elif text.endswith("h"):
        num, scale = coerce_yaml_finite_float(text[:-1], "--freq"), HOUR_MS
    elif text.endswith("s"):
        num, scale = coerce_yaml_finite_float(text[:-1], "--freq"), 1000
    else:
        num, scale = coerce_yaml_finite_float(text, "--freq"), 60_000
    if num <= 0.0:
        raise ValueError(f"Resampling interval must be positive, got {freq_spec!r}.")
    return max(1000, int(round(num * scale)))


def export_wide_weather_csv(report: TripWeatherReport, out_path: Path) -> Path:
    """Write minute-aligned wide ambient weather CSV to ``out_path``."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "timestamp_utc",
            "ambient_temp_f",
            "ambient_rh_pct",
            "dew_point_f",
            "vpd_kpa",
            "abs_humidity_gm3",
        ])
        for m_ms in sorted(report.ambient_by_minute_ms.keys()):
            t_f, rh, psy = report.ambient_by_minute_ms[m_ms]
            writer.writerow([
                utc_ms_to_iso(m_ms),
                f"{t_f:.2f}",
                f"{rh:.1f}",
                f"{psy.dew_point_f:.2f}",
                f"{psy.vpd_kpa:.3f}",
                f"{psy.abs_humidity_gm3:.2f}",
            ])
    return out_path


def export_wide_biometrics_csv(
    report: TripBiometricsReport,
    out_path: Path,
    *,
    freq_spec: str = "5min",
) -> Path:
    """Export regular-grid wide CSV containing steps and all non-spatial biometrics metrics."""
    step_ms = parse_resample_freq_ms(freq_spec)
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


def export_wide_energy_csv(report: TripEnergyReport, out_path: Path) -> Path:
    """Export hourly metabolic burn, intake, balance, and pack-weight CSV to ``out_path``."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "timestamp_utc",
            "date_local",
            "hour_local",
            "phase",
            "trail_rest_kcal",
            "trail_active_kcal",
            "camp_rest_kcal",
            "camp_active_kcal",
            "tef_kcal",
            "total_burn_kcal",
            "intake_kcal",
            "cum_balance_kcal",
            "pack_weight_lb",
            "base_weight_lb",
            "food_rem_lb",
            "trash_lb",
            "water_lb",
        ])
        for r in report.hourly_rows:
            writer.writerow([
                utc_ms_to_iso(r.hour_start_ms),
                r.date_str,
                r.hour_local.strftime("%H:%M"),
                r.phase,
                f"{r.trail_rest_kcal:.2f}",
                f"{r.trail_active_kcal:.2f}",
                f"{r.camp_rest_kcal:.2f}",
                f"{r.camp_active_kcal:.2f}",
                f"{r.tef_kcal:.2f}",
                f"{r.total_burn_kcal:.2f}",
                f"{r.intake_kcal:.2f}",
                f"{r.cum_balance_kcal:.1f}",
                f"{r.pack_weight_lb:.2f}",
                f"{r.base_weight_lb:.2f}",
                f"{r.food_rem_lb:.2f}",
                f"{r.trash_lb:.2f}",
                f"{r.water_lb:.2f}",
            ])
    return out_path


__all__ = [
    "export_wide_biometrics_csv",
    "export_wide_energy_csv",
    "export_wide_weather_csv",
    "parse_resample_freq_ms",
]
