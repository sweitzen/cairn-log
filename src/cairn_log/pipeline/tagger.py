"""
cairn-log :: ExifTool XMP/IPTC/EXIF/QuickTime Metadata Tagging Stage (`tagger.py`)
==================================================================================

Implements ``cairn tag``, validating ``DayXX_YY_description.md`` and
``DayXX_summary.md`` narratives against exported Story Unit folders and batch-writing
UTF-8 captions, titles, and tags into JPEG/HEIC/PNG/MP4/MOV copies and map cards.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
import re
import shutil
from typing import Any

from cairn_log.config import CairnConfig, save_resolved_config
from cairn_log.core.descriptions import (
    StoryUnitDescription,
    discover_description_files,
    parse_description_file,
    validate_unit_description,
)
from cairn_log.core.summaries import (
    DaySummary,
    discover_day_summary_files,
    parse_day_summary_file,
    validate_day_summary,
)
from cairn_log.services.exiftool import (
    build_exiftool_record,
    resolve_exiftool_binary,
    run_exiftool_batch,
    verify_exiftool_readback,
)

DAY_NUM_RE = re.compile(r"^day(\d+)$", re.IGNORECASE)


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


def _matches_day_filter(date_str: str, unit_id: str, day_args: list[str] | None) -> bool:
    """Return ``True`` when ``(date_str, unit_id)`` matches ``--day`` tokens."""
    if not day_args:
        return True
    u_day_num = int(unit_id[3:5]) if len(unit_id) >= 5 and unit_id[:3].lower() == "day" and unit_id[3:5].isdigit() else -1
    for raw in day_args:
        tok = str(raw).strip()
        if tok == date_str:
            return True
        m_day = DAY_NUM_RE.match(tok)
        if m_day and int(m_day.group(1)) == u_day_num:
            return True
        if tok.isdigit() and int(tok) == u_day_num:
            return True
    return False


def run(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Execute ``cairn tag`` validation and ExifTool batch metadata writing."""
    active_cfg = cfg
    path_updates: dict[str, Any] = {}
    if args.descriptions_dir is not None:
        path_updates["descriptions_dir"] = Path(args.descriptions_dir).resolve()
    if args.out_dir is not None:
        path_updates["output_dir"] = Path(args.out_dir).resolve()
    if path_updates:
        active_cfg = replace(active_cfg, paths=replace(active_cfg.paths, **path_updates))

    tg = active_cfg.tagging
    write_title = tg.write_title if args.write_title is None else bool(args.write_title)
    write_tags = tg.write_tags if args.write_tags is None else bool(args.write_tags)
    tag_overview = tg.tag_overview_maps if args.tag_overview_maps is None else bool(args.tag_overview_maps)
    verify_after = tg.verify_after_write if args.verify is None else bool(args.verify)
    copy_rev = active_cfg.story_units.copy_descriptions_to_review if args.copy_review is None else bool(args.copy_review)

    desc_by_unit: dict[str, StoryUnitDescription] = {}
    for md in discover_description_files(active_cfg.paths.descriptions_dir):
        parsed = parse_description_file(md)
        desc_by_unit[parsed.unit.lower()] = parsed

    day_sums: dict[int, DaySummary] = {}
    for smd in discover_day_summary_files(active_cfg.paths.descriptions_dir):
        dsum = parse_day_summary_file(smd)
        s_errs, s_warns = validate_day_summary(dsum, iptc_max_bytes=tg.iptc_max_bytes, instagram_max_chars=tg.instagram_max_chars)
        for msg in (*s_errs, *s_warns):
            print(f"  [WARN] {smd.name}: {msg}")
        day_sums[dsum.day_num] = dsum

    out_root = active_cfg.paths.output_dir
    if not out_root.is_dir():
        print(f"Output directory does not exist: {out_root} (run 'cairn units' first).")
        return 0

    want_units = {u.strip().lower() for u in args.unit} if args.unit else None
    records: list[dict[str, Any]] = []
    warnings: list[str] = []

    for date_dir in sorted(p for p in out_root.iterdir() if p.is_dir() and len(p.name) == 10 and p.name[4] == "-"):
        date_str = date_dir.name
        maps_dir = date_dir / active_cfg.maps.output_subdir
        tagged_day_nums: set[int] = set()

        for unit_dir in sorted(p for p in date_dir.iterdir() if p.is_dir() and p.name.lower().startswith("day")):
            uid = unit_dir.name
            if want_units is not None and uid.lower() not in want_units:
                continue
            if not args.all and not _matches_day_filter(date_str, uid, args.day):
                continue

            desc = desc_by_unit.get(uid.lower())
            if desc is None:
                warnings.append(f"{uid}: missing description Markdown in {active_cfg.paths.descriptions_dir}")
                continue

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
            for issue in (*u_errs, *u_warns):
                warnings.append(f"{uid}: {issue}")

            if copy_rev and desc.path and desc.path.is_file() and not (args.dry_run or args.validate_only):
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
                    )
                )

            unit_map = maps_dir / f"{uid}_map.jpg"
            if unit_map.is_file() and desc.story:
                records.append(
                    build_exiftool_record(
                        unit_map,
                        caption=desc.story,
                        title=f"{uid} — {desc.title}" if desc.title else uid,
                        tags=desc.tags,
                        write_title=write_title,
                        write_tags=write_tags,
                    )
                )

            if len(uid) >= 5 and uid[3:5].isdigit():
                tagged_day_nums.add(int(uid[3:5]))

        if tag_overview and want_units is None:
            for d_num in sorted(tagged_day_nums):
                ov_map = maps_dir / f"Day{d_num:02d}_overview_map.jpg"
                dsum = day_sums.get(d_num)
                if ov_map.is_file() and dsum is not None and dsum.summary:
                    records.append(
                        build_exiftool_record(
                            ov_map,
                            caption=dsum.summary,
                            title=dsum.title or f"Day {d_num:02d} Overview",
                            tags=dsum.tags,
                            write_title=write_title,
                            write_tags=write_tags,
                        )
                    )

    for w in warnings:
        print(f"  [WARN] {w}")

    if args.validate_only:
        print(f"Validated {len(records)} taggable file target(s) ({len(warnings)} warning(s)).")
        return 0

    if args.dry_run:
        print(f"[DRY RUN] Would tag {len(records)} file(s) via ExifTool ({len(warnings)} warning(s)).")
        return 0

    if not records:
        print("No matching files queued for ExifTool tagging.")
        return 0

    exiftool_bin = resolve_exiftool_binary(args.exiftool, active_cfg.paths.exiftool_path)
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
