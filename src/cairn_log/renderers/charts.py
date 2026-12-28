"""
cairn-log :: Matplotlib Dark-Slate Telemetry Chart Renderers (`charts.py`)
==========================================================================

Renders multi-panel dark-canyon-slate PNG diagnostic figures under ``output/``:
  - ``_weather_chart.png`` (dual/single sensor temperature & dew point, dual/single
    sensor relative humidity, overnight tent placement bands, and VPD)
  - ``_biometrics_chart.png`` (hourly steps, heart rate, and optional CGM glucose)
  - ``_energy_chart.png`` (hourly metabolic burn vs. intake, cumulative balance,
    and stacked base/food/trash/water pack weight decay)
  - ``_energy_scenarios_chart.png`` & ``_energy_sweep_<param>.png``
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from cairn_log.core.biometrics import TripBiometricsReport
from cairn_log.core.energy import TripEnergyReport
from cairn_log.core.energy_scenarios import (
    ParameterSweepReport,
    ScenarioRunResult,
    format_param_with_unit,
)
from cairn_log.core.weather import TripWeatherReport

BG_HEX = "#11151C"
PANEL_HEX = "#1A202C"
GRID_HEX = "#334155"
TEXT_HEX = "#F1F5F9"
MUTED_HEX = "#94A3B8"
SENSOR_A_HEX = "#38BDF8"
SENSOR_B_HEX = "#FF6B2B"
DEW_HEX = "#34D399"
AMBIENT_REF_HEX = "#E2E8F0"
PALETTE = ["#FF6B2B", "#38BDF8", "#34D399", "#FACC15", "#F472B6", "#A78BFA"]


def _style_axis(ax: Any, title: str, ylabel: str) -> None:
    """Apply consistent dark-slate panel background, spines, grid, and major/minor tick styling."""
    ax.set_facecolor(PANEL_HEX)
    for spine in ax.spines.values():
        spine.set_color(GRID_HEX)
    ax.grid(True, which="major", color=GRID_HEX, linestyle="--", linewidth=0.5, alpha=0.6)
    ax.tick_params(axis="y", colors=MUTED_HEX, labelsize=8.5)
    ax.tick_params(axis="x", which="major", colors=MUTED_HEX, labelsize=8.5, length=6.0, width=1.0)
    ax.tick_params(axis="x", which="minor", colors=MUTED_HEX, length=3.5, width=0.85)
    ax.set_title(title, color=TEXT_HEX, fontsize=10.5, fontweight="bold", loc="left", pad=5)
    ax.set_ylabel(ylabel, color=MUTED_HEX, fontsize=8.8)


def format_weather_sensor_label(device_id: str, raw_label: str | None) -> str:
    """Format a clear legend label combining sensor ID and any custom configured sensor name."""
    dev_clean = device_id.strip()
    dev_up = dev_clean.upper() or "A"
    default_lbl = f"Sensor {dev_up}"
    if not raw_label or not raw_label.strip():
        return default_lbl
    clean = raw_label.strip()
    low = clean.lower()
    if low in (dev_clean.lower(), default_lbl.lower()):
        return default_lbl
    if low.startswith((f"sensor {dev_clean.lower()}", f"{dev_clean.lower()}:")):
        return clean
    return f"{dev_up}: {clean}"


def _resolve_night_hour_spans(hrs: Sequence[Any], nights: Sequence[Any]) -> list[tuple[float, float, Any]]:
    """Map overnight camp stays (19:00 evening -> 06:30 morning) onto hourly x-axis indices."""
    if not hrs or not nights:
        return []
    spans: list[tuple[float, float, Any]] = []
    for night in nights:
        d_eve = str(night.date_evening)
        d_morn = str(night.date_morning)
        hit_indices = [
            idx
            for idx, row in enumerate(hrs)
            if (str(row.date_str) == d_eve and row.hour_local.hour >= 19)
            or (str(row.date_str) == d_morn and row.hour_local.hour <= 6)
        ]
        if hit_indices:
            spans.append((float(hit_indices[0]), float(hit_indices[-1]) + 0.5, night))
    return spans


def configure_hourly_xaxis(ax: Any, hrs: Sequence[Any]) -> None:
    """Place labeled major ticks at 00:00, unlabeled major ticks at 12:00, and minor ticks at 06:00/18:00."""
    if not hrs:
        return

    major_pos: list[int] = []
    major_lbls: list[str] = []
    minor_pos: list[int] = []
    midnight_slots: list[int] = []
    seen_local_hr: set[tuple[str, int]] = set()

    for idx, row in enumerate(hrs):
        dt_loc = row.hour_local
        if dt_loc.minute != 0:
            continue
        hr = dt_loc.hour
        key = (str(row.date_str), hr)
        if key in seen_local_hr:
            continue
        if hr == 0:
            seen_local_hr.add(key)
            midnight_slots.append(len(major_pos))
            major_pos.append(idx)
            major_lbls.append(f"{str(row.date_str)[5:]} {dt_loc:%H:%M}")
        elif hr == 12:
            seen_local_hr.add(key)
            major_pos.append(idx)
            major_lbls.append("")
        elif hr in (6, 18):
            seen_local_hr.add(key)
            minor_pos.append(idx)

    if not major_pos:
        xs = list(range(len(hrs)))
        step = max(1, len(xs) // 10)
        labels = [f"{str(r.date_str)[5:]} {r.hour_local:%H:%M}" for r in hrs]
        ax.set_xticks(xs[::step])
        ax.set_xticklabels(labels[::step], rotation=22, ha="right")
        return

    if len(midnight_slots) > 14:
        day_step = (len(midnight_slots) + 13) // 14
        for m_ord, slot_idx in enumerate(midnight_slots):
            if m_ord % day_step != 0:
                major_lbls[slot_idx] = ""

    ax.set_xticks(major_pos)
    ax.set_xticklabels(major_lbls, rotation=22, ha="right")
    if minor_pos:
        ax.set_xticks(minor_pos, minor=True)


def render_weather_chart(report: TripWeatherReport, out_path: Path) -> Path:
    """Render 3-panel dual/single-sensor temperature & dew-point, RH, and VPD PNG chart."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    hrs = report.hourly_rows
    xs = list(range(len(hrs)))
    src_by_id = {s.device_id.lower(): s.label for s in report.sources}
    id_a = report.primary_id.lower()
    id_b = report.secondary_id.lower() if report.secondary_id else None
    lbl_a = format_weather_sensor_label(id_a, src_by_id.get(id_a))
    lbl_b = format_weather_sensor_label(id_b, src_by_id.get(id_b)) if id_b else None

    fig, axes = plt.subplots(3, 1, figsize=(13.5, 9.2), dpi=140, facecolor=BG_HEX, sharex=True)
    try:
        fig.suptitle(
            f"Trip Weather & Microclimate Telemetry — {report.trip_slug or 'trip'}",
            color=TEXT_HEX,
            fontsize=13,
            fontweight="bold",
            y=0.978,
        )
        sub_parts: list[str] = [f"{lbl_a} & {lbl_b}" if (report.is_dual_sensor and lbl_b) else lbl_a]
        cal = report.calibration
        if report.is_dual_sensor and id_b and cal.applied:
            sub_parts.append(
                f"Indoor cal ({id_a.upper()}−{id_b.upper()}): {cal.median_dt_f:+.2f}°F, {cal.median_drh_pct:+.2f}% RH"
            )
        if report.nights:
            swap_note = " (* = sensor role swap)" if any(n.role_swapped for n in report.nights) else ""
            sub_parts.append(f"Shaded bands = Overnight camp{swap_note}")
        fig.text(0.5, 0.942, "  |  ".join(sub_parts), color=MUTED_HEX, fontsize=8.9, ha="center")

        night_spans = _resolve_night_hour_spans(hrs, report.nights)
        for x0, x1, night in night_spans:
            tint = "#312E81" if night.role_swapped else "#0F172A"
            alpha = 0.36 if night.role_swapped else 0.42
            for ax in axes:
                ax.axvspan(x0, x1, color=tint, alpha=alpha, zorder=1)

        temp_title = "Temperature & Dew Point (Both Sensors)" if report.is_dual_sensor else "Ambient Temperature & Dew Point"
        _style_axis(axes[0], temp_title, "°F")
        all_t_vals: list[float] = []

        if report.is_dual_sensor and lbl_b is not None:
            ax_a_idx = [i for i, r in enumerate(hrs) if r.sensor_a_temp_f is not None]
            ax_b_idx = [i for i, r in enumerate(hrs) if r.sensor_b_temp_f is not None]
            if ax_a_idx:
                ya = [float(hrs[i].sensor_a_temp_f) for i in ax_a_idx]
                all_t_vals.extend(ya)
                axes[0].plot(ax_a_idx, ya, color=SENSOR_A_HEX, linewidth=1.85, alpha=0.95, label=f"{lbl_a} (°F)", zorder=4)
            if ax_b_idx:
                yb = [float(hrs[i].sensor_b_temp_f) for i in ax_b_idx]
                all_t_vals.extend(yb)
                axes[0].plot(ax_b_idx, yb, color=SENSOR_B_HEX, linewidth=1.85, alpha=0.95, label=f"{lbl_b} (°F)", zorder=4)
            amb_t = [r.ambient_temp_f for r in hrs]
            all_t_vals.extend(amb_t)
            axes[0].plot(
                xs, amb_t, color=AMBIENT_REF_HEX, linewidth=1.1, linestyle=":", alpha=0.75, label="Exterior Ambient (°F)", zorder=3
            )
        else:
            amb_t = [r.ambient_temp_f for r in hrs]
            all_t_vals.extend(amb_t)
            axes[0].plot(xs, amb_t, color=SENSOR_A_HEX, linewidth=2.0, label=f"{lbl_a} (°F)", zorder=4)

        dew_t = [r.dew_point_f for r in hrs]
        all_t_vals.extend(dew_t)
        axes[0].plot(xs, dew_t, color=DEW_HEX, linewidth=1.5, linestyle="--", label="Ambient Dew Point (°F)", zorder=3)

        if all_t_vals:
            t_min, t_max = min(all_t_vals), max(all_t_vals)
            t_span = max(10.0, t_max - t_min)
            top_pad = t_span * (0.24 if night_spans else 0.12)
            axes[0].set_ylim(t_min - t_span * 0.10, t_max + top_pad)

        for x0, x1, night in night_spans:
            if night.inside_device and night.outside_device:
                role_short = f"{night.inside_device.upper()} in / {night.outside_device.upper()} out"
            else:
                role_short = "Open-air"
            swap_star = " *" if night.role_swapped else ""
            pill_edge = "#818CF8" if night.role_swapped else "#475569"
            axes[0].text(
                0.5 * (x0 + x1),
                0.965,
                f"N{night.night_num}: {role_short}{swap_star}",
                transform=axes[0].get_xaxis_transform(),
                color=TEXT_HEX,
                fontsize=7.4,
                fontweight="bold",
                ha="center",
                va="top",
                bbox={"facecolor": "#0F172A", "edgecolor": pill_edge, "alpha": 0.84, "pad": 1.8, "lw": 0.7},
                zorder=7,
            )

        axes[0].legend(
            loc="lower right" if night_spans else "upper right",
            facecolor=PANEL_HEX,
            edgecolor=GRID_HEX,
            labelcolor=TEXT_HEX,
            fontsize=8,
            ncol=2 if report.is_dual_sensor else 1,
        )

        rh_title = "Relative Humidity (Both Sensors)" if report.is_dual_sensor else "Relative Humidity"
        _style_axis(axes[1], rh_title, "% RH")
        if report.is_dual_sensor and lbl_b is not None:
            rh_a_idx = [i for i, r in enumerate(hrs) if r.sensor_a_rh_pct is not None]
            rh_b_idx = [i for i, r in enumerate(hrs) if r.sensor_b_rh_pct is not None]
            if rh_a_idx:
                axes[1].plot(
                    rh_a_idx,
                    [float(hrs[i].sensor_a_rh_pct) for i in rh_a_idx],
                    color=SENSOR_A_HEX,
                    linewidth=1.85,
                    alpha=0.95,
                    label=f"{lbl_a} (% RH)",
                    zorder=4,
                )
            if rh_b_idx:
                axes[1].plot(
                    rh_b_idx,
                    [float(hrs[i].sensor_b_rh_pct) for i in rh_b_idx],
                    color=SENSOR_B_HEX,
                    linewidth=1.85,
                    alpha=0.95,
                    label=f"{lbl_b} (% RH)",
                    zorder=4,
                )
            axes[1].plot(
                xs,
                [r.ambient_rh_pct for r in hrs],
                color=AMBIENT_REF_HEX,
                linewidth=1.1,
                linestyle=":",
                alpha=0.75,
                label="Exterior Ambient (% RH)",
                zorder=3,
            )
        else:
            axes[1].plot(xs, [r.ambient_rh_pct for r in hrs], color=SENSOR_A_HEX, linewidth=1.9, label=f"{lbl_a} (% RH)", zorder=4)
        axes[1].set_ylim(0, 106)
        axes[1].legend(
            loc="lower right",
            facecolor=PANEL_HEX,
            edgecolor=GRID_HEX,
            labelcolor=TEXT_HEX,
            fontsize=8,
            ncol=3 if report.is_dual_sensor else 1,
        )

        _style_axis(axes[2], "Vapor Pressure Deficit (Exterior Drying Power)", "kPa")
        axes[2].fill_between(xs, 0, [r.vpd_kpa for r in hrs], color="#F59E0B", alpha=0.25, zorder=2)
        axes[2].plot(xs, [r.vpd_kpa for r in hrs], color="#F59E0B", linewidth=1.85, label="Exterior VPD (kPa)", zorder=4)
        axes[2].legend(loc="upper right", facecolor=PANEL_HEX, edgecolor=GRID_HEX, labelcolor=TEXT_HEX, fontsize=8)

        configure_hourly_xaxis(axes[2], hrs)

        fig.tight_layout(rect=(0.01, 0.01, 0.99, 0.925))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=140, facecolor=BG_HEX)
    finally:
        plt.close(fig)
    return out_path


