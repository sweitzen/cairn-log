"""
cairn-log :: Interactive Static HTML Trip Journal Stage (`pipeline/journal.py`)
===============================================================================

Implements ``cairn journal``, compiling daily GPX tracks, Story Unit narratives,
day/trip summaries, privacy-scoped telemetry rollups, and EXIF-stripped WebP
media into a self-contained static web journal under ``output/_journal/``.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig, save_resolved_config
from cairn_log.domain.constants import JOURNAL_BASEMAP_CHOICES, normalize_journal_basemap
from cairn_log.core.journal_model import compile_journal_trip_data
from cairn_log.renderers.journal_bundle import write_journal_bundle


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn journal``."""
    parser.add_argument("--day", nargs="+", default=None, help="Include only specific day number(s) or YYYY-MM-DD date(s).")
    parser.add_argument("--all", action="store_true", help="Include all discovered trip days.")
    parser.add_argument("--out-dir", type=Path, default=None, help="Override destination journal directory (default: output/_journal).")
    parser.add_argument(
        "--media-mode",
        choices=("web", "link-local"),
        default=None,
        help="Transcode EXIF-stripped WebP copies ('web') or link relative local files ('link-local').",
    )
    parser.add_argument("--basemap", default=None, help="Default interactive CairnMap basemap key (e.g. Esri.Hybrid, USGS.USTopo, Offline.Grid).")
    parser.add_argument("--base-url", default=None, help="Canonical site URL prefix for OpenGraph social preview metadata.")
    parser.add_argument(
        "--weather",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include or omit ambient weather & microclimate rollups.",
    )
    parser.add_argument(
        "--biometrics",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Opt in or out of personal biometrics (steps, stride, HR, sleep, CGM) in the web bundle.",
    )
    parser.add_argument(
        "--energy",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Opt in or out of metabolic energy & pack-mass telemetry in the web bundle.",
    )
    parser.add_argument(
        "--notes",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Opt in or out of non-private field notes in the web bundle.",
    )
    parser.add_argument(
        "--private-notes",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Opt in or out of [private] field notes in the web bundle.",
    )
    parser.add_argument(
        "--gps-status-default",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Show or hide GPS Status telemetry screenshots by default when the journal loads.",
    )
    parser.add_argument("--force", action="store_true", help="Force re-encoding of all WebP thumbnails and lightbox images.")


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn journal`` static HTML/WebP journal build."""
    active_cfg = cfg
    jr_updates: dict[str, Any] = {}
    if args.media_mode is not None:
        jr_updates["media_mode"] = str(args.media_mode)
    if args.basemap is not None:
        norm_bm = normalize_journal_basemap(str(args.basemap))
        if norm_bm not in JOURNAL_BASEMAP_CHOICES:
            raise ValueError(
                f"Invalid journal basemap {args.basemap!r}; expected one of {JOURNAL_BASEMAP_CHOICES}."
            )
        jr_updates["default_basemap"] = norm_bm
    if args.base_url is not None:
        jr_updates["base_url"] = str(args.base_url)
    if args.weather is not None:
        jr_updates["include_weather"] = bool(args.weather)
    if args.biometrics is not None:
        jr_updates["include_biometrics"] = bool(args.biometrics)
    if args.energy is not None:
        jr_updates["include_energy"] = bool(args.energy)
    if args.notes is not None:
        jr_updates["include_field_notes"] = bool(args.notes)
    if args.private_notes is not None:
        jr_updates["include_private_notes"] = bool(args.private_notes)
    if args.gps_status_default is not None:
        jr_updates["show_gps_status_default"] = bool(args.gps_status_default)
    if jr_updates:
        active_cfg = replace(active_cfg, journal=replace(active_cfg.journal, **jr_updates))

    out_dir = (
        Path(args.out_dir).resolve()
        if args.out_dir
        else (active_cfg.paths.output_dir / active_cfg.journal.output_subdir)
    )

    payload, media_jobs = compile_journal_trip_data(active_cfg, day_args=args.day, run_all=bool(args.all))
    if not payload.get("days"):
        print("No trip days found to compile into static HTML journal.")
        return 0

    result = write_journal_bundle(payload, media_jobs, out_dir, active_cfg, force=bool(args.force))
    save_resolved_config(active_cfg, "journal")
    print(
        f"Built interactive journal: {result.out_dir / 'index.html'} "
        f"({result.days_count} day(s), {result.units_count} unit(s), {result.media_count} media item(s), "
        f"{result.encoded_count} encoded / {result.cached_count} cached)"
    )
    return 0
