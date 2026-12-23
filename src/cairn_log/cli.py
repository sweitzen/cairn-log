"""
cairn-log :: Unified Command-Line Interface (``cairn`` / ``python cairn.py``)
=============================================================================

Exposes every stage of the ``cairn-log`` workflow behind one consistent CLI.
``--trip <slug | full/NAS path>`` and ``--config <path>`` are accepted both
before AND after the subcommand name.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from cairn_log import __version__
from cairn_log.config import DEFAULT_CONFIG_PATH, load_config
from cairn_log.core.descriptions import bundle_descriptions, split_descriptions
from cairn_log.core.summaries import build_summary_input_bundle, bundle_summary_files
from cairn_log.pipeline import (
    alignment,
    biometrics_log,
    energy_log,
    gpx_excel,
    journal,
    maps,
    story_units,
    synthesize_gpx,
    tagger,
    weather_log,
    workspace,
)


def _make_global_parent() -> argparse.ArgumentParser:
    """Shared parent parser so ``--trip`` and ``--config`` work before OR after subcommands."""
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help=f"Path to global YAML configuration file (default: {DEFAULT_CONFIG_PATH}).",
    )
    parent.add_argument(
        "--trip",
        type=str,
        default=argparse.SUPPRESS,
        help="Trip slug inside trips/ OR full filesystem/NAS path to a self-contained trip folder.",
    )
    return parent


def _run_bundle(args: argparse.Namespace) -> int:
    """CLI handler for ``cairn bundle``."""
    cfg = load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
    src = args.src or cfg.paths.descriptions_dir
    out_dir = args.out or (cfg.paths.output_dir / cfg.paths.bundles_subdir)
    if getattr(args, "for_summary", False):
        out_path = out_dir if out_dir.suffix.lower() == ".md" else (out_dir / "trip_summary_input.md")
        build_summary_input_bundle(
            cfg,
            out_path=out_path,
            include_private_notes=bool(getattr(args, "include_private_notes", False)),
            dry_run=args.dry_run,
        )
        return 0
    if getattr(args, "summaries", False):
        out_path = out_dir if out_dir.suffix.lower() == ".md" else (out_dir / "trip_summaries.md")
        bundle_summary_files(src, out_path, dry_run=args.dry_run)
        return 0
    bundle_descriptions(src, out_dir, dry_run=args.dry_run)
    return 0


def _run_unbundle(args: argparse.Namespace) -> int:
    """CLI handler for ``cairn unbundle``."""
    cfg = load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
    dst = args.dst or cfg.paths.descriptions_dir
    if getattr(args, "summaries", False):
        target = args.target or (cfg.paths.output_dir / cfg.paths.bundles_subdir / "trip_summaries.md")
        split_descriptions(target, dst, dry_run=args.dry_run, glob_pattern="trip_summaries*.md")
        return 0
    target = args.target or (cfg.paths.output_dir / cfg.paths.bundles_subdir)
    split_descriptions(target, dst, dry_run=args.dry_run)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the complete top-level ``cairn`` CLI parser."""
    global_parent = _make_global_parent()

    parser = argparse.ArgumentParser(
        prog="cairn",
        parents=[global_parent],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "cairn-log :: Non-destructive hiking & travel photo/GPX storytelling pipeline.\n\n"
            "Typical workflow:\n"
            "  1. cairn init <trip_slug>      Scaffold a self-contained trip folder under trips/\n"
            "  2. cairn synth --all           (Optional) Synthesize GPX from photos + Google Timeline\n"
            "  3. cairn check                 Verify EXIF timestamp/GPS alignment against GPX tracks\n"
            "  4. cairn excel                 Convert GPX tracks to Excel & optional Google Sheet\n"
            "     cairn weather               (Optional) Ingest Govee ZIPs into SQLite & analyze microclimate\n"
            "     cairn biometrics            (Optional) Ingest Google Fit, LibreView CGM & Fenix biometrics\n"
            "     cairn energy --chart        (Optional) Looney LCDA burn, pack-weight decay & calorie balance\n"
            "  5. cairn units --all           Partition into story units, manifest.md & contact sheets\n"
            "  6. cairn sync-splits           (Optional) Lock manual output/ folder splits into trip.yml\n"
            "  7. cairn tag --all --verify    Validate descriptions & embed ExifTool metadata\n"
            "  8. cairn maps --all --gpx      Render topo map cards & export onX Backcountry GPX\n"
            "  9. cairn journal --all         Compile interactive static HTML & Leaflet 2D trip journal"
        ),
    )
    parser.add_argument("--version", action="version", version=f"cairn-log {__version__}")

    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    p_init = sub.add_parser(
        "init",
        parents=[global_parent],
        help="Scaffold a new self-contained trip workspace under trips/<slug>/ (or an explicit path).",
    )
    p_init.add_argument("name", type=str, help="Trip slug (e.g., 2026-11-21_chiricahua) or explicit directory path.")
    p_init.add_argument("--tz", type=str, default=None, help="Trip IANA timezone (e.g., America/Phoenix, America/Denver).")
    p_init.add_argument("--tz-label", type=str, default=None, help="Short timezone label (e.g., MST, MDT).")
    p_init.add_argument("--photos", nargs="+", default=None, help="Optional master photo directory path(s) to prefill in sources.yml.")
    p_init.add_argument("--sheet-title", type=str, default=None, help="Optional default Google Sheet title.")
    p_init.add_argument("--clip-to-photos", type=float, default=None, metavar="MIN", help="Optional default Timeline clip padding (minutes).")
    p_init.add_argument("--with-notes", action="store_true", help="Also create a starter field_notes.md template inside the trip folder.")
    p_init.add_argument("--with-fuel-log", action="store_true", help="Also create a starter fuel_log.yml template inside the trip folder.")
    p_init.add_argument("--force", action="store_true", help="Write missing template files inside an existing directory.")
    p_init.set_defaults(handler=workspace.run_init)

    p_status = sub.add_parser(
        "status",
        parents=[global_parent],
        help="Show per-day pipeline progress & file inventory for the active trip.",
    )
    p_status.set_defaults(handler=workspace.run_status)

    p_synth = sub.add_parser(
        "synth",
        parents=[global_parent],
        help="Synthesize daily GPX 1.1 tracks from geotagged photos + optional Google Timeline.",
    )
    synthesize_gpx.add_cli_arguments(p_synth)
    p_synth.set_defaults(handler=synthesize_gpx.run)

    p_check = sub.add_parser(
        "check",
        parents=[global_parent],
        help="Read-only pre-flight check verifying photo EXIF vs. GPX track alignment.",
    )
    alignment.add_cli_arguments(p_check)
    p_check.set_defaults(handler=alignment.run)

    p_excel = sub.add_parser(
        "excel",
        parents=[global_parent],
        help="Convert GPX tracks into an AI-friendly Excel workbook & optional Google Sheet.",
    )
    gpx_excel.add_cli_arguments(p_excel)
    p_excel.set_defaults(handler=gpx_excel.run)

    p_weather = sub.add_parser(
        "weather",
        parents=[global_parent],
        help="Analyze thermo-hygrometer telemetry (weather_log.md, charts, NAS slice) or ingest Govee ZIPs into SQLite.",
    )
    weather_log.add_cli_arguments(p_weather)
    p_weather.set_defaults(handler=weather_log.run)

    p_bio = sub.add_parser(
        "biometrics",
        parents=[global_parent],
        help="Ingest Google Fit, LibreView CGM & Fenix biometrics into SQLite & analyze movement/CGM.",
    )
    biometrics_log.add_cli_arguments(p_bio)
    p_bio.set_defaults(handler=biometrics_log.run)

    p_energy = sub.add_parser(
        "energy",
        parents=[global_parent],
        help="Analyze Looney LCDA calorie burn, pack-weight burndown, macros & CGM alignment from fuel_log.yml.",
    )
    energy_log.add_cli_arguments(p_energy)
    p_energy.set_defaults(handler=energy_log.run)

    p_units = sub.add_parser(
        "units",
        parents=[global_parent],
        help="Export story-unit subfolders (<= 24 items), manifest.md & optional contact sheets.",
    )
    story_units.add_cli_arguments(p_units)
    p_units.set_defaults(handler=story_units.run)

    p_sync = sub.add_parser(
        "sync-splits",
        parents=[global_parent],
        help="Capture manual output/<date>/DayXX_YY/ splits and/or culled exclusions back into trip.yml.",
    )
    p_sync.add_argument("--day", nargs="+", help="Specific day number(s) or ISO date(s) to sync.")
    p_sync.add_argument("--all", action="store_true", help="Sync all exported days under output/ (default).")
    ex_grp = p_sync.add_mutually_exclusive_group()
    ex_grp.add_argument(
        "--with-excludes",
        action="store_true",
        help="Also detect files deleted from output/<date>/DayXX_YY/ and record them in media.exclude_files.",
    )
    ex_grp.add_argument(
        "--excludes-only",
        action="store_true",
        help="Only capture culled files into media.exclude_files (leave story_units.manual_splits untouched).",
    )
    p_sync.add_argument("--target-config", type=Path, default=None, help="Explicit YAML file to update (default: trip.yml).")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview captured splits/exclusions without writing YAML.")
    p_sync.set_defaults(handler=workspace.run_sync_splits)

    p_bundle = sub.add_parser(
        "bundle",
        parents=[global_parent],
        help="Combine daily unit descriptions into DayXX_all.md, or build a compact summary input/review bundle.",
    )
    p_bundle.add_argument("--src", type=Path, default=None, help="Override descriptions directory.")
    p_bundle.add_argument("--out", type=Path, default=None, help="Override bundle output directory or .md path (default: output/_bundles).")
    b_mode = p_bundle.add_mutually_exclusive_group()
    b_mode.add_argument(
        "--for-summary",
        action="store_true",
        help="Build compact output/_bundles/trip_summary_input.md (GPX telemetry + ## Story + field_notes, stripping ## Media).",
    )
    b_mode.add_argument(
        "--summaries",
        action="store_true",
        help="Bundle existing trip_summary.md and DayXX_summary.md into output/_bundles/trip_summaries.md.",
    )
    p_bundle.add_argument(
        "--include-private-notes",
        action="store_true",
        help="Include [private] field_notes.md entries when using --for-summary (omitted by default).",
    )
    p_bundle.add_argument("--dry-run", action="store_true", help="Preview bundles without writing files.")
    p_bundle.set_defaults(handler=_run_bundle)

    p_unbundle = sub.add_parser(
        "unbundle",
        parents=[global_parent],
        help="Split edited DayXX_all.md or trip_summaries.md bundle(s) back into descriptions/.",
    )
    p_unbundle.add_argument("target", type=Path, nargs="?", default=None, help="Bundle file or folder (default: output/_bundles).")
    p_unbundle.add_argument(
        "--summaries",
        action="store_true",
        help="Unpack output/_bundles/trip_summaries.md into descriptions/trip_summary.md and DayXX_summary.md.",
    )
    p_unbundle.add_argument("--dst", type=Path, default=None, help="Override descriptions destination directory.")
    p_unbundle.add_argument("--dry-run", action="store_true", help="Preview file updates without writing.")
    p_unbundle.set_defaults(handler=_run_unbundle)

    p_tag = sub.add_parser(
        "tag",
        parents=[global_parent],
        help="Validate descriptions & embed ExifTool metadata into exported media.",
    )
    tagger.add_cli_arguments(p_tag)
    p_tag.set_defaults(handler=tagger.run)

    p_maps = sub.add_parser(
        "maps",
        parents=[global_parent],
        help="Render annotated topo map cards & export optional onX Backcountry GPX.",
    )
    maps.add_cli_arguments(p_maps)
    p_maps.set_defaults(handler=maps.run)

    p_journal = sub.add_parser(
        "journal",
        parents=[global_parent],
        help="Compile an interactive static HTML & Leaflet 2D trip journal under output/_journal/.",
    )
    journal.add_cli_arguments(p_journal)
    p_journal.set_defaults(handler=journal.run)

    p_cache = sub.add_parser(
        "clean-cache",
        parents=[global_parent],
        help="Inspect or wipe disposable .cache/ map tiles and OpenRouteService route caches.",
    )
    p_cache.add_argument("--what", choices=("all", "tiles", "routes"), default="all", help="Which cache to inspect/clean (default: all).")
    p_cache.add_argument("--yes", action="store_true", help="Actually delete cached files (without --yes, only reports sizes).")
    p_cache.add_argument("--dry-run", action="store_true", help="Report cache sizes without deleting anything.")
    p_cache.set_defaults(handler=workspace.run_clean_cache)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Main CLI entry point for both ``python cairn.py`` and installed ``cairn`` command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "config"):
        args.config = None
    if not hasattr(args, "trip"):
        args.trip = None

    rc = args.handler(args)
    return int(rc) if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main())
