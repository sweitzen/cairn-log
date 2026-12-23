"""
cairn-log :: Biometrics, CGM & Movement Pipeline Stage (`cairn biometrics`)
===========================================================================

CLI stage providing:
  - Idempotent SHA-256 ingestion (``--ingest``) of Google Fit ``.zip``,
    Abbott LibreView CGM ``.csv`` (with ``Timeline.json`` / ``--tz-window``
    timezone resolution), and Garmin Fenix ``.fit``/``.zip`` files into
    ``shared/telemetry.sqlite``.
  - Standalone ``output/biometrics_log.md`` generation aligned to trip GPX tracks.
  - Optional Matplotlib ``output/biometrics_chart.png`` (hourly steps with
    automatic HR and CGM panels when present).
  - Self-contained NAS CSV slice archival (``--archive-slice``), Garmin GPX 1.1
    export (``--export-gpx``), and aligned wide CSV export (``--export-wide``).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.biometrics import (
    TripBiometricsReport,
    analyze_trip_biometrics,
    archive_biometrics_slice,
    export_garmin_gpx_for_trip,
    export_wide_trip_csv,
    ingest_biometrics_sources,
    parse_tz_window_cli_spec,
    render_biometrics_log_markdown,
)
from cairn_log.core.telemetry_db import utc_ms_to_dt


def render_biometrics_chart(
    report: TripBiometricsReport,
    out_path: Path,
    dpi: int = 160,
) -> Path:
    """Render an hourly step-volume & active-cadence chart (plus optional HR panel)."""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError as exc:
        raise ImportError(
            "Biometrics chart rendering requires matplotlib. Install it with:\n"
            "  pip install matplotlib"
        ) from exc

    tz_lbl = report.tz_label
    has_hr = any(r.hr_avg_bpm is not None for r in report.hourly_rows)
    has_cgm = bool(report.resolved_glucose)
    n_panels = 1 + (1 if has_hr else 0) + (1 if has_cgm else 0)
    fig_h = {1: 4.8, 2: 7.6, 3: 10.2}[n_panels]

    fig, axes = plt.subplots(
        n_panels,
        1,
        figsize=(14.0, fig_h),
        dpi=dpi,
        sharex=True,
        facecolor="#11151C",
        gridspec_kw={"hspace": 0.15} if n_panels > 1 else None,
    )
    ax_list = [axes] if n_panels == 1 else list(axes)
    ax_steps = ax_list[0]

    for ax in ax_list:
        ax.set_facecolor("#1A202C")
        for spine in ax.spines.values():
            spine.set_color("#334155")
            spine.set_linewidth(0.9)
        ax.grid(True, color="#334155", linestyle="--", linewidth=0.55, alpha=0.55)
        ax.tick_params(colors="#CBD5E1", labelsize=8.8)

    for d in report.days:
        t0 = d.start_local.replace(tzinfo=None)
        t1 = d.end_local.replace(tzinfo=None)
        for ax in ax_list:
            ax.axvspan(t0, t1, color="#1E3A5F", alpha=0.35, zorder=1)
        mid = t0 + (t1 - t0) / 2
        ax_steps.text(
            mid,
            0.97,
            f"D{d.day_num}: {d.day_total_steps:,}",
            transform=ax_steps.get_xaxis_transform(),
            color="#E2E8F0",
            fontsize=7.8,
            fontweight="bold",
            ha="center",
            va="top",
            bbox={"facecolor": "#0F172A", "edgecolor": "#475569", "alpha": 0.80, "pad": 1.6, "lw": 0.6},
            zorder=8,
        )

    xs = [r.hour_local.replace(tzinfo=None) for r in report.hourly_rows]
    ys = [r.steps for r in report.hourly_rows]
    colors = ["#38BDF8" if r.phase == "trail" else "#64748B" for r in report.hourly_rows]
    ax_steps.bar(xs, ys, width=0.036, align="edge", color=colors, edgecolor="#0F172A", linewidth=0.3, zorder=4)
    ax_steps.set_ylabel("Steps / Hour", color="#F8FAFC", fontsize=9.8, fontweight="bold")
    y_hi = max(ys) if ys else 1000
    ax_steps.set_ylim(0, max(500.0, y_hi * 1.24))

    next_ax_idx = 1
    if has_hr:
        ax_hr = ax_list[next_ax_idx]
        next_ax_idx += 1
        hr_xs = [r.hour_local.replace(tzinfo=None) for r in report.hourly_rows if r.hr_avg_bpm is not None]
        hr_avg = [r.hr_avg_bpm for r in report.hourly_rows if r.hr_avg_bpm is not None]
        hr_max = [r.hr_max_bpm for r in report.hourly_rows if r.hr_avg_bpm is not None]
        ax_hr.plot(hr_xs, hr_avg, color="#F97316", linewidth=1.6, label="Hourly Avg HR", zorder=5)
        ax_hr.plot(hr_xs, hr_max, color="#EF4444", linewidth=1.0, linestyle=":", alpha=0.8, label="Hourly Max HR", zorder=4)
        ax_hr.set_ylabel("Heart Rate (bpm)", color="#F8FAFC", fontsize=9.8, fontweight="bold")
        ax_hr.legend(loc="upper right", frameon=False, labelcolor="#F8FAFC", fontsize=8.5)

    if has_cgm:
        ax_cgm = ax_list[next_ax_idx]
        trip_tz = report.trip_start.tzinfo
        cgm_xs = [utc_ms_to_dt(g.ts_ms, trip_tz).replace(tzinfo=None) for g in report.resolved_glucose]
        cgm_ys = [g.value for g in report.resolved_glucose]
        ax_cgm.axhspan(70.0, 180.0, color="#22C55E", alpha=0.14, zorder=2, label="Target (70–180)")
        ax_cgm.axhline(350.0, color="#F59E0B", linestyle="--", linewidth=0.95, alpha=0.85, zorder=3, label="350 mg/dL")
        ax_cgm.plot(cgm_xs, cgm_ys, color="#38BDF8", linewidth=1.25, label="CGM Glucose", zorder=5)
        over_xs = [x for x, y in zip(cgm_xs, cgm_ys) if y > 350.0]
        over_ys = [y for y in cgm_ys if y > 350.0]
        if over_xs:
            ax_cgm.scatter(over_xs, over_ys, color="#EF4444", s=10, zorder=6, label=">350 mg/dL")
        ax_cgm.set_ylabel("Glucose (mg/dL)", color="#F8FAFC", fontsize=9.8, fontweight="bold")
        ax_cgm.set_ylim(40.0, max(220.0, max(cgm_ys) * 1.08))
        ax_cgm.legend(loc="upper right", ncol=4, frameon=False, labelcolor="#F8FAFC", fontsize=8.2)

    ax_bot = ax_list[-1]
    ax_bot.set_xlabel(
        f"Local Time ({tz_lbl})  —  Blue bars = On-trail GPX hours | Slate bars = Camp/off-track hours",
        color="#CBD5E1",
        fontsize=9.0,
    )
    ax_bot.xaxis.set_major_locator(mdates.DayLocator())
    ax_bot.xaxis.set_major_formatter(mdates.DateFormatter("%a %b %d"))
    ax_bot.xaxis.set_minor_locator(mdates.HourLocator(byhour=[6, 12, 18]))

    fig.suptitle(
        f"Biometrics & Movement Telemetry — {report.trip_name}",
        color="#F8FAFC",
        fontsize=13.2,
        fontweight="bold",
        y=0.97,
    )
    fig.text(
        0.5,
        0.915 if n_panels == 1 else 0.93,
        f"Total: {report.total_trip_steps:,} steps ({report.total_trail_steps:,} trail / {report.total_off_trail_steps:,} camp) | sources: {', '.join(report.sources_used)}",
        color="#CBD5E1",
        fontsize=9.0,
        ha="center",
    )
    fig.subplots_adjust(left=0.075, right=0.97, top=0.86, bottom=0.14 if n_panels == 1 else 0.10)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=dpi, facecolor=fig.get_facecolor())
    plt.close(fig)
    return out_path


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``biometrics`` subcommand arguments onto ``parser``."""
    parser.add_argument(
        "--ingest",
        action="store_true",
        help="Ingest Google Fit .zip, LibreView CGM .csv, and Garmin .fit/.zip files into shared/telemetry.sqlite.",
    )
    parser.add_argument(
        "--source",
        "--zip",
        dest="source_paths",
        type=Path,
        nargs="+",
        default=None,
        help="Explicit file/archive path(s) to ingest when using --ingest.",
    )
    parser.add_argument(
        "--tz-window",
        dest="tz_windows",
        action="append",
        default=None,
        metavar="START..END=TZ",
        help=(
            "Repeatable travel timezone window override for LibreView CSV wall-clock timestamps "
            "(e.g., --tz-window '2026-11-21 06:55..2026-11-30 11:45=America/Phoenix')."
        ),
    )
    parser.add_argument(
        "--no-timeline-tz",
        action="store_true",
        help="Disable automatic travel timezone window inference from shared/Timeline.json during LibreView ingest.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-ingest files even if their SHA-256 hash is already recorded in ingest_log.",
    )
    parser.add_argument(
        "--chart",
        action="store_true",
        help="Also render an hourly step/HR chart (output/biometrics_chart.png).",
    )
    parser.add_argument(
        "--chart-out",
        type=Path,
        default=None,
        help="Override destination path for --chart (default: output/biometrics_chart.png).",
    )
    parser.add_argument(
        "--archive-slice",
        action="store_true",
        help="Export compact UTC CSV slices into trips/<slug>/biometrics/ for NAS archival.",
    )
    parser.add_argument(
        "--export-wide",
        type=Path,
        default=None,
        metavar="CSV_PATH",
        help="Export an on-demand aligned Fenix-9-schema wide CSV across the trip span.",
    )
    parser.add_argument(
        "--freq",
        type=str,
        default="1min",
        help="Resampling frequency for --export-wide (e.g., 1min, 5min, 15min, 1h; default: 1min).",
    )
    parser.add_argument(
        "--with-weather",
        action="store_true",
        help="Join UTC weather_samples columns onto --export-wide output when available.",
    )
    parser.add_argument(
        "--export-gpx",
        action="store_true",
        help="Export GPS + barometric tracks from Garmin .FIT files into trips/<slug>/gpx/fenix-*.gpx.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Override biometrics_log.md output path (default: output/biometrics_log.md).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview ingestion, analysis, slices, or exports without writing files.",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI options for biometrics ingestion & trip analysis."""
    parser = argparse.ArgumentParser(
        description="Ingest Google Fit / Fenix biometrics into telemetry.sqlite and analyze trip movement."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Execute ``cairn biometrics`` (ingestion, biometrics_log.md, chart, archive slice, wide export)."""
    ingest_only = bool(getattr(args, "ingest", False)) and not (
        bool(getattr(args, "chart", False))
        or bool(getattr(args, "archive_slice", False))
        or bool(getattr(args, "export_gpx", False))
        or getattr(args, "export_wide", None) is not None
        or getattr(args, "output", None) is not None
    )

    if cfg is None:
        try:
            cfg = load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
        except (ValueError, FileNotFoundError):
            if ingest_only:
                cfg = load_config(getattr(args, "config", None), trip=None, allow_auto_trip=False)
            else:
                raise

    print("=" * 96)
    print(f"CAIRN-LOG :: BIOMETRICS & MOVEMENT ANALYZER  (TZ={cfg.trip.tz_label}, dry_run={args.dry_run})")
    print("=" * 96)

    if getattr(args, "ingest", False):
        raw_tz_specs = getattr(args, "tz_windows", None) or []
        cli_tz_windows = [parse_tz_window_cli_spec(s) for s in raw_tz_specs]
        use_tl_tz = False if getattr(args, "no_timeline_tz", False) else None
        ingested = ingest_biometrics_sources(
            cfg,
            source_paths=getattr(args, "source_paths", None),
            force=bool(getattr(args, "force", False)),
            dry_run=args.dry_run,
            tz_windows=cli_tz_windows or None,
            use_timeline_tz=use_tl_tz,
        )
        if not ingested:
            print(
                f"No matching Google Fit .zip, LibreView .csv, or Garmin .fit files found in {cfg.paths.shared_biometrics_dir}."
            )
        else:
            for r in ingested:
                span = f"{r.first_timestamp} -> {r.last_timestamp}" if r.first_timestamp else "empty"
                if r.skipped_by_hash:
                    print(
                        f"  [SKIP] {r.source_path.name} -> {r.target_db} "
                        f"(already ingested; pass --force to re-import; {span})"
                    )
                else:
                    prefix = "[DRY-RUN]" if r.dry_run else "[OK]"
                    tz_bit = f"; tz_windows: {r.tz_windows_summary}" if r.tz_windows_summary else ""
                    print(
                        f"  {prefix} {r.source_path.name} [{r.adapter}] -> {r.target_db} "
                        f"(steps +{r.step_rows_new:,}, samples +{r.sample_rows_new:,}, sleep +{r.sleep_rows_new:,}; {span}{tz_bit})"
                    )
        if ingest_only:
            return 0

    if getattr(args, "export_gpx", False):
        gpx_exported = export_garmin_gpx_for_trip(
            cfg,
            source_paths=getattr(args, "source_paths", None),
            dry_run=args.dry_run,
        )
        if not gpx_exported:
            print("No Garmin .FIT tracks with GPS coordinates found to export.")
        else:
            for gp in gpx_exported:
                prefix = "[DRY-RUN]" if args.dry_run else "[OK]"
                print(f"  {prefix} Exported Fenix GPX track -> {gp}")

    report = analyze_trip_biometrics(cfg)
    if report is None:
        print(
            "No matching biometrics data found for this trip's GPX tracks "
            f"(checked {cfg.paths.biometrics_dir} and {cfg.paths.telemetry_db})."
        )
        return 0

    print(
        f"  Store        : {report.store.path} ({report.store.scope} | sources: {', '.join(report.sources_used)})"
    )
    print(
        f"  Trip totals  : {report.total_trip_steps:,} steps "
        f"({report.total_trail_steps:,} on-trail / {report.total_off_trail_steps:,} camp & off-track)"
    )
    for d in report.days:
        cad_s = f"{d.avg_active_cadence_spm:.0f} spm" if d.avg_active_cadence_spm is not None else "n/a"
        str_s = f"{d.effective_stride_ft:.2f} ft/step" if d.effective_stride_ft is not None else "n/a"
        cgm_bit = (
            f" | CGM {d.glucose_avg_mg_dl:.0f} ({d.glucose_min_mg_dl:.0f}-{d.glucose_max_mg_dl:.0f})"
            if d.glucose_avg_mg_dl is not None
            else ""
        )
        print(
            f"  Day {d.day_num:02d} ({d.date_str}): {d.day_total_steps:>6,} steps "
            f"({d.trail_steps:>6,} trail / {d.off_trail_steps:>5,} camp) | "
            f"act {d.step_active_min:>4.0f}m / rest {d.step_rest_min:>4.0f}m | {cad_s:<7} | {str_s}{cgm_bit}"
        )

    md_out = getattr(args, "output", None) or (cfg.paths.output_dir / "biometrics_log.md")
    md_text = render_biometrics_log_markdown(report)
    if args.dry_run:
        print(f"\n[DRY-RUN] Would write biometrics log -> {md_out} ({len(md_text):,} chars)")
    else:
        md_out.parent.mkdir(parents=True, exist_ok=True)
        md_out.write_text(md_text, encoding="utf-8")
        print(f"\n[OK] Wrote biometrics log -> {md_out} ({len(md_text):,} chars)")

    if getattr(args, "chart", False):
        chart_out = getattr(args, "chart_out", None) or (cfg.paths.output_dir / "biometrics_chart.png")
        if args.dry_run:
            print(f"[DRY-RUN] Would render biometrics chart -> {chart_out}")
        else:
            render_biometrics_chart(report, chart_out)
            print(f"[OK] Rendered biometrics chart -> {chart_out}")

    if getattr(args, "archive_slice", False):
        sliced = archive_biometrics_slice(cfg, report, dry_run=args.dry_run)
        for dst, cnt in sliced:
            prefix = "[DRY-RUN]" if args.dry_run else "[OK]"
            print(f"{prefix} Archived CSV slice -> {dst} ({cnt:,} row(s))")

    wide_out = getattr(args, "export_wide", None)
    if wide_out is not None:
        freq = str(getattr(args, "freq", "1min"))
        with_wx = bool(getattr(args, "with_weather", False))
        nrows = export_wide_trip_csv(
            cfg,
            report,
            out_csv=wide_out,
            freq=freq,
            include_weather=with_wx,
            dry_run=args.dry_run,
        )
        prefix = "[DRY-RUN]" if args.dry_run else "[OK]"
        print(f"{prefix} Exported aligned wide CSV ({freq}) -> {wide_out} ({nrows:,} row(s))")

    if not args.dry_run:
        snap = save_resolved_config(cfg, command_name="biometrics")
        print(f"[OK] Config snap -> {snap}")

    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.biometrics_log``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
