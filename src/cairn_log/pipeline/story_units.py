"""
cairn-log :: Story Unit Segmentation, Split Sync & Narrative Bundling (`story_units.py`)
========================================================================================

Implements ``cairn units``, ``cairn sync-splits``, ``cairn bundle``, and
``cairn unbundle``:
  - Dynamic-programming segmentation of daily media into 6–24 item Story Units
  - ``manifest.md`` review packages with weather, biometrics, energy, and field notes
  - Pillow thumbnail contact sheets (``DayXX_YY_sheet.jpg``)
  - Manual split re-indexing (``sync-splits``) and single-file Markdown bundling
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig, resolve_cli_path, save_resolved_config
from cairn_log.core.biometrics import TripBiometricsReport, analyze_trip_biometrics
from cairn_log.core.day_selectors import select_target_days
from cairn_log.core.descriptions import (
    StoryUnitDescription,
    bundle_descriptions_text,
    discover_description_files,
    load_descriptions_map,
    unbundle_descriptions_text,
    validate_unbundled_description_entry,
)
from cairn_log.core.energy import TripEnergyReport, analyze_trip_energy
from cairn_log.core.field_notes import FieldNotesBook, load_field_notes, resolve_day_field_notes
from cairn_log.core.gpx_alignment import load_optional_waypoints
from cairn_log.core.photo_sources import match_exclude_pattern
from cairn_log.core.summaries import (
    bundle_existing_summaries_text,
    unbundle_summaries_text,
    validate_unbundled_summary_entry,
)
from cairn_log.domain.constants import UNIT_FOLDER_RE
from cairn_log.domain.fs_io import copy_writable, rmtree_force, unlink_force
from cairn_log.core.trip_plan import (
    build_trip_plan,
    sync_day_plan_with_output,
)
from cairn_log.core.weather import TripWeatherReport, analyze_trip_weather
from cairn_log.renderers.contact_sheets import render_unit_contact_sheet
from cairn_log.renderers.markdown_reports import (
    format_day_manifest_markdown,
    format_trip_summary_input_markdown,
)


def add_units_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn units``."""
    parser.add_argument("--day", nargs="+", default=None, help="Specific day number(s) or YYYY-MM-DD date(s).")
    parser.add_argument("--all", action="store_true", help="Segment all discovered trip days.")
    parser.add_argument("--photos-dir", type=Path, default=None, help="Override photos directory or sources.yml path.")
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override GPX directory.")
    parser.add_argument("--out-dir", type=Path, default=None, help="Override output directory.")
    parser.add_argument("--out", type=Path, default=None, help="Override output path when --summary-input is set.")
    parser.add_argument("--sheets", action=argparse.BooleanOptionalAction, default=True, help="Render unit contact sheet JPEGs.")
    parser.add_argument("--weather", action=argparse.BooleanOptionalAction, default=None, help="Include weather metrics in manifests.")
    parser.add_argument("--biometrics", action=argparse.BooleanOptionalAction, default=None, help="Include biometrics metrics in manifests.")
    parser.add_argument("--energy", action=argparse.BooleanOptionalAction, default=None, help="Include energy & pack metrics in manifests.")
    parser.add_argument("--notes", action=argparse.BooleanOptionalAction, default=None, help="Include field_notes.md bullets in manifests.")
    parser.add_argument("--private-notes", action=argparse.BooleanOptionalAction, default=None, help="Include [private] field notes.")
    parser.add_argument("--copy-review", action=argparse.BooleanOptionalAction, default=None, help="Copy existing unit descriptions into _review/.")
    parser.add_argument("--summary-input", action="store_true", help="Compile trip_summary_input.md across selected trip days and exit.")
    parser.add_argument("--force", action="store_true", help="Rebuild and overwrite existing output/<date>/DayXX_YY/ unit folders.")


def add_sync_splits_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn sync-splits``."""
    parser.add_argument("--day", nargs="+", default=None, help="Specific day number(s) or YYYY-MM-DD date(s) to re-sync.")
    parser.add_argument("--all", action="store_true", help="Re-sync all days in output/.")
    parser.add_argument("--photos-dir", type=Path, default=None, help="Override photos directory or sources.yml path.")
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override GPX directory.")
    parser.add_argument("--out-dir", type=Path, default=None, help="Override output directory.")
    parser.add_argument("--sheets", action=argparse.BooleanOptionalAction, default=True, help="Regenerate unit contact sheet JPEGs.")
    parser.add_argument("--weather", action=argparse.BooleanOptionalAction, default=None, help="Include weather metrics in manifests.")
    parser.add_argument("--biometrics", action=argparse.BooleanOptionalAction, default=None, help="Include biometrics metrics in manifests.")
    parser.add_argument("--energy", action=argparse.BooleanOptionalAction, default=None, help="Include energy & pack metrics in manifests.")
    parser.add_argument("--notes", action=argparse.BooleanOptionalAction, default=None, help="Include field_notes.md bullets in manifests.")
    parser.add_argument("--private-notes", action=argparse.BooleanOptionalAction, default=None, help="Include [private] field notes.")


def add_bundle_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn bundle``."""
    parser.add_argument("--descriptions-dir", type=Path, default=None, help="Override descriptions directory.")
    parser.add_argument("--out", type=Path, default=None, help="Output bundled Markdown file path.")
    parser.add_argument("--summaries", action="store_true", help="Bundle trip_summary.md and DayXX_summary.md instead of unit descriptions.")


