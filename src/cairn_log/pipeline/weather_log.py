"""
cairn-log :: Weather & Microclimate Pipeline Stage (`cairn weather`)
====================================================================

Provides:
  - Standalone ``output/weather_log.md`` generation aligned to trip GPX tracks
  - Optional two-panel ``output/weather_chart.png`` Matplotlib visualization
  - Idempotent Govee ZIP/CSV ingestion (``--ingest`` / ``--merge-zips``) into ``shared/telemetry.sqlite``
  - Self-contained NAS slice archival (``--archive-slice``) into ``trips/<slug>/weather/``
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.weather import (
    TripWeatherReport,
    analyze_trip_weather,
    archive_weather_slice,
    ingest_weather_sources,
    merge_configured_sensor_zips,
    render_weather_log_markdown,
)


def render_weather_chart(
    report: TripWeatherReport,
    out_path: Path,
    dpi: int = 160,
) -> Path:
    """Render a two-panel Temperature (°F) & Relative Humidity (%) chart with shaded nights."""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError as exc:
        raise ImportError(
            "Weather chart rendering requires matplotlib. Install it with:\n"
            "  pip install matplotlib"
        ) from exc

    tz_lbl = report.tz_label
    fig, (ax_t, ax_rh) = plt.subplots(
        2,
        1,
        figsize=(14.0, 8.2),
        dpi=dpi,
        sharex=True,
        facecolor="#11151C",
        gridspec_kw={"height_ratios": [1.05, 1.0], "hspace": 0.14},
    )

    sensor_palette = ("#38BDF8", "#F97316", "#34D399", "#C084FC")
    for ax in (ax_t, ax_rh):
        ax.set_facecolor("#1A202C")
        for spine in ax.spines.values():
            spine.set_color("#334155")
            spine.set_linewidth(0.9)
        ax.grid(True, color="#334155", linestyle="--", linewidth=0.55, alpha=0.55)
        ax.tick_params(colors="#CBD5E1", labelsize=8.8)

    # Shade overnight camp stays and label each camp/night cleanly
    for n in report.nights:
        t0_n = n.stay_start.replace(tzinfo=None)
        t1_n = n.stay_end.replace(tzinfo=None)
        night_tint = "#312E81" if n.role_swapped else "#1E293B"
        for ax in (ax_t, ax_rh):
            ax.axvspan(t0_n, t1_n, color=night_tint, alpha=0.45, zorder=1)
        mid_t = t0_n + (t1_n - t0_n) / 2
        swap_mark = " *" if n.role_swapped else ""
        lbl_txt = f"N{n.night_num}: {n.camp_label}{swap_mark}"
        if len(lbl_txt) > 22:
            lbl_txt = lbl_txt[:20] + "…"
        ax_t.text(
            mid_t,
            0.97,
            lbl_txt,
            transform=ax_t.get_xaxis_transform(),
            color="#E2E8F0",
            fontsize=7.6,
            fontweight="bold",
            ha="center",
            va="top",
            bbox={"facecolor": "#0F172A", "edgecolor": "#475569", "alpha": 0.78, "pad": 1.6, "lw": 0.6},
            zorder=8,
        )

    # Plot sensor traces (strip tzinfo after localizing so matplotlib displays true local clock!)
    for idx, src in enumerate(report.sources):
        sid = src.config.id
        samples = report.trip_samples.get(sid) or ()
        if not samples:
            continue
        color = sensor_palette[idx % len(sensor_palette)]
        xs = [s.ts_local.replace(tzinfo=None) for s in samples]
        ts = [s.temp_f for s in samples]
        rhs = [s.rh_pct for s in samples]
        lbl = f"{src.config.id.upper()}: {src.config.name}"
        ax_t.plot(xs, ts, color=color, linewidth=1.35, alpha=0.92, label=lbl, zorder=4)
        ax_rh.plot(xs, rhs, color=color, linewidth=1.35, alpha=0.92, label=lbl, zorder=4)

        # Annotate trip min/max temperature & max RH
        ext = report.trip_extremes.get(sid)
        if ext is not None:
            ax_t.scatter(
                [ext.temp_min_ts.replace(tzinfo=None), ext.temp_max_ts.replace(tzinfo=None)],
                [ext.temp_min_f, ext.temp_max_f],
                s=34,
                facecolor=color,
                edgecolor="#FFFFFF",
                linewidth=0.9,
                zorder=6,
            )
            ax_t.annotate(
                f"{ext.temp_min_f:.1f}°F ({sid.upper()})",
                xy=(ext.temp_min_ts.replace(tzinfo=None), ext.temp_min_f),
                xytext=(0, -14 if idx == 0 else -24),
                textcoords="offset points",
                color=color,
                fontsize=7.8,
                fontweight="bold",
                ha="center",
                zorder=9,
            )
            ax_t.annotate(
                f"{ext.temp_max_f:.1f}°F ({sid.upper()})",
                xy=(ext.temp_max_ts.replace(tzinfo=None), ext.temp_max_f),
                xytext=(0, 8 if idx == 0 else 16),
                textcoords="offset points",
                color=color,
                fontsize=7.8,
                fontweight="bold",
                ha="center",
                zorder=9,
            )
            ax_rh.scatter(
                [ext.rh_max_ts.replace(tzinfo=None)],
                [ext.rh_max_pct],
                s=34,
                facecolor=color,
                edgecolor="#FFFFFF",
                linewidth=0.9,
                zorder=6,
            )
            ax_rh.annotate(
                f"{ext.rh_max_pct:.1f}% ({sid.upper()})",
                xy=(ext.rh_max_ts.replace(tzinfo=None), ext.rh_max_pct),
                xytext=(0, 7),
                textcoords="offset points",
                color=color,
                fontsize=7.8,
                fontweight="bold",
                ha="center",
                zorder=9,
            )

    # Comfortable y-axis padding so night pills and extreme annotations never collide
    t_lo, t_hi = ax_t.get_ylim()
    t_pad = max(7.0, (t_hi - t_lo) * 0.16)
    ax_t.set_ylim(t_lo - t_pad * 1.1, t_hi + t_pad * 1.75)
    ax_t.set_ylabel("Temperature (°F)", color="#F8FAFC", fontsize=9.8, fontweight="bold")

    ax_rh.set_ylim(0, 108)
    ax_rh.set_ylabel("Relative Humidity (%)", color="#F8FAFC", fontsize=9.8, fontweight="bold")
    ax_rh.set_xlabel(f"Local Time ({tz_lbl})  —  Shaded bands = Camp stays (* = inside/outside sensor role swap)", color="#CBD5E1", fontsize=9.0)

    ax_rh.xaxis.set_major_locator(mdates.DayLocator())
    ax_rh.xaxis.set_major_formatter(mdates.DateFormatter("%a %b %d"))
    ax_rh.xaxis.set_minor_locator(mdates.HourLocator(byhour=[6, 12, 18]))

    cal_note = ""
    if report.calibration is not None:
        c = report.calibration
        cal_note = f"  |  Home cal ({c.sensor_a_id.upper()}−{c.sensor_b_id.upper()}): {c.median_dt_f:+.2f}°F, {c.median_drh_pct:+.2f}% RH"
    fig.suptitle(
        f"Weather & Microclimate Telemetry — {report.trip_name}",
        color="#F8FAFC",
        fontsize=13.5,
        fontweight="bold",
        y=0.972,
    )
    fig.text(
        0.5,
        0.930,
        f"{report.trip_start:%Y-%m-%d %H:%M} – {report.trip_end:%Y-%m-%d %H:%M} {tz_lbl}{cal_note}",
        color="#CBD5E1",
        fontsize=9.2,
        ha="center",
    )
    handles, labels = ax_t.get_legend_handles_labels()
    if handles:
        fig.legend(
            handles,
            labels,
            loc="upper center",
            bbox_to_anchor=(0.5, 0.908),
            ncol=len(handles),
            frameon=False,
            labelcolor="#F8FAFC",
            fontsize=8.8,
            columnspacing=2.2,
        )

    fig.subplots_adjust(left=0.07, right=0.97, top=0.858, bottom=0.10)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=dpi, facecolor=fig.get_facecolor())
    plt.close(fig)
    return out_path


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``weather`` subcommand arguments onto ``parser``."""
    parser.add_argument(
        "--ingest",
        "--merge-zips",
        dest="merge_zips",
        action="store_true",
        help="Ingest Govee .zip (and optional --import-csv) files into shared/telemetry.sqlite (SHA-256 deduplicated).",
    )
    parser.add_argument(
        "--source",
        "--zip",
        dest="zip_paths",
        type=Path,
        nargs="+",
        default=None,
        help="Explicit .zip or .csv path(s) to ingest when using --ingest / --merge-zips.",
    )
    parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Optional explicit device_id when ingesting a single --source / --zip file.",
    )
    parser.add_argument(
        "--import-csv",
        action="store_true",
        help="Also auto-discover and import legacy shared/thermo_hygro_*.csv files into shared/telemetry.sqlite.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-ingest files even if their SHA-256 hash is already recorded in ingest_log.",
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=None,
        help="Legacy option: explicit destination .csv path when merging a single --zip archive to CSV.",
    )
    parser.add_argument(
        "--chart",
        action="store_true",
        help="Also render a two-panel Temperature/RH chart (output/weather_chart.png).",
    )
    parser.add_argument(
        "--chart-out",
        type=Path,
        default=None,
        help="Override destination path for --chart (default: output/weather_chart.png).",
    )
    parser.add_argument(
        "--archive-slice",
        action="store_true",
        help="Copy a compact trip + calibration CSV slice into trips/<slug>/weather/ for NAS archival.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Override weather_log.md output path (default: output/weather_log.md).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview merges, analysis, or archive slices without writing files.",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI options for weather analysis & zip merging."""
    parser = argparse.ArgumentParser(
        description="Analyze thermo-hygrometer CSVs, generate weather_log.md & charts, or merge Govee ZIP exports."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Execute ``cairn weather`` (ZIP merging, weather_log.md, optional chart, and archive slice)."""
    merge_only = bool(getattr(args, "merge_zips", False)) and not (
        bool(getattr(args, "chart", False))
        or bool(getattr(args, "archive_slice", False))
        or getattr(args, "output", None) is not None
    )

    if cfg is None:
        try:
            cfg = load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
        except (ValueError, FileNotFoundError):
            if merge_only:
                cfg = load_config(getattr(args, "config", None), trip=None, allow_auto_trip=False)
            else:
                raise

    print("=" * 96)
    print(f"CAIRN-LOG :: WEATHER & MICROCLIMATE ANALYZER  (TZ={cfg.trip.tz_label}, dry_run={args.dry_run})")
    print("=" * 96)

    if getattr(args, "merge_zips", False):
        target_csv = getattr(args, "target", None)
        zip_paths = getattr(args, "zip_paths", None)
        device_id = getattr(args, "device", None)
        import_csvs = bool(getattr(args, "import_csv", False))
        force = bool(getattr(args, "force", False))

        if target_csv is not None:
            merged = merge_configured_sensor_zips(
                cfg,
                zip_paths=zip_paths,
                target_csv=target_csv,
                dry_run=args.dry_run,
            )
        else:
            merged = ingest_weather_sources(
                cfg,
                source_paths=zip_paths,
                device_id=device_id,
                import_csvs=import_csvs,
                force=force,
                dry_run=args.dry_run,
            )

        if not merged:
            print(f"No matching thermo_hygro_*.zip archives found in {cfg.paths.shared_weather_dir}.")
        else:
            for r in merged:
                span = f"{r.first_timestamp} -> {r.last_timestamp}" if r.first_timestamp else "empty"
                if r.skipped_by_hash:
                    print(
                        f"  [SKIP] {r.source_path.name} -> {r.target_path} "
                        f"(already ingested; {r.total_rows:,} rows; {span}; pass --force to re-import)"
                    )
                else:
                    prefix = "[DRY-RUN]" if r.dry_run else "[OK]"
                    devs_s = f" [{','.join(r.device_ids)}]" if r.device_ids else ""
                    print(
                        f"  {prefix} {r.source_path.name}{devs_s} -> {r.target_path} "
                        f"({r.chunks_merged} chunk(s), +{r.new_rows:,} new, {r.duplicate_rows:,} dup -> {r.total_rows:,} total; {span})"
                    )
        if merge_only:
            return 0

    report = analyze_trip_weather(cfg)
    if report is None:
        print(
            "No matching thermo-hygrometer CSV data found for this trip's GPX tracks "
            f"(checked {cfg.paths.weather_dir}, {cfg.paths.telemetry_db}, and {cfg.paths.shared_weather_dir})."
        )
        return 0

    for src in report.sources:
        st = report.trip_extremes[src.config.id]
        print(
            f"  Sensor {src.config.id.upper()} ({src.config.name:<18}): {src.path} ({src.scope}) | "
            f"{st.sample_count:,} min | T {st.temp_min_f:.1f}–{st.temp_max_f:.1f}°F | RH {st.rh_min_pct:.1f}–{st.rh_max_pct:.1f}%"
        )
    if report.calibration is not None:
        c = report.calibration
        print(
            f"  Calibration  : {c.start_date} – {c.end_date} ({c.source}, n={c.sample_count:,}) | "
            f"median ({c.sensor_a_id.upper()}−{c.sensor_b_id.upper()}) = "
            f"{c.median_dt_f:+.2f}°F, {c.median_drh_pct:+.2f}% RH, {c.median_dah_g_m3:+.2f} g/m³"
        )
    if report.nights:
        print("\nNIGHT-BY-NIGHT PLACEMENT AUDIT")
        for n in report.nights:
            dah_s = f"ΔAH={n.deep_sleep_dah_cal_g_m3:+.2f} g/m³" if n.deep_sleep_dah_cal_g_m3 is not None else "single-sensor"
            print(f"  Night {n.night_num} ({n.evening_date} -> {n.morning_date}) {n.camp_label:<22} | {dah_s:<15} | {n.role_label}")

    md_out = getattr(args, "output", None) or (cfg.paths.output_dir / "weather_log.md")
    md_text = render_weather_log_markdown(report)
    if args.dry_run:
        print(f"\n[DRY-RUN] Would write weather log -> {md_out} ({len(md_text):,} chars)")
    else:
        md_out.parent.mkdir(parents=True, exist_ok=True)
        md_out.write_text(md_text, encoding="utf-8")
        print(f"\n[OK] Wrote weather log -> {md_out} ({len(md_text):,} chars)")

    if getattr(args, "chart", False):
        chart_out = getattr(args, "chart_out", None) or (cfg.paths.output_dir / "weather_chart.png")
        if args.dry_run:
            print(f"[DRY-RUN] Would render weather chart -> {chart_out}")
        else:
            render_weather_chart(report, chart_out)
            print(f"[OK] Rendered weather chart -> {chart_out}")

    if getattr(args, "archive_slice", False):
        sliced = archive_weather_slice(cfg, report, dry_run=args.dry_run)
        for dst, cnt in sliced:
            prefix = "[DRY-RUN]" if args.dry_run else "[OK]"
            print(f"{prefix} Archived CSV slice -> {dst} ({cnt:,} row(s))")

    if not args.dry_run:
        snap = save_resolved_config(cfg, command_name="weather")
        print(f"[OK] Config snap -> {snap}")

    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.weather_log``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
