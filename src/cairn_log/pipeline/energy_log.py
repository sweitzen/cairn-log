"""
cairn-log :: Energy, Fueling & Pack-Weight Pipeline Stage (`cairn energy`)
==========================================================================

CLI stage providing:
  - Looney LCDA metabolic burn, instantaneous pack-weight burndown, and daily
    caloric/macro balance reports written to ``output/energy_log.md``.
  - Optional 3-panel Matplotlib visualization (``output/energy_chart.png``):
    pack-weight decay, daily TDEE vs. intake & cumulative balance, and hourly
    metabolic burn overlaid with CGM or HR when available.
  - Non-destructive scenario comparison (``--compare``, ``--what-if``) and
    numeric sensitivity sweeps (``--sweep PARAM=v1,v2,...``) isolated under
    ``output/_scenarios/`` with optional overlay and sensitivity charts.
  - Self-contained resolved energy snapshot archival (``--archive-snapshot``)
    and aligned hourly wide CSV export (``--export-wide``).

Runnable via ``cairn energy`` or ``python -m cairn_log.pipeline.energy_log``.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cairn_log.config import DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.energy import (
    RESOLVED_ENERGY_SNAPSHOT_FILENAME,
    TripEnergyReport,
    analyze_trip_energy,
    export_energy_wide_csv,
    format_energy_log_markdown,
    load_fuel_log,
    save_resolved_energy_snapshot,
)
from cairn_log.core.energy_scenarios import (
    SWEEP_PARAM_SPECS,
    ScenarioResult,
    SweepResult,
    format_param_with_unit,
    format_scenario_comparison_markdown,
    format_sweep_markdown,
    run_energy_comparison,
    run_energy_sweep,
)
from cairn_log.core.weather import analyze_trip_weather


def render_energy_chart(report: TripEnergyReport, out_path: Path) -> Path:
    """Render a 3-panel Matplotlib chart (pack weight, daily energy balance, hourly burn/CGM)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    bg = "#0F172A"
    panel_bg = "#1E293B"
    fg = "#F8FAFC"
    muted = "#94A3B8"
    grid_c = "#334155"

    fig, (ax_pk, ax_day, ax_hr) = plt.subplots(
        3,
        1,
        figsize=(15, 11.5),
        dpi=150,
        facecolor=bg,
        gridspec_kw={"height_ratios": [1.0, 1.0, 1.15]},
    )

    xs_h = [r.hour_local.replace(tzinfo=None) for r in report.hourly_rows]
    base_y = [r.base_weight_lb for r in report.hourly_rows]
    food_y = [b + r.food_rem_lb + r.trash_lb for b, r in zip(base_y, report.hourly_rows)]
    tot_y = [max(fy, r.pack_weight_lb) for fy, r in zip(food_y, report.hourly_rows)]

    ax_pk.set_facecolor(panel_bg)
    ax_pk.fill_between(xs_h, 0.0, base_y, color="#475569", alpha=0.70, label="Base Gear + Containers")
    ax_pk.fill_between(xs_h, base_y, food_y, color="#F59E0B", alpha=0.65, label="Food + Trash")
    ax_pk.fill_between(xs_h, food_y, tot_y, color="#38BDF8", alpha=0.65, label="Water Carry")
    ax_pk.plot(xs_h, tot_y, color="#F8FAFC", linewidth=1.6, label="Total Pack (lb)")
    ax_pk.set_ylim(0.0, max(10.0, max(tot_y) * 1.18))
    ax_pk.set_ylabel("Pack Weight (lb)", color=fg, fontsize=10, fontweight="bold")
    ax_pk.set_title(
        f"Trip Energy, Fueling & Pack-Weight Profile  |  Start {report.pack_start_lb:.1f} lb -> "
        f"Exit {report.pack_end_lb:.1f} lb  |  Net {report.total_net_balance_kcal:+,.0f} kcal",
        color=fg,
        fontsize=12,
        fontweight="bold",
        pad=10,
    )
    ax_pk.grid(True, color=grid_c, alpha=0.45, linewidth=0.6)
    ax_pk.tick_params(colors=muted, labelsize=8.5)
    ax_pk.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    ax_pk.legend(loc="upper right", facecolor=bg, edgecolor=grid_c, labelcolor=fg, fontsize=8.5, ncol=4)
    for sp in ax_pk.spines.values():
        sp.set_color(grid_c)

    ax_day.set_facecolor(panel_bg)
    x_idx = list(range(len(report.days)))
    bar_w = 0.36
    tdee_vals = [d.total_tdee_kcal for d in report.days]
    int_vals = [d.intake_kcal for d in report.days]
    cum_vals = [d.cumulative_balance_kcal for d in report.days]
    day_labels = [f"D{d.day_num:02d}\n{d.date_str[5:]}" for d in report.days]

    ax_day.bar([x - bar_w / 2 for x in x_idx], tdee_vals, width=bar_w, color="#F97316", alpha=0.88, label="24h TDEE (LCDA + TEF)")
    ax_day.bar([x + bar_w / 2 for x in x_idx], int_vals, width=bar_w, color="#22C55E", alpha=0.88, label="Daily Intake")
    ax_day.set_xticks(x_idx)
    ax_day.set_xticklabels(day_labels, color=muted, fontsize=8.5)
    ax_day.set_ylabel("Daily Energy (kcal)", color=fg, fontsize=10, fontweight="bold")
    ax_day.grid(True, axis="y", color=grid_c, alpha=0.45, linewidth=0.6)
    ax_day.tick_params(colors=muted, labelsize=8.5)

    max_daily_bar = max([1000.0] + tdee_vals + int_vals)
    ax_day.set_ylim(0.0, max_daily_bar * 1.22)

    ax_cum = ax_day.twinx()
    ax_cum.plot(x_idx, cum_vals, color="#A855F7", marker="o", linewidth=2.0, markersize=5, label="Cumulative Balance")
    ax_cum.axhline(0.0, color=muted, linestyle="--", linewidth=0.9, alpha=0.7)
    c_lo = min(0.0, min(cum_vals))
    c_hi = max(0.0, max(cum_vals))
    c_span = max(500.0, c_hi - c_lo)
    ax_cum.set_ylim(c_lo - 0.12 * c_span, c_hi + 0.25 * c_span)
    ax_cum.set_ylabel("Cumulative Balance (kcal)", color="#C084FC", fontsize=9.5, fontweight="bold")
    ax_cum.tick_params(colors="#C084FC", labelsize=8.5)
    for sp in ax_day.spines.values():
        sp.set_color(grid_c)
    for sp in ax_cum.spines.values():
        sp.set_color(grid_c)

    h1, l1 = ax_day.get_legend_handles_labels()
    h2, l2 = ax_cum.get_legend_handles_labels()
    ax_day.legend(h1 + h2, l1 + l2, loc="upper left", facecolor=bg, edgecolor=grid_c, labelcolor=fg, fontsize=8.5, ncol=3)

    ax_hr.set_facecolor(panel_bg)
    burn_y = [r.total_burn_kcal for r in report.hourly_rows]
    ax_hr.bar(xs_h, burn_y, width=0.038, color="#FB923C", alpha=0.78, label="Hourly Burn (kcal/hr)")
    ax_hr.set_ylim(0.0, max(100.0, max(burn_y) * 1.18))
    ax_hr.set_ylabel("Burn Rate (kcal/hr)", color=fg, fontsize=10, fontweight="bold")
    ax_hr.set_xlabel(f"Local Time ({report.tz_label})", color=muted, fontsize=9.5)
    ax_hr.grid(True, color=grid_c, alpha=0.45, linewidth=0.6)
    ax_hr.tick_params(colors=muted, labelsize=8.5)
    ax_hr.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    for sp in ax_hr.spines.values():
        sp.set_color(grid_c)

    h3, l3 = ax_hr.get_legend_handles_labels()
    if report.has_cgm:
        cgm_pts = [(r.hour_local.replace(tzinfo=None), r.cgm_avg_mg_dl) for r in report.hourly_rows if r.cgm_avg_mg_dl is not None]
        if cgm_pts:
            ax_ov = ax_hr.twinx()
            ax_ov.plot([p[0] for p in cgm_pts], [p[1] for p in cgm_pts], color="#38BDF8", linewidth=1.6, label="CGM Glucose (mg/dL)")
            ax_ov.axhspan(70.0, 180.0, color="#22C55E", alpha=0.08)
            ax_ov.set_ylabel("CGM (mg/dL)", color="#38BDF8", fontsize=9.5, fontweight="bold")
            ax_ov.tick_params(colors="#38BDF8", labelsize=8.5)
            for sp in ax_ov.spines.values():
                sp.set_color(grid_c)
            ho, lo = ax_ov.get_legend_handles_labels()
            h3, l3 = h3 + ho, l3 + lo
    elif report.has_hr:
        hr_pts = [(r.hour_local.replace(tzinfo=None), r.hr_avg_bpm) for r in report.hourly_rows if r.hr_avg_bpm is not None]
        if hr_pts:
            ax_ov = ax_hr.twinx()
            ax_ov.plot([p[0] for p in hr_pts], [p[1] for p in hr_pts], color="#F43F5E", linewidth=1.5, label="Heart Rate (bpm)")
            ax_ov.set_ylabel("Heart Rate (bpm)", color="#F43F5E", fontsize=9.5, fontweight="bold")
            ax_ov.tick_params(colors="#F43F5E", labelsize=8.5)
            for sp in ax_ov.spines.values():
                sp.set_color(grid_c)
            ho, lo = ax_ov.get_legend_handles_labels()
            h3, l3 = h3 + ho, l3 + lo

    ax_hr.legend(h3, l3, loc="upper right", facecolor=bg, edgecolor=grid_c, labelcolor=fg, fontsize=8.5, ncol=2)

    fig.tight_layout(pad=1.6)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150, facecolor=bg)
    plt.close(fig)
    return out_path


