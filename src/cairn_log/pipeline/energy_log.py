"""
cairn-log :: Energy Balance, Scenario & Parameter Sweep Stage (`energy_log.py`)
===============================================================================

Implements ``cairn energy`` along with nested ``cairn energy scenario`` and
``cairn energy sweep`` subcommands. Writes durable resolved energy snapshots to
``trips/<slug>/energy/resolved_energy.yml`` (keeping ``output/`` disposable).
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig, save_resolved_config
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.energy import analyze_trip_energy, save_resolved_energy_snapshot
from cairn_log.core.energy_scenarios import (
    run_parameter_sweep,
    run_scenario_comparison,
)
from cairn_log.core.gpx_io import load_filtered_gpx_tracks, load_gpx_dir_resolved
from cairn_log.domain.constants import RESOLVED_ENERGY_FILENAME, TRIP_LOCK_FILENAME
from cairn_log.renderers.charts import (
    render_energy_chart,
    render_parameter_sweep_chart,
    render_scenario_comparison_chart,
)
from cairn_log.renderers.markdown_reports import (
    format_energy_log_markdown,
    format_parameter_sweep_markdown,
    format_scenario_comparison_markdown,
)
from cairn_log.renderers.telemetry_exports import export_wide_energy_csv


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags and nested ``scenario`` / ``sweep`` subcommands for ``cairn energy``."""
    parser.add_argument("--day", nargs="+", default=None, help="Filter analysis to specific day number(s) or YYYY-MM-DD date(s).")
    parser.add_argument("--all", action="store_true", help="Analyze all discovered GPX dates (overriding trip.default_days).")
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override GPX directory.")
    parser.add_argument("--fuel-log", type=Path, default=None, help="Override fuel_log.yml path.")
    parser.add_argument("--out", type=Path, default=None, help="Output Markdown energy report path.")
    parser.add_argument("--csv-out", type=Path, default=None, help="Optional wide hourly energy CSV path.")
    parser.add_argument("--chart-out", type=Path, default=None, help="Output PNG energy chart path.")
    parser.add_argument(
        "--chart",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable or disable 3-panel energy PNG chart rendering.",
    )
    parser.add_argument(
        "--tef",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include or omit Thermic Effect of Food (~10%% of intake kcal) in TDEE.",
    )
    parser.add_argument(
        "--archive-slice",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Write durable resolved energy snapshot to trips/<slug>/energy/resolved_energy.yml.",
    )

    sub = parser.add_subparsers(dest="energy_cmd", metavar="{scenario,sweep}")

    sc = sub.add_parser(
        "scenario",
        help="Compare counterfactual pack/body/terrain/ration scenarios against baseline.",
    )
    sc.add_argument("--day", dest="sub_day", nargs="+", default=None, help="Filter scenario evaluation to specific day number(s) or YYYY-MM-DD date(s).")
    sc.add_argument("--all-days", action="store_true", help="Evaluate scenarios across all discovered GPX dates (overriding trip.default_days).")
    sc.add_argument("--name", action="append", default=None, help="Named scenario key from fuel_log.yml (repeatable).")
    sc.add_argument("--all", dest="compare_all", action="store_true", help="Compare all named scenarios defined in fuel_log.yml.")
    sc.add_argument("--pack-weight-lb", type=float, default=None, help="Override dry base pack weight in lb.")
    sc.add_argument("--pack-delta-lb", type=float, default=None, help="Additive delta to dry base pack weight in lb.")
    sc.add_argument("--body-weight-lb", type=float, default=None, help="Counterfactual athlete body weight in lb.")
    sc.add_argument("--terrain-factor", type=float, default=None, help="Counterfactual Pandolf/LCDA terrain factor eta.")
    sc.add_argument("--intake-scale", type=float, default=None, help="Multiplicative scale factor on daily ration intake.")
    sc.add_argument("--water-carry-l", type=float, default=None, help="Override initial carried water in liters.")
    sc.add_argument("--label", default=None, help="Custom display label for ad-hoc CLI counterfactual overlay.")
    sc.add_argument("--fuel-log", type=Path, default=None, help="Override fuel_log.yml path.")
    sc.add_argument("--tef", action=argparse.BooleanOptionalAction, default=None, help="Include or omit TEF.")
    sc.add_argument("--out", type=Path, default=None, help="Output Markdown scenario comparison report path.")
    sc.add_argument("--chart-out", type=Path, default=None, help="Output PNG scenario comparison chart path.")
    sc.add_argument("--chart", action=argparse.BooleanOptionalAction, default=True, help="Render scenario comparison chart.")

    sw = sub.add_parser(
        "sweep",
        help="Run a 1-D sensitivity sweep (e.g. --param pack_delta_lb=-15:20:5).",
    )
    sw.add_argument("--day", dest="sub_day", nargs="+", default=None, help="Filter sweep evaluation to specific day number(s) or YYYY-MM-DD date(s).")
    sw.add_argument("--all", dest="sub_all_days", action="store_true", help="Evaluate sweep across all discovered GPX dates (overriding trip.default_days).")
    sw.add_argument(
        "--param",
        required=True,
        metavar="PARAM=START:STOP:STEP",
        help="Parameter sweep specification (base_weight_lb/pack_weight_lb, pack_delta_lb, body_weight_lb, terrain_factor, intake_scale, initial_water_l/water_carry_l, food_container_lb).",
    )
    sw.add_argument("--fuel-log", type=Path, default=None, help="Override fuel_log.yml path.")
    sw.add_argument("--tef", action=argparse.BooleanOptionalAction, default=None, help="Include or omit TEF.")
    sw.add_argument("--out", type=Path, default=None, help="Output Markdown sweep report path.")
    sw.add_argument("--chart-out", type=Path, default=None, help="Output PNG sweep chart path.")
    sw.add_argument("--chart", action=argparse.BooleanOptionalAction, default=True, help="Render parameter sweep chart.")


