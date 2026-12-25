"""
cairn-log :: Matplotlib Dark-Slate Telemetry Chart Renderers (`charts.py`)
==========================================================================

Renders multi-panel dark-canyon-slate PNG diagnostic figures under ``output/``:
  - ``_weather_chart.png`` (temperature, dew point, RH, and VPD)
  - ``_biometrics_chart.png`` (hourly steps, heart rate, and optional CGM glucose)
  - ``_energy_chart.png`` (hourly metabolic burn vs. intake, cumulative balance,
    and stacked base/food/trash/water pack weight decay)
  - ``_energy_scenarios_chart.png`` & ``_energy_sweep_<param>.png``
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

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
PALETTE = ["#FF6B2B", "#38BDF8", "#34D399", "#FACC15", "#F472B6", "#A78BFA"]


def _style_axis(ax: Any, title: str, ylabel: str) -> None:
    """Apply consistent dark-slate panel background, spines, grid, and typography."""
    ax.set_facecolor(PANEL_HEX)
    for spine in ax.spines.values():
        spine.set_color(GRID_HEX)
    ax.grid(True, color=GRID_HEX, linestyle="--", linewidth=0.5, alpha=0.6)
    ax.tick_params(colors=MUTED_HEX, labelsize=8.5)
    ax.set_title(title, color=TEXT_HEX, fontsize=10.5, fontweight="bold", loc="left", pad=5)
    ax.set_ylabel(ylabel, color=MUTED_HEX, fontsize=8.8)


def render_weather_chart(report: TripWeatherReport, out_path: Path) -> Path:
    """Render 3-panel ambient temperature/dew-point, RH, and VPD PNG chart."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    hrs = report.hourly_rows
    xs = list(range(len(hrs)))
    labels = [f"{r.date_str[5:]} {r.hour_local:%H:%M}" for r in hrs]

    fig, axes = plt.subplots(3, 1, figsize=(13, 8.5), dpi=140, facecolor=BG_HEX, sharex=True)
    try:
        fig.suptitle(
            f"Trip Weather & Psychrometrics — {report.trip_slug or 'trip'}",
            color=TEXT_HEX,
            fontsize=13,
            fontweight="bold",
            y=0.97,
        )

        _style_axis(axes[0], "Ambient Temperature & Dew Point", "°F")
        axes[0].plot(xs, [r.ambient_temp_f for r in hrs], color="#FF6B2B", linewidth=2.0, label="Ambient °F")
        axes[0].plot(xs, [r.dew_point_f for r in hrs], color="#38BDF8", linewidth=1.5, linestyle="--", label="Dew Point °F")
        if report.is_dual_sensor:
            axes[0].plot(
                xs,
                [r.sensor_a_temp_f if r.sensor_a_temp_f is not None else r.ambient_temp_f for r in hrs],
                color="#FACC15",
                linewidth=0.9,
                alpha=0.55,
                label=f"Sensor {report.primary_id.upper()}",
            )
        axes[0].legend(facecolor=PANEL_HEX, edgecolor=GRID_HEX, labelcolor=TEXT_HEX, fontsize=8)

        _style_axis(axes[1], "Relative Humidity", "% RH")
        axes[1].plot(xs, [r.ambient_rh_pct for r in hrs], color="#38BDF8", linewidth=1.8)
        axes[1].set_ylim(0, 105)

        _style_axis(axes[2], "Vapor Pressure Deficit (Drying Power)", "kPa")
        axes[2].fill_between(xs, 0, [r.vpd_kpa for r in hrs], color="#F59E0B", alpha=0.25)
        axes[2].plot(xs, [r.vpd_kpa for r in hrs], color="#F59E0B", linewidth=1.8)

        if xs:
            step = max(1, len(xs) // 10)
            axes[2].set_xticks(xs[::step])
            axes[2].set_xticklabels(labels[::step], rotation=22, ha="right")

        fig.tight_layout(rect=(0.01, 0.01, 0.99, 0.95))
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
    labels = [f"{r.date_str[5:]} {r.hour_local:%H:%M}" for r in hrs]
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

        if xs:
            step = max(1, len(xs) // 10)
            axes[-1].set_xticks(xs[::step])
            axes[-1].set_xticklabels(labels[::step], rotation=22, ha="right")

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
    labels = [f"{r.date_str[5:]} {r.hour_local:%H:%M}" for r in hrs]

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

        if xs:
            step = max(1, len(xs) // 10)
            axes[2].set_xticks(xs[::step])
            axes[2].set_xticklabels(labels[::step], rotation=22, ha="right")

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