def render_biometrics_chart(report: TripBiometricsReport, out_path: Path) -> Path:
    """Render multi-panel hourly steps, heart rate, and optional CGM glucose PNG chart."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    hrs = report.hourly_rows
    xs = list(range(len(hrs)))
    n_panels = 1 + (1 if report.has_hr else 0) + (1 if report.has_cgm else 0)

    fig, raw_axes = plt.subplots(n_panels, 1, figsize=(13, 3.2 * n_panels + 1.4), dpi=140, facecolor=BG_HEX, sharex=True)
    try:
        axes = [raw_axes] if n_panels == 1 else list(raw_axes)
        fig.suptitle(
            f"Trip Biometrics & Movement — {report.trip_slug or 'trip'} ({report.total_trip_steps:,} steps)",
            color=TEXT_HEX,
            fontsize=13,
            fontweight="bold",
            y=0.98,
        )

        _style_axis(axes[0], "Hourly Step Volume (Trail vs. Camp)", "Steps / hr")
        colors = ["#FF6B2B" if r.phase == "trail" else "#64748B" for r in hrs]
        axes[0].bar(xs, [r.steps for r in hrs], color=colors, width=0.82)

        p_idx = 1
        if report.has_hr:
            _style_axis(axes[p_idx], "Hourly Heart Rate (Average & Peak)", "bpm")
            hr_x = [i for i, r in enumerate(hrs) if r.hr_avg_bpm is not None]
            axes[p_idx].plot(hr_x, [hrs[i].hr_avg_bpm for i in hr_x], color="#EF4444", linewidth=2.0, label="Avg HR")
            axes[p_idx].plot(hr_x, [hrs[i].hr_max_bpm for i in hr_x], color="#FCA5A5", linewidth=1.1, linestyle=":", label="Max HR")
            axes[p_idx].legend(facecolor=PANEL_HEX, edgecolor=GRID_HEX, labelcolor=TEXT_HEX, fontsize=8)
            p_idx += 1

        if report.has_cgm:
            _style_axis(axes[p_idx], "Continuous Glucose (CGM)", "mg/dL")
            cg_x = [i for i, r in enumerate(hrs) if r.glucose_avg_mg_dl is not None]
            g_lo = report.glucose_low_mg_dl
            g_hi = report.glucose_high_mg_dl
            axes[p_idx].axhspan(g_lo, g_hi, color="#22C55E", alpha=0.12, label=f"{g_lo:g}–{g_hi:g} mg/dL Target")
            axes[p_idx].plot(cg_x, [hrs[i].glucose_avg_mg_dl for i in cg_x], color="#38BDF8", linewidth=2.0, label="Hourly Avg")
            axes[p_idx].plot(cg_x, [hrs[i].glucose_max_mg_dl for i in cg_x], color="#FACC15", linewidth=1.1, linestyle="--", label="Hourly Peak")
            axes[p_idx].legend(facecolor=PANEL_HEX, edgecolor=GRID_HEX, labelcolor=TEXT_HEX, fontsize=8)

        configure_hourly_xaxis(axes[-1], hrs)

        fig.tight_layout(rect=(0.01, 0.01, 0.99, 0.95))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=140, facecolor=BG_HEX)
    finally:
        plt.close(fig)
    return out_path


def render_energy_chart(report: TripEnergyReport, out_path: Path) -> Path:
    """Render 3-panel hourly burn/intake, cumulative energy balance, and stacked pack weight PNG."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    hrs = report.hourly_rows
    xs = list(range(len(hrs)))

    fig, axes = plt.subplots(3, 1, figsize=(13, 9.2), dpi=140, facecolor=BG_HEX, sharex=True)
    try:
        fig.suptitle(
            f"Looney LCDA Energy & Pack Mass — {report.trip_slug or 'trip'} "
            f"(TDEE {report.total_tdee_kcal:,.0f} kcal | Pack {report.pack_start_lb:.1f}→{report.pack_end_lb:.1f} lb)",
            color=TEXT_HEX,
            fontsize=12.5,
            fontweight="bold",
            y=0.97,
        )

        _style_axis(axes[0], "Hourly Metabolic Expenditure vs. Fuel Intake", "kcal / hr")
        axes[0].bar(xs, [r.total_burn_kcal for r in hrs], color="#FF6B2B", alpha=0.85, label="Hourly Burn (TDEE)")
        in_x = [i for i, r in enumerate(hrs) if r.intake_kcal > 0]
        if in_x:
            axes[0].bar(in_x, [hrs[i].intake_kcal for i in in_x], color="#22C55E", width=0.45, label="Fuel Intake")
        axes[0].legend(facecolor=PANEL_HEX, edgecolor=GRID_HEX, labelcolor=TEXT_HEX, fontsize=8)

        _style_axis(axes[1], "Cumulative Caloric Balance", "kcal")
        axes[1].axhline(0, color=MUTED_HEX, linewidth=0.9, linestyle=":")
        axes[1].plot(xs, [r.cum_balance_kcal for r in hrs], color="#38BDF8", linewidth=2.1)

        _style_axis(axes[2], "Stacked Pack Mass Trajectory (Base + Food + Trash + Water)", "lb")
        base_y = [r.base_weight_lb for r in hrs]
        food_y = [base_y[i] + hrs[i].food_rem_lb for i in xs]
        trash_y = [food_y[i] + hrs[i].trash_lb for i in xs]
        tot_y = [r.pack_weight_lb for r in hrs]
        axes[2].fill_between(xs, 0, base_y, color="#64748B", alpha=0.55, label="Base + Container")
        axes[2].fill_between(xs, base_y, food_y, color="#F59E0B", alpha=0.65, label="Food Remaining")
        axes[2].fill_between(xs, food_y, trash_y, color="#A855F7", alpha=0.65, label="Packaging Trash")
        axes[2].fill_between(xs, trash_y, tot_y, color="#38BDF8", alpha=0.65, label="Water")
        axes[2].plot(xs, tot_y, color="#FFFFFF", linewidth=1.5)
        axes[2].legend(facecolor=PANEL_HEX, edgecolor=GRID_HEX, labelcolor=TEXT_HEX, fontsize=8, ncol=4)

        configure_hourly_xaxis(axes[2], hrs)

        fig.tight_layout(rect=(0.01, 0.01, 0.99, 0.95))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=140, facecolor=BG_HEX)
    finally:
        plt.close(fig)
    return out_path