def add_unbundle_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn unbundle``."""
    parser.add_argument("--source", type=Path, required=True, help="Input combined Markdown bundle file to unpack.")
    parser.add_argument("--descriptions-dir", type=Path, default=None, help="Target descriptions directory.")
    parser.add_argument("--summaries", action="store_true", help="Unbundle trip_summary.md and DayXX_summary.md files.")
    parser.add_argument("--dry-run", action="store_true", help="Preview files that would be unpacked without writing.")


def _resolve_manifest_flags(args: argparse.Namespace, cfg: CairnConfig) -> tuple[bool, bool, bool, bool, bool]:
    """Resolve optional manifest inclusion flags against ``cfg`` defaults."""
    inc_wx = cfg.weather.include_in_manifest if args.weather is None else bool(args.weather)
    inc_bio = cfg.biometrics.include_in_manifest if args.biometrics is None else bool(args.biometrics)
    inc_en = cfg.energy.include_in_manifest if args.energy is None else bool(args.energy)
    inc_notes = cfg.story_units.include_field_notes if args.notes is None else bool(args.notes)
    inc_priv = cfg.story_units.include_private_notes if args.private_notes is None else bool(args.private_notes)
    return inc_wx, inc_bio, inc_en, inc_notes, inc_priv


def _load_manifest_telemetry(
    cfg: CairnConfig,
    day_plans: list[dict[str, Any]],
    *,
    inc_wx: bool,
    inc_bio: bool,
    inc_en: bool,
    inc_notes: bool,
) -> tuple[TripWeatherReport | None, TripBiometricsReport | None, TripEnergyReport | None, FieldNotesBook | None]:
    """Load optional weather, biometrics, energy, and field-notes context for manifests."""
    tracks = [dp["gpx"] for dp in day_plans]
    wx_rep = analyze_trip_weather(cfg, gpx_tracks=tracks) if inc_wx else None
    bio_rep = analyze_trip_biometrics(cfg, gpx_tracks=tracks) if (inc_bio or inc_en) else None
    en_rep = analyze_trip_energy(cfg, gpx_tracks=tracks, bio_report=bio_rep) if inc_en else None
    notes_book = load_field_notes(cfg.paths.field_notes) if inc_notes else None
    return wx_rep, (bio_rep if inc_bio else None), en_rep, notes_book


def _write_day_review_artifacts(
    dp: dict[str, Any],
    cfg: CairnConfig,
    *,
    render_sheets: bool,
    copy_media: bool,
    force: bool,
    wx_rep: TripWeatherReport | None,
    bio_rep: TripBiometricsReport | None,
    en_rep: TripEnergyReport | None,
    notes_book: FieldNotesBook | None,
    inc_private_notes: bool,
    copy_review: bool,
    desc_map: dict[str, StoryUnitDescription] | None = None,
) -> dict[str, Any]:
    """Write ``output/<date>/DayXX_YY/`` copies, contact sheets, and ``_review/manifest.md``."""
    date_str = dp["date_str"]
    day_out = cfg.paths.output_dir / date_str
    review_dir = day_out / "_review"
    review_dir.mkdir(parents=True, exist_ok=True)

    if copy_media:
        existing_unit_dirs = [
            p for p in sorted(day_out.iterdir())
            if p.is_dir() and UNIT_FOLDER_RE.match(p.name)
        ]
        if force:
            for existing_u in existing_unit_dirs:
                rmtree_force(existing_u)
            existing_unit_dirs = []
        if not existing_unit_dirs:
            for u in dp["units"]:
                u_dir = day_out / u["unit_id"]
                u_dir.mkdir(parents=True, exist_ok=True)
                for it in u["items"]:
                    dest = u_dir / it["filename"]
                    if force or not dest.exists():
                        copy_writable(it["path"], dest)
        else:
            for u_dir in existing_unit_dirs:
                for fpath in sorted(u_dir.iterdir()):
                    if fpath.is_file() and cfg.media.exclude_files and match_exclude_pattern(
                        fpath.name, date_str, cfg.media.exclude_files
                    ):
                        unlink_force(fpath)
                if not any(
                    p.is_file() and p.suffix.lower() in cfg.media.all_media_exts
                    for p in u_dir.iterdir()
                ):
                    rmtree_force(u_dir)
            waypoints = load_optional_waypoints(cfg.paths.waypoints_csv)
            dp, _, _ = sync_day_plan_with_output(dp, waypoints, cfg)

    if render_sheets:
        active_sheets = {f"{u['unit_id']}_sheet.jpg".lower() for u in dp["units"]}
        for old_sheet in review_dir.glob("Day*_sheet.jpg"):
            if force or old_sheet.name.lower() not in active_sheets:
                unlink_force(old_sheet)
        for u in dp["units"]:
            sheet_out = review_dir / f"{u['unit_id']}_sheet.jpg"
            render_unit_contact_sheet(u["unit_id"], date_str, u["items"], sheet_out, cfg)

    if copy_review and desc_map:
        for u in dp["units"]:
            d_obj = desc_map.get(u["unit_id"].lower())
            if d_obj is not None and d_obj.path.is_file():
                copy_writable(d_obj.path, review_dir / d_obj.path.name)

    resolved_notes = (
        resolve_day_field_notes(
            notes_book,
            date_str,
            dp["units"],
            dp["gpx"],
            cfg.trip.tz,
            include_private=inc_private_notes,
        )
        if notes_book is not None
        else None
    )

    manifest_md = format_day_manifest_markdown(
        dp,
        cfg,
        weather_rep=wx_rep,
        bio_rep=bio_rep,
        energy_rep=en_rep,
        resolved_notes=resolved_notes,
    )
    (review_dir / "manifest.md").write_text(manifest_md, encoding="utf-8")
    return dp


def run_units(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn units`` story-unit segmentation or ``--summary-input`` compilation."""
    active_cfg = cfg.with_paths(
        photos_dir=resolve_cli_path(args.photos_dir),
        gpx_dir=resolve_cli_path(args.gpx_dir),
        output_dir=resolve_cli_path(args.out_dir),
    )
    inc_wx, inc_bio, inc_en, inc_notes, inc_priv = _resolve_manifest_flags(args, active_cfg)
    copy_rev = active_cfg.story_units.copy_descriptions_to_review if args.copy_review is None else bool(args.copy_review)

    day_plans, _ = build_trip_plan(active_cfg)
    if not day_plans:
        print("No matching GPX + media days discovered for story-unit segmentation.")
        return 0

    if args.summary_input:
        shared_wpts = load_optional_waypoints(active_cfg.paths.waypoints_csv)
        synced_plans = [sync_day_plan_with_output(dp, shared_wpts, active_cfg)[0] for dp in day_plans]
        targets = select_target_days(synced_plans, args.day, bool(args.all), active_cfg)
        wx_rep, bio_rep, en_rep, notes_book = _load_manifest_telemetry(
            active_cfg, targets, inc_wx=inc_wx, inc_bio=inc_bio, inc_en=inc_en, inc_notes=inc_notes
        )
        desc_warns: list[str] = []
        desc_map = load_descriptions_map(active_cfg.paths.descriptions_dir, warnings_out=desc_warns)
        for dw in desc_warns:
            print(f"  [WARN] {dw}")
        text = format_trip_summary_input_markdown(
            active_cfg,
            targets,
            desc_map,
            weather_rep=wx_rep,
            bio_rep=bio_rep,
            energy_rep=en_rep,
            notes_book=notes_book,
            include_private_notes=inc_priv,
        )
        out_md = resolve_cli_path(args.out) or (active_cfg.paths.output_dir / "_bundles" / "trip_summary_input.md")
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(text, encoding="utf-8")
        save_resolved_config(active_cfg, "units --summary-input")
        print(f"Wrote trip summary input bundle: {out_md}")
        return 0

    targets = select_target_days(day_plans, args.day, bool(args.all), active_cfg)
    wx_rep, bio_rep, en_rep, notes_book = _load_manifest_telemetry(
        active_cfg, targets, inc_wx=inc_wx, inc_bio=inc_bio, inc_en=inc_en, inc_notes=inc_notes
    )
    desc_map = load_descriptions_map(active_cfg.paths.descriptions_dir) if copy_rev else None

    total_units = 0
    for dp in targets:
        written_dp = _write_day_review_artifacts(
            dp,
            active_cfg,
            render_sheets=bool(args.sheets),
            copy_media=True,
            force=bool(args.force),
            wx_rep=wx_rep,
            bio_rep=bio_rep,
            en_rep=en_rep,
            notes_book=notes_book,
            inc_private_notes=inc_priv,
            copy_review=copy_rev,
            desc_map=desc_map,
        )
        total_units += len(written_dp["units"])
        print(
            f"  [Day {written_dp['day_num']:02d} | {written_dp['date_str']}] "
            f"{len(written_dp['units'])} story unit(s), {len(written_dp['items'])} media item(s)"
        )

    save_resolved_config(active_cfg, "units")
    print(f"Segmented {total_units} story unit(s) across {len(targets)} day(s) in {active_cfg.paths.output_dir}.")
    return 0


