"""
cairn-log :: Energy, Fueling & Pack-Weight Pipeline Stage (`cairn energy`)
==========================================================================

CLI stage providing:
  - Looney LCDA metabolic burn, instantaneous pack-weight burndown, and daily
    caloric/macro balance reports written to ``output/energy_log.md``.
  - Optional 3-panel Matplotlib visualization (``output/energy_chart.png``):
    pack-weight decay, daily TDEE vs. intake & cumulative balance, and hourly
    metabolic burn overlaid with CGM or HR when available.
  - Self-contained resolved energy snapshot archival (``--archive-snapshot``)
    and aligned hourly wide CSV export (``--export-wide``).

Runnable via ``cairn energy`` or ``python -m cairn_log.pipeline.energy_log``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from cairn_log.config import DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.energy import (
    TripEnergyReport,
    analyze_trip_energy,
    export_energy_wide_csv,
    format_energy_log_markdown,
    save_resolved_energy_snapshot,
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
        help="Output path for standalone energy_log.md (default: output/energy_log.md).",
    )
    parser.add_argument(
        "--chart",
        action="store_true",
        help="Render 3-panel pack-weight, daily balance, and hourly burn/CGM chart (output/energy_chart.png).",
    )
    parser.add_argument(
        "--chart-out",
        type=Path,
        default=None,
        help="Custom output path for the rendered energy chart PNG (implies --chart).",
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
        help="Preview metabolic & pack-weight calculations without writing output files.",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI arguments for ``python -m cairn_log.pipeline.energy_log``."""
    parser = argparse.ArgumentParser(
        description="Analyze trip metabolic burn (Looney LCDA), pack-weight decay, and energy balance."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to config.yml (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", default=None, help="Trip slug under trips/ or full/NAS workspace path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    """Execute the ``cairn energy`` pipeline stage."""
    cfg = load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
    include_tef = False if getattr(args, "no_tef", False) else None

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
    want_chart = bool(getattr(args, "chart", False) or getattr(args, "chart_out", None))
    chart_out = getattr(args, "chart_out", None) or (cfg.paths.output_dir / "energy_chart.png")
    wide_out = getattr(args, "export_wide", None)
    want_snap = bool(getattr(args, "archive_snapshot", False))
    snap_out = cfg.paths.output_dir / "_resolved_energy.yml"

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

    snap = save_resolved_config(cfg)
    print(f"[OK] Config snap -> {snap}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for standalone execution."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