def render_scenario_comparison_chart(results: list[ScenarioRunResult], out_path: Path) -> Path:
    """Render 2-panel pack weight and cumulative balance overlay chart across scenarios."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 1, figsize=(12.5, 7.2), dpi=140, facecolor=BG_HEX, sharex=True)
    try:
        fig.suptitle("Counterfactual Fueling & Pack-Weight Scenarios", color=TEXT_HEX, fontsize=13, fontweight="bold", y=0.97)
        _style_axis(axes[0], "Total Carried Pack Weight", "lb")
        _style_axis(axes[1], "Cumulative Caloric Balance", "kcal")
        axes[1].axhline(0, color=MUTED_HEX, linewidth=0.9, linestyle=":")

        for idx, res in enumerate(results):
            color = PALETTE[idx % len(PALETTE)]
            hrs = res.report.hourly_rows
            xs = list(range(len(hrs)))
            lw = 2.4 if idx == 0 else 1.8
            ls = "-" if idx == 0 else "--"
            axes[0].plot(xs, [r.pack_weight_lb for r in hrs], color=color, linewidth=lw, linestyle=ls, label=res.label)
            axes[1].plot(xs, [r.cum_balance_kcal for r in hrs], color=color, linewidth=lw, linestyle=ls, label=res.label)

        if results:
            configure_hourly_xaxis(axes[1], results[0].report.hourly_rows)

        axes[0].legend(facecolor=PANEL_HEX, edgecolor=GRID_HEX, labelcolor=TEXT_HEX, fontsize=8.5)
        fig.tight_layout(rect=(0.01, 0.01, 0.99, 0.95))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=140, facecolor=BG_HEX)
    finally:
        plt.close(fig)
    return out_path


def render_parameter_sweep_chart(sweep: ParameterSweepReport, out_path: Path) -> Path:
    """Render 1-D parameter sensitivity curve PNG chart."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(1, 1, figsize=(10.5, 5.6), dpi=140, facecolor=BG_HEX)
    try:
        x_lbl = format_param_with_unit(sweep.param_label, sweep.unit)
        _style_axis(ax, f"TDEE Sensitivity to {x_lbl} ({sweep.avg_kcal_per_unit:+.1f} kcal per unit)", "Total Trip TDEE (kcal)")
        ax.set_xlabel(x_lbl, color=MUTED_HEX, fontsize=9.2)

        xs = [p.param_value for p in sweep.points]
        ys = [p.tdee_kcal for p in sweep.points]
        ax.plot(xs, ys, color="#FF6B2B", marker="o", linewidth=2.2, label="Simulated TDEE")
        ax.axvline(sweep.baseline_value, color="#38BDF8", linestyle="--", linewidth=1.4, label=f"Baseline ({sweep.baseline_value:g})")
        ax.legend(facecolor=PANEL_HEX, edgecolor=GRID_HEX, labelcolor=TEXT_HEX, fontsize=8.5)

        fig.tight_layout()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=140, facecolor=BG_HEX)
    finally:
        plt.close(fig)
    return out_path