def run_sync_splits(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn sync-splits`` after manual folder splits/culls in ``output/<date>/``."""
    active_cfg = cfg.with_paths(
        photos_dir=resolve_cli_path(args.photos_dir),
        gpx_dir=resolve_cli_path(args.gpx_dir),
        output_dir=resolve_cli_path(args.out_dir),
    )
    inc_wx, inc_bio, inc_en, inc_notes, inc_priv = _resolve_manifest_flags(args, active_cfg)
    copy_rev = active_cfg.story_units.copy_descriptions_to_review

    day_plans, _ = build_trip_plan(active_cfg)
    if not day_plans:
        print("No matching GPX + media days discovered for split synchronization.")
        return 0
    targets = select_target_days(day_plans, args.day, bool(args.all), active_cfg)
    waypoints = load_optional_waypoints(active_cfg.paths.waypoints_csv)
    synced_days: list[dict[str, Any]] = []
    for dp in targets:
        dp_synced, found_disk, _ = sync_day_plan_with_output(dp, waypoints, active_cfg)
        if found_disk:
            synced_days.append(dp_synced)
    if not synced_days:
        print(f"No exported story-unit folders found in {active_cfg.paths.output_dir} (run 'cairn units' first).")
        return 0

    wx_rep, bio_rep, en_rep, notes_book = _load_manifest_telemetry(
        active_cfg, synced_days, inc_wx=inc_wx, inc_bio=inc_bio, inc_en=inc_en, inc_notes=inc_notes
    )
    desc_map = load_descriptions_map(active_cfg.paths.descriptions_dir) if copy_rev else None

    for dp_synced in synced_days:
        _write_day_review_artifacts(
            dp_synced,
            active_cfg,
            render_sheets=bool(args.sheets),
            copy_media=False,
            force=True,
            wx_rep=wx_rep,
            bio_rep=bio_rep,
            en_rep=en_rep,
            notes_book=notes_book,
            inc_private_notes=inc_priv,
            copy_review=copy_rev,
            desc_map=desc_map,
        )
        print(f"  [Day {dp_synced['day_num']:02d} | {dp_synced['date_str']}] Re-synced {len(dp_synced['units'])} unit folder(s)")

    save_resolved_config(active_cfg, "sync-splits")
    return 0


def run_bundle(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn bundle`` concatenating unit descriptions or summaries into a single file."""
    desc_dir = resolve_cli_path(args.descriptions_dir) or cfg.paths.descriptions_dir
    if args.summaries:
        text, files = bundle_existing_summaries_text(desc_dir)
        default_out = cfg.paths.output_dir / "_bundles" / "all_summaries_bundle.md"
    else:
        files = discover_description_files(desc_dir)
        text = bundle_descriptions_text(files, desc_dir)
        default_out = cfg.paths.output_dir / "_bundles" / "all_descriptions_bundle.md"

    if not files:
        print(f"No Markdown files found to bundle in {desc_dir}.")
        return 0

    out_path = resolve_cli_path(args.out) or default_out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    if out_path.resolve().is_relative_to(cfg.paths.output_dir.resolve()):
        save_resolved_config(cfg, "bundle")
    print(f"Bundled {len(files)} file(s) -> {out_path}")
    return 0


def run_unbundle(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn unbundle`` unpacking a combined Markdown bundle into ``descriptions/``."""
    src_path = resolve_cli_path(args.source)
    if src_path is None or not src_path.is_file():
        raise FileNotFoundError(f"Bundle file does not exist: {args.source}")

    desc_dir = (resolve_cli_path(args.descriptions_dir) or cfg.paths.descriptions_dir).resolve()
    raw_text = src_path.read_text(encoding="utf-8-sig")
    entries = unbundle_summaries_text(raw_text) if args.summaries else unbundle_descriptions_text(raw_text)
    if not entries:
        raise ValueError(f"No '<!-- BEGIN FILE: ... -->' blocks found in {src_path}")

    validated_writes: list[tuple[Path, str]] = []
    for rel_posix, body in entries:
        dest = (desc_dir / rel_posix).resolve()
        if dest == desc_dir or desc_dir not in dest.parents:
            raise ValueError(f"Refusing path traversal outside descriptions_dir: {rel_posix!r}")
        if args.summaries:
            validate_unbundled_summary_entry(rel_posix, body)
        else:
            validate_unbundled_description_entry(rel_posix, body)
        validated_writes.append((dest, body))

    for dest, body in validated_writes:
        if args.dry_run:
            print(f"  [DRY RUN] Would write {dest}")
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")
            print(f"  Wrote {dest}")

    return 0
