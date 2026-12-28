"""
cairn-log :: ExifTool XMP/IPTC/EXIF/QuickTime Metadata Tagging Stage (`tagger.py`)
==================================================================================

Implements ``cairn tag``, validating ``DayXX_YY_description.md`` and
``DayXX_summary.md`` narratives against exported Story Unit folders and batch-writing
UTF-8 captions, titles, and tags into JPEG/HEIC/PNG/MP4/MOV copies and map cards.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
from typing import Any

from cairn_log.config import CairnConfig, resolve_cli_path, save_resolved_config
from cairn_log.core.day_selectors import select_date_strings, validate_unit_selectors
from cairn_log.core.descriptions import (
    load_descriptions_map,
    validate_unit_description,
)
from cairn_log.core.summaries import (
    DaySummary,
    load_day_summaries_map,
    validate_day_summary,
)
from cairn_log.domain.constants import ISO_DATE_DIR_RE, OVERVIEW_MAP_RE, UNIT_FOLDER_RE
from cairn_log.domain.geo import extract_date_str
from cairn_log.services.exiftool import (
    build_exiftool_record,
    resolve_exiftool_binary,
    run_exiftool_batch,
    verify_exiftool_readback,
)


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``cairn tag``."""
    parser.add_argument("--day", nargs="+", default=None, help="Filter tagging to day number(s) or YYYY-MM-DD date(s).")
    parser.add_argument("--all", action="store_true", help="Tag all discovered unit folders in output/.")
    parser.add_argument("--unit", nargs="+", default=None, help="Filter tagging to specific unit IDs (e.g. Day01_02).")
    parser.add_argument("--descriptions-dir", type=Path, default=None, help="Override descriptions directory.")
    parser.add_argument("--out-dir", type=Path, default=None, help="Override output directory containing <date>/<unit>/ copies.")
    parser.add_argument("--exiftool", type=Path, default=None, help="Explicit path to exiftool executable.")
    parser.add_argument(
        "--copy-review",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Copy description Markdown files into output/<date>/_review/.",
    )
    parser.add_argument(
        "--tag-overview-maps",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Embed DayXX_summary.md narratives into DayXX_overview_map.jpg files.",
    )
    parser.add_argument(
        "--write-title",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Write XMP-dc:Title / IPTC:ObjectName headers onto tagged files.",
    )
    parser.add_argument(
        "--write-tags",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Write XMP-dc:Subject / IPTC:Keywords hashtag lists onto tagged files.",
    )
    parser.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Read back XMP fields via ExifTool after writing to verify round-trip fidelity.",
    )
    parser.add_argument("--validate-only", action="store_true", help="Validate description/summary lengths and disk matches without running ExifTool.")
    parser.add_argument("--dry-run", action="store_true", help="Build ExifTool JSON payload and report counts without modifying files.")


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn tag`` validation and ExifTool batch metadata writing."""
    active_cfg = cfg.with_paths(
        descriptions_dir=resolve_cli_path(args.descriptions_dir),
        output_dir=resolve_cli_path(args.out_dir),
    )

    out_root = active_cfg.paths.output_dir
    if not out_root.is_dir():
        print(f"Output directory does not exist: {out_root} (run 'cairn units' first).")
        return 0

    date_dirs = sorted(
        p for p in out_root.iterdir()
        if p.is_dir() and ISO_DATE_DIR_RE.match(p.name) and extract_date_str(p.name) == p.name
    )
    if not date_dirs:
        print(f"No dated output folders found in {out_root} (run 'cairn units' first).")
        return 0

    all_dates = [p.name for p in date_dirs]
    target_dates = set(select_date_strings(all_dates, args.day, bool(args.all), active_cfg))

    tg = active_cfg.tagging
    write_title = tg.write_title if args.write_title is None else bool(args.write_title)
    write_tags = tg.write_tags if args.write_tags is None else bool(args.write_tags)
    tag_overview = tg.tag_overview_maps if args.tag_overview_maps is None else bool(args.tag_overview_maps)
    verify_after = tg.verify_after_write if args.verify is None else bool(args.verify)
    copy_rev = active_cfg.story_units.copy_descriptions_to_review if args.copy_review is None else bool(args.copy_review)

    desc_by_unit = load_descriptions_map(active_cfg.paths.descriptions_dir, strict=True)
    day_sums: dict[int, DaySummary] = load_day_summaries_map(active_cfg.paths.descriptions_dir, strict=True)

    available_units = [
        u_dir.name
        for d_dir in date_dirs
        if d_dir.name in target_dates
        for u_dir in sorted(p for p in d_dir.iterdir() if p.is_dir() and UNIT_FOLDER_RE.match(p.name))
    ]
    want_units = validate_unit_selectors(args.unit, available_units)
    records: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []

    for date_dir in date_dirs:
        date_str = date_dir.name
        if date_str not in target_dates:
            continue
        maps_dir = date_dir / active_cfg.maps.output_subdir
        tagged_day_nums: set[int] = set()
        if maps_dir.is_dir():
            for mp_file in maps_dir.iterdir():
                m_ov = OVERVIEW_MAP_RE.match(mp_file.name) if mp_file.is_file() else None
                if m_ov:
                    tagged_day_nums.add(int(m_ov.group(1)))

        for unit_dir in sorted(p for p in date_dir.iterdir() if p.is_dir() and UNIT_FOLDER_RE.match(p.name)):
            uid = unit_dir.name
            m_unit = UNIT_FOLDER_RE.match(uid)
            if m_unit:
                tagged_day_nums.add(int(m_unit.group(1)))
            if want_units is not None and uid.lower() not in want_units:
                continue

            desc = desc_by_unit.get(uid.lower())
            if desc is None:
                warnings.append(f"{uid}: missing description Markdown in {active_cfg.paths.descriptions_dir}")
                continue

            unit_map = maps_dir / f"{uid}_map.jpg"
            media_files = sorted(
                p for p in unit_dir.iterdir()
                if p.is_file() and p.suffix.lower() in active_cfg.media.all_media_exts
            )
            disk_names = [p.name for p in media_files]
            u_errs, u_warns = validate_unit_description(
                desc,
                disk_filenames=disk_names,
                iptc_max_bytes=tg.iptc_max_bytes,
                instagram_max_chars=tg.instagram_max_chars,
            )
            errors.extend(u_errs)
            warnings.extend(u_warns)

            if copy_rev and desc.path and desc.path.is_file() and not (args.dry_run or args.validate_only or u_errs):
                rev_dir = date_dir / "_review"
                rev_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(desc.path, rev_dir / desc.path.name)

            for mpath in media_files:
                entry = desc.media_by_filename.get(mpath.name.lower())
                if entry is None:
                    continue
                records.append(
                    build_exiftool_record(
                        mpath,
                        caption=entry.description,
                        title=desc.title,
                        tags=desc.tags,
                        write_title=write_title,
                        write_tags=write_tags,
                        iptc_max_bytes=tg.iptc_max_bytes,
                    )
                )

            if unit_map.is_file() and desc.story:
                records.append(
                    build_exiftool_record(
                        unit_map,
                        caption=desc.story,
                        title=f"{uid} — {desc.title}" if desc.title else uid,
                        tags=desc.tags,
                        write_title=write_title,
                        write_tags=write_tags,
                        iptc_max_bytes=tg.iptc_max_bytes,
                    )
                )

        if tag_overview and want_units is None:
            if not tagged_day_nums:
                for d_num_cand, dsum_cand in day_sums.items():
                    if dsum_cand.date == date_str:
                        tagged_day_nums.add(d_num_cand)
            for d_num in sorted(tagged_day_nums):
                dsum = day_sums.get(d_num)
                if dsum is None or (dsum.date and dsum.date != date_str):
                    continue
                s_errs, s_warns = validate_day_summary(
                    dsum,
                    iptc_max_bytes=tg.iptc_max_bytes,
                    instagram_max_chars=tg.instagram_max_chars,
                )
                errors.extend(s_errs)
                warnings.extend(s_warns)
                ov_map = maps_dir / f"Day{d_num:02d}_overview_map.jpg"
                if ov_map.is_file() and dsum.summary:
                    records.append(
                        build_exiftool_record(
                            ov_map,
                            caption=dsum.summary,
                            title=dsum.title or f"Day {d_num:02d} Overview",
                            tags=dsum.tags,
                            write_title=write_title,
                            write_tags=write_tags,
                            iptc_max_bytes=tg.iptc_max_bytes,
                        )
                    )

    for w in warnings:
        print(f"  [WARN] {w}")
    for e in errors:
        print(f"  [ERROR] {e}")

    if args.validate_only:
        print(f"Validated {len(records)} taggable file target(s) ({len(errors)} error(s), {len(warnings)} warning(s)).")
        return 1 if errors else 0

    if errors:
        print(f"Aborting ExifTool tagging due to {len(errors)} validation error(s).")
        return 1

    if args.dry_run:
        print(f"[DRY RUN] Would tag {len(records)} file(s) via ExifTool ({len(warnings)} warning(s)).")
        return 0

    if not records:
        print("No matching files queued for ExifTool tagging.")
        return 0

    exiftool_bin = resolve_exiftool_binary(resolve_cli_path(args.exiftool), active_cfg.paths.exiftool_path)
    run_exiftool_batch(exiftool_bin, records)
    print(f"Tagged {len(records)} file(s) via {exiftool_bin.name}.")

    if verify_after:
        mismatches = verify_exiftool_readback(exiftool_bin, records)
        if mismatches:
            for mm in mismatches:
                print(f"  [VERIFY FAIL] {mm}")
            return 1
        print(f"Verified XMP readback across {len(records)} file(s) (0 mismatches).")

    save_resolved_config(active_cfg, "tag")
    return 0