def render_comparison_chart(results: Sequence[ScenarioResult], out_path: Path) -> Path:
    """Render a 3-panel Matplotlib scenario comparison overlay chart."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    bg = "#0F172A"
    panel_bg = "#1E293B"
    fg = "#F8FAFC"
    muted = "#94A3B8"
    grid_c = "#334155"
    palette = ["#F8FAFC", "#38BDF8", "#22C55E", "#F59E0B", "#F43F5E", "#A855F7"]

    fig, (ax_pk, ax_net, ax_cum) = plt.subplots(
        3,
        1,
        figsize=(15, 11.5),
        dpi=150,
        facecolor=bg,
        gridspec_kw={"height_ratios": [1.05, 1.0, 1.0]},
    )

    base = results[0].report
    n_sc = len(results)
    x_idx = list(range(len(base.days)))
    day_labels = [f"D{d.day_num:02d}\n{d.date_str[5:]}" for d in base.days]

    # Panel 1: Overlaid Total Pack Weight
    ax_pk.set_facecolor(panel_bg)
    max_pk = 10.0
    for idx, sr in enumerate(results):
        c = palette[idx % len(palette)]
        ls = "-" if sr.is_baseline else "--"
        lw = 2.0 if sr.is_baseline else 1.7
        xs_h = [r.hour_local.replace(tzinfo=None) for r in sr.report.hourly_rows]
        ys_pk = [r.pack_weight_lb for r in sr.report.hourly_rows]
        max_pk = max(max_pk, max(ys_pk))
        ax_pk.plot(xs_h, ys_pk, color=c, linestyle=ls, linewidth=lw, label=f"{sr.label} ({sr.report.pack_start_lb:.1f}->{sr.report.pack_end_lb:.1f} lb)")
    ax_pk.set_ylim(0.0, max_pk * 1.22)
    ax_pk.set_ylabel("Total Pack Weight (lb)", color=fg, fontsize=10, fontweight="bold")
    ax_pk.set_title("Trip Energy Scenario Comparison  |  Pack Weight, Daily Net & Cumulative Balance", color=fg, fontsize=12, fontweight="bold", pad=10)
    ax_pk.grid(True, color=grid_c, alpha=0.45, linewidth=0.6)
    ax_pk.tick_params(colors=muted, labelsize=8.5)
    ax_pk.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    ax_pk.legend(loc="upper right", facecolor=bg, edgecolor=grid_c, labelcolor=fg, fontsize=8.5, ncol=min(2, n_sc))
    for sp in ax_pk.spines.values():
        sp.set_color(grid_c)

    # Panel 2: Grouped Daily Net Caloric Balance Bars
    ax_net.set_facecolor(panel_bg)
    group_w = 0.78
    bar_w = group_w / max(1, n_sc)
    all_nets: list[float] = [0.0]
    for idx, sr in enumerate(results):
        c = palette[idx % len(palette)]
        offset = -group_w / 2.0 + (idx + 0.5) * bar_w
        nets = [d.net_balance_kcal for d in sr.report.days]
        all_nets.extend(nets)
        ax_net.bar([x + offset for x in x_idx], nets, width=bar_w * 0.92, color=c, alpha=0.85, label=sr.label)
    ax_net.axhline(0.0, color=muted, linestyle="--", linewidth=1.0, alpha=0.8)
    n_lo, n_hi = min(all_nets), max(all_nets)
    n_span = max(400.0, n_hi - n_lo)
    ax_net.set_ylim(n_lo - 0.14 * n_span, n_hi + 0.24 * n_span)
    ax_net.set_xticks(x_idx)
    ax_net.set_xticklabels(day_labels, color=muted, fontsize=8.5)
    ax_net.set_ylabel("Daily Net Balance (kcal)", color=fg, fontsize=10, fontweight="bold")
    ax_net.grid(True, axis="y", color=grid_c, alpha=0.45, linewidth=0.6)
    ax_net.tick_params(colors=muted, labelsize=8.5)
    ax_net.legend(loc="upper left", facecolor=bg, edgecolor=grid_c, labelcolor=fg, fontsize=8.5, ncol=min(4, n_sc))
    for sp in ax_net.spines.values():
        sp.set_color(grid_c)

    # Panel 3: Cumulative Multi-Day Balance Curves
    ax_cum.set_facecolor(panel_bg)
    all_cums: list[float] = [0.0]
    for idx, sr in enumerate(results):
        c = palette[idx % len(palette)]
        ls = "-" if sr.is_baseline else "--"
        cums = [d.cumulative_balance_kcal for d in sr.report.days]
        all_cums.extend(cums)
        ax_cum.plot(x_idx, cums, color=c, linestyle=ls, marker="o", linewidth=2.0, markersize=5, label=f"{sr.label} ({sr.report.total_net_balance_kcal:+,.0f} kcal)")
    ax_cum.axhline(0.0, color=muted, linestyle="--", linewidth=1.0, alpha=0.8)
    c_lo, c_hi = min(all_cums), max(all_cums)
    c_span = max(500.0, c_hi - c_lo)
    ax_cum.set_ylim(c_lo - 0.14 * c_span, c_hi + 0.25 * c_span)
    ax_cum.set_xticks(x_idx)
    ax_cum.set_xticklabels(day_labels, color=muted, fontsize=8.5)
    ax_cum.set_ylabel("Cumulative Balance (kcal)", color=fg, fontsize=10, fontweight="bold")
    ax_cum.set_xlabel(f"Trip Day ({base.tz_label})", color=muted, fontsize=9.5)
    ax_cum.grid(True, color=grid_c, alpha=0.45, linewidth=0.6)
    ax_cum.tick_params(colors=muted, labelsize=8.5)
    ax_cum.legend(loc="upper left", facecolor=bg, edgecolor=grid_c, labelcolor=fg, fontsize=8.5, ncol=min(3, n_sc))
    for sp in ax_cum.spines.values():
        sp.set_color(grid_c)

    fig.tight_layout(pad=1.6)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150, facecolor=bg)
    plt.close(fig)
    return out_path


def render_sweep_chart(sweep: SweepResult, out_path: Path) -> Path:
    """Render a 2-panel Matplotlib numeric sensitivity curve chart."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    bg = "#0F172A"
    panel_bg = "#1E293B"
    fg = "#F8FAFC"
    muted = "#94A3B8"
    grid_c = "#334155"

    pretty, unit = SWEEP_PARAM_SPECS.get(sweep.param_name, (sweep.param_name, sweep.param_unit))
    xs = [p.param_value for p in sweep.points]
    tdees = [p.report.total_tdee_kcal for p in sweep.points]
    trails = [sum(d.trail_moving_kcal + d.trail_rest_kcal for d in p.report.days) for p in sweep.points]
    nets = [p.report.total_net_balance_kcal for p in sweep.points]
    pks = [p.report.pack_start_lb for p in sweep.points]

    fig, (ax_burn, ax_bal) = plt.subplots(2, 1, figsize=(13, 8.5), dpi=150, facecolor=bg)

    # Panel 1: Trip TDEE & Trail LCDA Burn vs Parameter
    ax_burn.set_facecolor(panel_bg)
    ax_burn.plot(xs, tdees, color="#F97316", marker="o", linewidth=2.2, markersize=6, label="Total Trip TDEE (kcal)")
    ax_burn.set_ylabel("Total Trip TDEE (kcal)", color="#F97316", fontsize=10, fontweight="bold")
    ax_burn.tick_params(colors=muted, labelsize=8.5)
    ax_burn.tick_params(axis="y", colors="#F97316")
    ax_burn.grid(True, color=grid_c, alpha=0.45, linewidth=0.6)

    ax_tr = ax_burn.twinx()
    ax_tr.plot(xs, trails, color="#F59E0B", linestyle="--", marker="s", linewidth=1.8, markersize=5, label="Trail LCDA Burn (kcal)")
    ax_tr.set_ylabel("Trail LCDA Burn (kcal)", color="#F59E0B", fontsize=9.5, fontweight="bold")
    ax_tr.tick_params(colors="#F59E0B", labelsize=8.5)

    unit_sp = f" {unit}" if unit else ""
    slope_denom = unit if unit else ("η" if sweep.param_name == "terrain_factor" else "1.0")
    if sweep.baseline_value is not None and min(xs) <= sweep.baseline_value <= max(xs):
        ax_burn.axvline(sweep.baseline_value, color="#94A3B8", linestyle=":", linewidth=1.3, label=f"Baseline ({sweep.baseline_value:g}{unit_sp})")

    slope_bit = ""
    if len(xs) >= 2 and abs(xs[-1] - xs[0]) > 1e-9:
        slope = (tdees[-1] - tdees[0]) / (xs[-1] - xs[0])
        slope_bit = f"  |  Slope: {slope:+,.1f} kcal / {slope_denom}"
    ax_burn.set_title(
        f"Sensitivity Sweep: {pretty} ({sweep.scenario_label}){slope_bit}",
        color=fg,
        fontsize=12,
        fontweight="bold",
        pad=10,
    )
    h1, l1 = ax_burn.get_legend_handles_labels()
    h2, l2 = ax_tr.get_legend_handles_labels()
    ax_burn.legend(h1 + h2, l1 + l2, loc="upper left", facecolor=bg, edgecolor=grid_c, labelcolor=fg, fontsize=8.5)
    for sp in (*ax_burn.spines.values(), *ax_tr.spines.values()):
        sp.set_color(grid_c)

    # Panel 2: Trip Net Caloric Balance & Start Pack Weight vs Parameter
    ax_bal.set_facecolor(panel_bg)
    ax_bal.plot(xs, nets, color="#A855F7", marker="o", linewidth=2.2, markersize=6, label="Trip Net Balance (kcal)")
    ax_bal.axhline(0.0, color=muted, linestyle="--", linewidth=0.9, alpha=0.8)
    ax_bal.set_ylabel("Trip Net Balance (kcal)", color="#C084FC", fontsize=10, fontweight="bold")
    ax_bal.set_xlabel(format_param_with_unit(pretty, unit), color=fg, fontsize=10, fontweight="bold")
    ax_bal.tick_params(colors=muted, labelsize=8.5)
    ax_bal.tick_params(axis="y", colors="#C084FC")
    ax_bal.grid(True, color=grid_c, alpha=0.45, linewidth=0.6)

    ax_pw = ax_bal.twinx()
    ax_pw.plot(xs, pks, color="#38BDF8", linestyle="--", marker="^", linewidth=1.8, markersize=5, label="Start Pack Weight (lb)")
    ax_pw.set_ylabel("Start Pack Weight (lb)", color="#38BDF8", fontsize=9.5, fontweight="bold")
    ax_pw.tick_params(colors="#38BDF8", labelsize=8.5)

    if sweep.baseline_value is not None and min(xs) <= sweep.baseline_value <= max(xs):
        ax_bal.axvline(sweep.baseline_value, color="#94A3B8", linestyle=":", linewidth=1.3)

    h3, l3 = ax_bal.get_legend_handles_labels()
    h4, l4 = ax_pw.get_legend_handles_labels()
    ax_bal.legend(h3 + h4, l3 + l4, loc="upper left", facecolor=bg, edgecolor=grid_c, labelcolor=fg, fontsize=8.5)
    for sp in (*ax_bal.spines.values(), *ax_pw.spines.values()):
        sp.set_color(grid_c)

    fig.tight_layout(pad=1.6)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150, facecolor=bg)
    plt.close(fig)
    return out_path


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for the ``cairn energy`` command."""
    parser.add_argument(
        "--fuel-log",
        type=Path,
        default=None,
        help="Explicit path to a fuel_log.yml file (default: trips/<slug>/fuel_log.yml).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output path for energy_log.md (or scenario comparison / sweep Markdown).",
    )
    parser.add_argument(
        "--chart",
        action="store_true",
        help="Render Matplotlib chart (energy_chart.png, energy_compare.png, or energy_sweep_<param>.png).",
    )
    parser.add_argument(
        "--chart-out",
        type=Path,
        default=None,
        help="Custom output path for the rendered chart PNG (implies --chart).",
    )
    parser.add_argument(
        "--export-wide",
        type=Path,
        default=None,
        help="Export an aligned hourly wide CSV (pack weight, LCDA burn, intake, CGM, HR).",
    )
    parser.add_argument(
        "--with-weather",
        action="store_true",
        help="Include ambient temperature/RH columns from weather telemetry when using --export-wide.",
    )
    parser.add_argument(
        "--archive-snapshot",
        action="store_true",
        help="Write a self-contained output/_resolved_energy.yml snapshot for NAS archival.",
    )
    parser.add_argument(
        "--no-tef",
        action="store_true",
        help="Exclude the Thermic Effect of Food (TEF) from daily TDEE for this run.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview metabolic, scenario, or sweep results without writing output files.",
    )

    # Scenario, What-If & Sweep controls (strictly non-destructive; write under output/_scenarios/)
    parser.add_argument(
        "--what-if",
        action="store_true",
        help="Run a non-destructive counterfactual comparison against baseline using ad-hoc overrides or --scenario.",
    )
    parser.add_argument(
        "--compare",
        nargs="*",
        default=None,
        metavar="SCENARIO",
        help="Compare baseline against named scenario(s) in fuel_log.yml (omit names to compare all named scenarios).",
    )
    parser.add_argument(
        "--scenario",
        type=str,
        default=None,
        help="Named scenario from fuel_log.yml to use with --what-if or as the anchor for --sweep.",
    )
    parser.add_argument(
        "--sweep",
        type=str,
        default=None,
        metavar="PARAM=V1,V2,...",
        help=(
            "Run a 1-D numeric sensitivity sweep (e.g. 'base_weight_lb=10,12,14.4,18' or 'terrain_factor=1.0:1.5:0.1'). "
            f"Supported params: {', '.join(sorted(SWEEP_PARAM_SPECS.keys()))}."
        ),
    )
    parser.add_argument("--drop-items", nargs="+", default=None, metavar="KEY", help="Ad-hoc override: drop catalog item key(s) from carried intake.")
    parser.add_argument("--keep-items", nargs="+", default=None, metavar="KEY", help="Ad-hoc override: keep only listed carried catalog item key(s).")
    parser.add_argument("--drop-pack-events", nargs="+", default=None, metavar="KIND", help="Ad-hoc override: drop pack_events by kind (e.g. food_giveaway, trash_drop, all).")
    parser.add_argument("--base-weight-lb", type=float, default=None, help="Ad-hoc override: dry base pack weight in pounds.")
    parser.add_argument("--food-container-lb", type=float, default=None, help="Ad-hoc override: food container (RatSacks/bear can) weight in pounds.")
    parser.add_argument("--body-weight-lb", type=float, default=None, help="Ad-hoc override: athlete body weight in pounds.")
    parser.add_argument("--terrain-factor", type=float, default=None, help="Ad-hoc override: uniform terrain factor eta across all days.")
    parser.add_argument("--initial-water-l", type=float, default=None, help="Ad-hoc override: starting Day 1 water carry in liters.")
    parser.add_argument("--scale-intake", type=float, default=None, help="Ad-hoc override: multiplier applied to all carried intake items (e.g. 0.8).")


def _collect_cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    """Extract non-None ad-hoc counterfactual CLI overrides into a clean dictionary."""
    ov: dict[str, Any] = {}
    for attr, key in (
        ("drop_items", "drop_items"),
        ("keep_items", "keep_items"),
        ("drop_pack_events", "drop_pack_events"),
        ("base_weight_lb", "base_weight_lb"),
        ("food_container_lb", "food_container_lb"),
        ("body_weight_lb", "body_weight_lb"),
        ("terrain_factor", "terrain_factor"),
        ("initial_water_l", "initial_water_l"),
        ("scale_intake", "intake_scale"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            ov[key] = val
    return ov


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI arguments for ``python -m cairn_log.pipeline.energy_log``."""
    parser = argparse.ArgumentParser(
        description="Analyze trip metabolic burn (Looney LCDA), pack-weight decay, scenarios, and sweeps."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to config.yml (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", default=None, help="Trip slug under trips/ or full/NAS workspace path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    """Execute the ``cairn energy`` pipeline stage (standard, ``--what-if``, ``--compare``, or ``--sweep``)."""
    cfg = load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
    include_tef = False if getattr(args, "no_tef", False) else None
    cli_overrides = _collect_cli_overrides(args)
    want_chart = bool(getattr(args, "chart", False) or getattr(args, "chart_out", None))
    scenarios_dir = cfg.paths.output_dir / "_scenarios"

    # Mode 1: Numeric Sensitivity Sweep (--sweep)
    sweep_raw = getattr(args, "sweep", None)
    if sweep_raw:
        print("=" * 96)
        print(f"CAIRN-LOG :: ENERGY SENSITIVITY SWEEP  ({sweep_raw}, TZ={cfg.trip.tz_label}, dry_run={args.dry_run})")
        print("=" * 96)
        sweep = run_energy_sweep(
            cfg,
            sweep_spec=sweep_raw,
            base_scenario_name=getattr(args, "scenario", None),
            cli_overrides=cli_overrides or None,
            fuel_log_path=getattr(args, "fuel_log", None),
            include_tef=include_tef,
        )
        md_text = format_sweep_markdown(sweep)
        print(md_text)

        md_out = getattr(args, "output", None) or (scenarios_dir / f"energy_sweep_{sweep.param_name}.md")
        chart_out = getattr(args, "chart_out", None) or (scenarios_dir / f"energy_sweep_{sweep.param_name}.png")
        if args.dry_run:
            print(f"[DRY-RUN] Would write sweep report -> {md_out}")
            if want_chart:
                print(f"[DRY-RUN] Would render sweep chart -> {chart_out}")
            return 0

        md_out.parent.mkdir(parents=True, exist_ok=True)
        md_out.write_text(md_text, encoding="utf-8")
        print(f"[OK] Wrote sweep report -> {md_out}")
        if want_chart:
            render_sweep_chart(sweep, chart_out)
            print(f"[OK] Rendered sweep chart -> {chart_out}")
        return 0

    # Mode 2: Multi-Scenario Comparison (--compare) or Ad-Hoc Counterfactual (--what-if)
    compare_arg = getattr(args, "compare", None)
    is_what_if = bool(getattr(args, "what_if", False) or cli_overrides or getattr(args, "scenario", None))
    if compare_arg is not None or is_what_if:
        print("=" * 96)
        print(f"CAIRN-LOG :: ENERGY SCENARIO COMPARISON  (TZ={cfg.trip.tz_label}, dry_run={args.dry_run})")
        print("=" * 96)

        scenario_names: list[str] = []
        if compare_arg is not None:
            if len(compare_arg) > 0:
                scenario_names = list(compare_arg)
            else:
                spec_probe = load_fuel_log(cfg, fuel_log_path=getattr(args, "fuel_log", None))
                if spec_probe is None or not spec_probe.scenarios:
                    print("No named `scenarios:` defined in fuel_log.yml.")
                    return 0
                scenario_names = list(spec_probe.scenarios.keys())
        elif getattr(args, "scenario", None):
            scenario_names = [str(args.scenario)]

        results = run_energy_comparison(
            cfg,
            scenario_names=scenario_names or None,
            cli_overrides=cli_overrides or None,
            fuel_log_path=getattr(args, "fuel_log", None),
            include_tef=include_tef,
        )
        md_text = format_scenario_comparison_markdown(results)
        print(md_text)

        md_out = getattr(args, "output", None) or (scenarios_dir / "energy_compare.md")
        chart_out = getattr(args, "chart_out", None) or (scenarios_dir / "energy_compare.png")
        if args.dry_run:
            print(f"[DRY-RUN] Would write comparison report -> {md_out}")
            if want_chart:
                print(f"[DRY-RUN] Would render comparison chart -> {chart_out}")
            return 0

        md_out.parent.mkdir(parents=True, exist_ok=True)
        md_out.write_text(md_text, encoding="utf-8")
        print(f"[OK] Wrote comparison report -> {md_out}")
        if want_chart:
            render_comparison_chart(results, chart_out)
            print(f"[OK] Rendered comparison chart -> {chart_out}")
        return 0

    # Mode 3: Standard Canonical Run
    print("=" * 96)
    print(f"CAIRN-LOG :: ENERGY, FUELING & PACK-WEIGHT ANALYZER  (TZ={cfg.trip.tz_label}, dry_run={args.dry_run})")
    print("=" * 96)

    report = analyze_trip_energy(
        cfg,
        fuel_log_path=getattr(args, "fuel_log", None),
        include_tef=include_tef,
    )
    if report is None:
        print(f"No fuel_log.yml or matching GPX tracks found (checked {cfg.paths.fuel_log}).")
        return 0

    ath = report.spec.athlete
    tef_s = f"ON ({report.tef_fraction * 100:.0f}%)" if report.include_tef else "OFF"
    print(
        f"  Fuel log     : {report.spec.fuel_log_path} "
        f"(athlete: {ath.body_weight_lb:.1f} lb, BMR {ath.bmr_kcal_day:,.0f} kcal/d, TEF {tef_s})"
    )
    print(
        f"  Pack weight  : {report.pack_start_lb:.1f} lb start -> {report.pack_end_lb:.1f} lb exit "
        f"(peak {report.pack_peak_lb:.1f} lb)"
    )
    print(
        f"  Trip energy  : TDEE {report.total_tdee_kcal:,.0f} kcal vs. Intake {report.total_intake_kcal:,.0f} kcal "
        f"(Net {report.total_net_balance_kcal:+,.0f} kcal)"
    )
    for d in report.days:
        print(
            f"  Day {d.day_num:02d} ({d.date_str}): pack {d.pack_start_lb:4.1f}->{d.pack_end_lb:4.1f} lb | "
            f"trail {d.trail_moving_kcal + d.trail_rest_kcal:5,.0f} | TDEE {d.total_tdee_kcal:5,.0f} | "
            f"in {d.intake_kcal:5,.0f} | net {d.net_balance_kcal:+6,.0f} (cum {d.cumulative_balance_kcal:+7,.0f})"
        )

    md_out = getattr(args, "output", None) or (cfg.paths.output_dir / "energy_log.md")
    md_text = format_energy_log_markdown(report)
    chart_out = getattr(args, "chart_out", None) or (cfg.paths.output_dir / "energy_chart.png")
    wide_out = getattr(args, "export_wide", None)
    want_snap = bool(getattr(args, "archive_snapshot", False))
    snap_out = cfg.paths.output_dir / RESOLVED_ENERGY_SNAPSHOT_FILENAME

    if args.dry_run:
        print(f"\n[DRY-RUN] Would write energy log -> {md_out} ({len(md_text):,} chars)")
        if want_chart:
            print(f"[DRY-RUN] Would render energy chart -> {chart_out}")
        if wide_out is not None:
            print(f"[DRY-RUN] Would export hourly wide CSV -> {wide_out}")
        if want_snap:
            print(f"[DRY-RUN] Would save resolved energy snapshot -> {snap_out}")
        return 0

    md_out.parent.mkdir(parents=True, exist_ok=True)
    md_out.write_text(md_text, encoding="utf-8")
    print(f"\n[OK] Wrote energy log -> {md_out} ({len(md_text):,} chars)")

    if want_chart:
        render_energy_chart(report, chart_out)
        print(f"[OK] Rendered energy chart -> {chart_out}")

    if wide_out is not None:
        wx_rep = analyze_trip_weather(cfg) if getattr(args, "with_weather", False) else None
        n_rows = export_energy_wide_csv(report, wide_out, weather_report=wx_rep)
        print(f"[OK] Exported hourly wide CSV -> {wide_out} ({n_rows:,} row(s))")

    if want_snap:
        save_resolved_energy_snapshot(report, snap_out)
        print(f"[OK] Saved resolved energy snapshot -> {snap_out}")

    snap = save_resolved_config(cfg, command_name="energy")
    print(f"[OK] Config snap -> {snap}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for standalone execution."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