def _run_scenario(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn energy scenario`` comparison and optional PNG chart."""
    adhoc: dict[str, Any] = {}
    for attr_key in ("pack_weight_lb", "pack_delta_lb", "body_weight_lb", "terrain_factor", "intake_scale", "water_carry_l"):
        val = getattr(args, attr_key, None)
        if val is not None:
            adhoc[attr_key] = float(val)

    fuel_path = Path(args.fuel_log).resolve() if args.fuel_log else None
    eff_day = getattr(args, "sub_day", None) or getattr(args, "day", None)
    eff_all_days = bool(getattr(args, "all_days", False) or getattr(args, "all", False))
    results = run_scenario_comparison(
        cfg,
        scenario_names=args.name,
        compare_all=bool(getattr(args, "compare_all", False)),
        adhoc_overlay=adhoc if adhoc else None,
        adhoc_label=args.label or "What-If Scenario",
        fuel_log_path=fuel_path,
        include_tef=args.tef,
        day_args=eff_day,
        run_all=eff_all_days,
    )
    if not results:
        print("No GPX tracks or athlete profile available to run energy scenarios.")
        return 0

    md = format_scenario_comparison_markdown(results)
    out_md = Path(args.out).resolve() if args.out else (cfg.paths.output_dir / "_energy_scenarios.md")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md, encoding="utf-8")
    print(f"Wrote scenario comparison: {out_md}")

    if args.chart:
        out_chart = Path(args.chart_out).resolve() if args.chart_out else (cfg.paths.output_dir / "_energy_scenarios_chart.png")
        render_scenario_comparison_chart(results, out_chart)
        print(f"Wrote scenario chart     : {out_chart}")

    return 0


def _run_sweep(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn energy sweep`` 1-D sensitivity analysis and optional PNG chart."""
    fuel_path = Path(args.fuel_log).resolve() if args.fuel_log else None
    eff_day = getattr(args, "sub_day", None) or getattr(args, "day", None)
    eff_all_days = bool(getattr(args, "sub_all_days", False) or getattr(args, "all", False))
    sweep = run_parameter_sweep(
        cfg,
        str(args.param),
        fuel_log_path=fuel_path,
        include_tef=args.tef,
        day_args=eff_day,
        run_all=eff_all_days,
    )
    if sweep is None:
        print("No GPX tracks or athlete profile available to run parameter sweep.")
        return 0

    md = format_parameter_sweep_markdown(sweep)
    out_md = Path(args.out).resolve() if args.out else (cfg.paths.output_dir / f"_energy_sweep_{sweep.param_key}.md")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md, encoding="utf-8")
    print(f"Wrote parameter sweep: {out_md}")

    if args.chart:
        out_chart = (
            Path(args.chart_out).resolve()
            if args.chart_out
            else (cfg.paths.output_dir / f"_energy_sweep_{sweep.param_key}.png")
        )
        render_parameter_sweep_chart(sweep, out_chart)
        print(f"Wrote sweep chart    : {out_chart}")

    return 0


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn energy`` (or dispatch ``scenario`` / ``sweep``)."""
    active_cfg = cfg.with_paths(
        gpx_dir=Path(args.gpx_dir).resolve() if getattr(args, "gpx_dir", None) is not None else None,
        fuel_log=Path(args.fuel_log).resolve() if getattr(args, "fuel_log", None) is not None else None,
    )

    sub_cmd = getattr(args, "energy_cmd", None)
    if sub_cmd == "scenario":
        return _run_scenario(args, active_cfg)
    if sub_cmd == "sweep":
        return _run_sweep(args, active_cfg)

    all_tracks = load_gpx_dir_resolved(active_cfg.paths.gpx_dir, active_cfg)
    tracks = load_filtered_gpx_tracks(
        active_cfg,
        day_args=getattr(args, "day", None),
        run_all=bool(getattr(args, "all", False)),
    )
    is_full_trip = len(tracks) == len(all_tracks)
    is_locked = active_cfg.trip_root is not None and (active_cfg.trip_root / TRIP_LOCK_FILENAME).is_file()
    do_archive = (not is_locked and is_full_trip) if args.archive_slice is None else bool(args.archive_slice)
    explicit_refresh = args.archive_slice is True
    bio_rep = analyze_trip_biometrics(active_cfg, gpx_tracks=tracks, prefer_sqlite=explicit_refresh)
    report = analyze_trip_energy(
        active_cfg,
        gpx_tracks=tracks,
        bio_report=bio_rep,
        include_tef=args.tef,
        prefer_shared=explicit_refresh,
    )
    if report is None:
        print(
            "No energy telemetry computed (ensure GPX tracks exist and shared/athlete_profile.yml "
            "or trips/<slug>/energy/resolved_energy.yml is populated)."
        )
        return 0

    out_md = Path(args.out).resolve() if args.out else (active_cfg.paths.output_dir / "_energy_log.md")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(format_energy_log_markdown(report), encoding="utf-8")
    print(f"Wrote energy report  : {out_md}")

    if args.chart:
        out_chart = Path(args.chart_out).resolve() if args.chart_out else (active_cfg.paths.output_dir / "_energy_chart.png")
        render_energy_chart(report, out_chart)
        print(f"Wrote energy chart   : {out_chart}")

    if args.csv_out is not None:
        csv_path = export_wide_energy_csv(report, Path(args.csv_out).resolve())
        print(f"Wrote wide CSV       : {csv_path}")

    if do_archive:
        snap_rep = report
        if not is_full_trip:
            full_bio = analyze_trip_biometrics(active_cfg, gpx_tracks=all_tracks, prefer_sqlite=explicit_refresh)
            snap_rep = (
                analyze_trip_energy(
                    active_cfg,
                    gpx_tracks=all_tracks,
                    bio_report=full_bio,
                    include_tef=args.tef,
                    prefer_shared=explicit_refresh,
                )
                or report
            )
        snap_path = active_cfg.paths.energy_dir / RESOLVED_ENERGY_FILENAME
        save_resolved_energy_snapshot(snap_rep, snap_path, cfg=active_cfg)
        print(f"Saved energy snapshot: {snap_path}")

    save_resolved_config(active_cfg, "energy")
    return 0
