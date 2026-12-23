"""
cairn-log :: Story-Unit Validation Gate & ExifTool Tagger Stage (`cairn tag`)
=============================================================================

Performs strict pre-flight validation of ``DayXX_YY_descriptions.md`` files
against exported ``output/<date>/DayXX_YY/`` folders (checking duplicate unit
claims, excluded-file leaks, 1-to-1 filename alignment, and IPTC/Instagram
length limits), then embeds UTF-8 XMP, IPTC, EXIF, and QuickTime metadata in a
single batched ExifTool call per unit. Also supports optional ``DayXX_summary.md``
embedding into ``DayXX_overview_map.jpg`` and read-back ``--verify``.

Runnable via ``cairn tag`` or ``python -m cairn_log.pipeline.tagger``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.photo_sources import match_exclude_pattern
from cairn_log.core.summaries import (
    DaySummary,
    discover_day_summary_files,
    filter_day_summaries,
    find_duplicate_day_summaries,
    parse_day_summary_file,
)
from cairn_log.core.descriptions import (
    MediaEntry,
    StoryUnitDescription,
    discover_description_files,
    filter_descriptions,
    find_duplicate_units,
    parse_description_file,
)

JPEG_EXTS = {".jpg", ".jpeg"}
TIFF_EXTS = {".tif", ".tiff"}
PNG_EXTS = {".png"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v"}
IGNORED_FILENAMES = {"thumbs.db", "desktop.ini", ".ds_store"}


@dataclass
class ValidationResult:
    """Outcome of pre-flight validation for one story unit before tagging."""

    desc: StoryUnitDescription
    unit_dir: Path | None = None
    # Keyed strictly by exact matched filename (lowercased -> (MediaEntry, Path))
    matched_by_filename: dict[str, tuple[MediaEntry, Path]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def matched_files(self) -> list[tuple[MediaEntry, Path]]:
        """Return deterministic filename-sorted ``(MediaEntry, Path)`` pairs."""
        return [
            self.matched_by_filename[key]
            for key in sorted(self.matched_by_filename.keys())
        ]

    @property
    def ok(self) -> bool:
        """Return ``True`` only when zero blocking errors were found."""
        return len(self.errors) == 0




# =============================================================================
# Pre-Flight Validation Gate (Strictly Filename-Keyed)
# =============================================================================

def resolve_unit_directory(desc: StoryUnitDescription, output_root: Path) -> tuple[Path | None, str | None]:
    """Locate the exported ``output/<date>/<unit>/`` folder for a description file.

    Checks ``output/<date>/<unit>`` directly when frontmatter includes ``date``;
    otherwise searches ``output/*/<unit>`` so flat description files still resolve
    cleanly. Returns ``(path, error_message)``.
    """
    if not output_root.exists():
        return None, f"Output directory does not exist: {output_root.resolve()}"

    if desc.date:
        direct = output_root / desc.date / desc.unit
        if direct.is_dir():
            return direct, None

    matches = sorted(
        p for p in output_root.glob(f"*/{desc.unit}") if p.is_dir()
    )
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        found = ", ".join(str(p) for p in matches)
        return None, f"Ambiguous unit folder for {desc.unit}; multiple matches: {found}"

    hint = f"{output_root / desc.date / desc.unit}" if desc.date else f"{output_root}/*/{desc.unit}"
    return None, (
        f"Exported unit folder not found at '{hint}'. "
        "Run export_units.py first to create the output subfolders."
    )


def get_review_destination(
    desc: StoryUnitDescription,
    unit_dir: Path,
    review_subdir: str | None = None,
    cfg: CairnConfig | None = None,
) -> Path:
    """Return the canonical synced copy path inside ``output/<date>/_review/``.

    Always uses ``DayXX_YY_descriptions.md`` so the synced file matches
    ``DayXX_YY_contact_sheet.jpg`` even if the master file in
    ``data/descriptions/`` uses an older naming scheme.
    """
    if review_subdir is None:
        review_subdir = (cfg or load_config()).paths.review_subdir
    day_dir = unit_dir.parent
    review_dir = day_dir / review_subdir if review_subdir else day_dir
    return review_dir / desc.canonical_filename


def sync_description_to_review(
    desc: StoryUnitDescription,
    unit_dir: Path,
    review_subdir: str | None = None,
    cfg: CairnConfig | None = None,
) -> Path:
    """Copy a validated master description file into ``output/<date>/_review/``.

    Uses ``shutil.copy2`` to preserve file timestamps and guards against
    copying a file onto itself. Never modifies the master file in
    ``data/descriptions/``.
    """
    dest_path = get_review_destination(desc, unit_dir, review_subdir=review_subdir, cfg=cfg)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if desc.source_path.resolve() != dest_path.resolve():
        shutil.copy2(desc.source_path, dest_path)
    return dest_path


def validate_unit(
    desc: StoryUnitDescription,
    output_root: Path,
    strict: bool = False,
    cfg: CairnConfig | None = None,
) -> ValidationResult:
    """Validate counts, 1-to-1 filename alignment, non-empty captions, and length limits.

    Matching is strictly filename-based: every ``MediaEntry`` is looked up in
    ``actual_by_lower`` by ``entry.filename.lower()``, completely ignoring both
    Markdown bullet order and ``#NN`` index numbers. Returns a
    ``ValidationResult`` whose ``ok`` property must be ``True`` before ExifTool
    is permitted to tag the unit.
    """
    cfg = cfg or load_config()
    tag_cfg = cfg.tagging
    all_media_exts = cfg.media.all_media_exts

    res = ValidationResult(desc=desc)

    # 1. Story length check (Instagram caption compatibility)
    if desc.story and len(desc.story) > tag_cfg.instagram_story_max_chars:
        msg = (
            f"## Story is {len(desc.story):,} chars "
            f"(exceeds Instagram's {tag_cfg.instagram_story_max_chars:,}-char limit)."
        )
        if strict:
            res.errors.append(msg)
        else:
            res.warnings.append(msg)

    # 2. Resolve exported story-unit folder under output/
    unit_dir, dir_err = resolve_unit_directory(desc, output_root)
    if dir_err or unit_dir is None:
        res.errors.append(dir_err or "Unit directory could not be resolved.")
        return res
    res.unit_dir = unit_dir

    # 3. Inventory actual media files inside output/<date>/<unit>/ keyed by filename
    actual_by_lower: dict[str, Path] = {}
    unexpected_files: list[str] = []
    for child in sorted(p for p in unit_dir.iterdir() if p.is_file()):
        low_name = child.name.lower()
        if low_name in IGNORED_FILENAMES or child.name.endswith("_original"):
            continue
        if child.suffix.lower() in all_media_exts:
            actual_by_lower[low_name] = child
        else:
            unexpected_files.append(child.name)

    if unexpected_files:
        res.warnings.append(
            f"Ignored non-media file(s) in {unit_dir.name}: {', '.join(unexpected_files)}"
        )

    actual_count = len(actual_by_lower)
    md_count = len(desc.media)

    # 4. Validate counts (Markdown entries vs. actual folder files vs. expected_count)
    if md_count == 0:
        res.errors.append("No entries found under '## Media'.")
    if desc.expected_count is not None and desc.expected_count != md_count:
        res.errors.append(
            f"Frontmatter expected_count={desc.expected_count}, "
            f"but ## Media has {md_count} entries."
        )
    if desc.expected_count is not None and desc.expected_count != actual_count:
        res.errors.append(
            f"Frontmatter expected_count={desc.expected_count}, "
            f"but {unit_dir} contains {actual_count} media files."
        )
    if md_count != actual_count:
        res.errors.append(
            f"Count mismatch: {desc.source_path.name} lists {md_count} items, "
            f"but {unit_dir} contains {actual_count} media files."
        )

    # 5. Match every Markdown entry strictly by filename (order-independent)
    seen_filenames: set[str] = set()
    matched_by_filename: dict[str, tuple[MediaEntry, Path]] = {}

    for entry in desc.media:
        low_fn = entry.filename.lower()

        if low_fn in seen_filenames:
            res.errors.append(
                f"Line {entry.line_no}: Duplicate media entry for filename '{entry.filename}'."
            )
            continue
        seen_filenames.add(low_fn)

        if not entry.description.strip():
            res.errors.append(
                f"Line {entry.line_no}: Empty description for '{entry.filename}'."
            )

        # Check character and UTF-8 byte lengths (Google Photos & IPTC)
        char_len = len(entry.description)
        byte_len = len(entry.description.encode("utf-8"))
        if byte_len > tag_cfg.iptc_max_bytes:
            msg = (
                f"Line {entry.line_no} ({entry.filename}): Description is {byte_len:,} UTF-8 bytes "
                f"(exceeds IPTC {tag_cfg.iptc_max_bytes:,}-byte limit)."
            )
            if strict:
                res.errors.append(msg)
            else:
                res.warnings.append(msg)
        elif char_len > tag_cfg.google_photos_warn_chars:
            res.warnings.append(
                f"Line {entry.line_no} ({entry.filename}): Description is {char_len:,} chars "
                f"(above {tag_cfg.google_photos_warn_chars:,}-char Google Photos comfort zone)."
            )

        # Primary lookup: exact filename match inside the output unit directory
        actual_path = actual_by_lower.get(low_fn)
        if actual_path is None:
            res.errors.append(
                f"Line {entry.line_no}: File '{entry.filename}' listed in Markdown "
                f"was not found in {unit_dir}."
            )
        else:
            if actual_path.name != entry.filename:
                res.warnings.append(
                    f"Line {entry.line_no}: Filename case differs ('{entry.filename}' vs '{actual_path.name}')."
                )
            matched_by_filename[low_fn] = (entry, actual_path)

    # Detect any media files sitting in the output folder missing from the .md file
    if cfg.media.exclude_files:
        stale_excluded = [
            p.name
            for p in actual_by_lower.values()
            if match_exclude_pattern(p.name, unit_dir.parent.name, cfg.media.exclude_files) is not None
        ]
        if stale_excluded:
            res.errors.append(
                f"Excluded file(s) listed in media.exclude_files still exist in {unit_dir}: "
                f"{', '.join(stale_excluded)} (re-run `cairn units` or delete them from output/)."
            )

    extra_in_folder = [
        p.name for low, p in actual_by_lower.items() if low not in seen_filenames
    ]
    if extra_in_folder:
        res.errors.append(
            f"Untagged file(s) present in {unit_dir} but missing from {desc.source_path.name}: "
            f"{', '.join(extra_in_folder)}"
        )

    res.matched_by_filename = matched_by_filename
    return res


# =============================================================================
# ExifTool Discovery, Metadata Payload Builder & Batch Execution
# =============================================================================

def find_exiftool(
    explicit_path: Path | None = None,
    config_path_val: Path | None = None,
) -> Path:
    """Locate the ``exiftool`` / ``exiftool.exe`` executable on the local machine.

    Search order:
      1. ``explicit_path`` CLI flag (``--exiftool``)
      2. ``paths.exiftool_path`` from ``config.yml`` or ``EXIFTOOL_PATH`` env var
      3. System ``PATH`` (``shutil.which``)
      4. Common local project and Windows installation directories

    Raises:
        FileNotFoundError: With step-by-step Windows setup instructions if not found.
    """
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(explicit_path)
    if config_path_val:
        candidates.append(config_path_val)

    env_val = os.environ.get("EXIFTOOL_PATH")
    if env_val:
        candidates.append(Path(env_val))

    for name in ("exiftool", "exiftool.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

    # Project-local & standard Windows install locations
    candidates.extend(
        [
            Path("exiftool.exe"),
            Path("tools/exiftool.exe"),
            Path("tools/exiftool/exiftool.exe"),
            Path(r"C:\Tools\ExifTool\exiftool.exe"),
            Path(r"C:\Program Files\ExifTool\exiftool.exe"),
            Path(r"C:\Windows\exiftool.exe"),
        ]
    )

    for cand in candidates:
        if cand and cand.is_file():
            return cand.resolve()

    raise FileNotFoundError(
        "ExifTool executable was not found.\n\n"
        "Windows one-time setup:\n"
        "  1. Download the Windows 64-bit zip from https://exiftool.org/\n"
        "  2. Extract the zip and rename 'exiftool(-k).exe' to 'exiftool.exe'\n"
        "     (keep the companion 'exiftool_files' folder beside exiftool.exe).\n"
        "  3. Place both in C:\\Tools\\ExifTool\\ (or cairn-log/tools/), set paths.exiftool_path\n"
        "     in config.yml, add the folder to Windows PATH, or pass --exiftool.\n"
        "  (Tip: Run with --dry-run to validate your Markdown files without ExifTool.)"
    )


def build_exiftool_record(
    file_path: Path,
    description: str,
    title: str | None,
    tags: list[str],
    video_exts: frozenset[str] | set[str] = VIDEO_EXTS,
) -> dict[str, Any]:
    """Build one ExifTool ``-json=`` import dictionary bound to ``file_path``'s exact filename.

    Each file type receives the exact overlapping metadata tags read by Windows
    File Explorer, Google Photos, Adobe Lightroom, and Apple Photos without
    emitting cross-format tag warnings.
    """
    ext = file_path.suffix.lower()
    record: dict[str, Any] = {
        "SourceFile": str(file_path.resolve()).replace("\\", "/"),
    }

    if ext in JPEG_EXTS:
        record["IPTC:CodedCharacterSet"] = "UTF8"
        record["XMP-dc:Description"] = description
        record["IPTC:Caption-Abstract"] = description
        record["EXIF:ImageDescription"] = description
        record["EXIF:XPComment"] = description
        record["EXIF:XPSubject"] = description

        if title:
            record["XMP-dc:Title"] = title
            record["IPTC:ObjectName"] = title
            record["EXIF:XPTitle"] = title

        if tags:
            record["XMP-dc:Subject"] = list(tags)
            record["IPTC:Keywords"] = list(tags)
            record["EXIF:XPKeywords"] = "; ".join(tags)

    elif ext in video_exts:
        record["XMP-dc:Description"] = description
        record["QuickTime:Description"] = description
        record["QuickTime:Comment"] = description
        record["ItemList:Description"] = description
        record["ItemList:Comment"] = description

        if title:
            record["XMP-dc:Title"] = title
            record["QuickTime:Title"] = title
            record["ItemList:Title"] = title

        if tags:
            record["XMP-dc:Subject"] = list(tags)
            record["QuickTime:Keywords"] = ", ".join(tags)

    elif ext in PNG_EXTS:
        record["XMP-dc:Description"] = description
        record["PNG:Description"] = description
        if title:
            record["XMP-dc:Title"] = title
            record["PNG:Title"] = title
        if tags:
            record["XMP-dc:Subject"] = list(tags)

    elif ext in TIFF_EXTS:
        record["IPTC:CodedCharacterSet"] = "UTF8"
        record["XMP-dc:Description"] = description
        record["IPTC:Caption-Abstract"] = description
        record["EXIF:ImageDescription"] = description
        record["EXIF:XPComment"] = description
        record["EXIF:XPSubject"] = description
        if title:
            record["XMP-dc:Title"] = title
            record["IPTC:ObjectName"] = title
            record["EXIF:XPTitle"] = title
        if tags:
            record["XMP-dc:Subject"] = list(tags)
            record["IPTC:Keywords"] = list(tags)
            record["EXIF:XPKeywords"] = "; ".join(tags)

    else:
        # HEIC / HEIF / WebP
        record["XMP-dc:Description"] = description
        record["EXIF:ImageDescription"] = description
        record["EXIF:XPComment"] = description
        record["EXIF:XPSubject"] = description
        if title:
            record["XMP-dc:Title"] = title
            record["EXIF:XPTitle"] = title
        if tags:
            record["XMP-dc:Subject"] = list(tags)
            record["EXIF:XPKeywords"] = "; ".join(tags)

    return record


def apply_unit_metadata(
    validation: ValidationResult,
    exiftool_bin: Path,
    cfg: CairnConfig | None = None,
) -> subprocess.CompletedProcess[str]:
    """Write validated metadata to every file in one story unit in a single ExifTool batch.

    Uses ExifTool's ``-json=<file>`` import together with a UTF-8 filelist
    argfile (``-@ <filelist>``). ExifTool resolves every JSON record strictly by
    its ``SourceFile`` path (filename), independent of file order.
    """
    video_exts = cfg.media.video_exts if cfg else VIDEO_EXTS
    desc = validation.desc
    records = [
        build_exiftool_record(
            file_path=file_path,
            description=entry.description,
            title=desc.title,
            tags=desc.tags,
            video_exts=video_exts,
        )
        for entry, file_path in validation.matched_files
    ]
    target_paths = [rec["SourceFile"] for rec in records]

    with tempfile.TemporaryDirectory(prefix="cairn_exif_") as tmp_dir:
        tmp = Path(tmp_dir)
        json_path = tmp / "metadata.json"
        files_path = tmp / "files.txt"

        json_path.write_text(
            json.dumps(records, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        files_path.write_text("\n".join(target_paths) + "\n", encoding="utf-8")

        cmd = [
            str(exiftool_bin),
            f"-json={json_path}",
            "-charset", "utf8",
            "-charset", "filename=utf8",
            "-charset", "iptc=utf8",
            "-api", "LargeFileSupport=1",
            "-overwrite_original",  # Safe: output/ contains disposable copies only
            "-P",                   # Preserve original file modification timestamps
            "-@", str(files_path),
        ]

        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )


def verify_sample_readback(
    validation: ValidationResult,
    exiftool_bin: Path,
    cfg: CairnConfig | None = None,
) -> list[str]:
    """Read back written tags on sample photo/video files in the unit for confirmation."""
    video_exts = cfg.media.video_exts if cfg else VIDEO_EXTS
    samples: list[Path] = []
    for _, p in validation.matched_files:
        if p.suffix.lower() not in video_exts:
            samples.append(p)
            break
    for _, p in validation.matched_files:
        if p.suffix.lower() in video_exts:
            samples.append(p)
            break

    lines: list[str] = []
    if not samples:
        return lines

    cmd = [
        str(exiftool_bin),
        "-json",
        "-charset", "utf8",
        "-charset", "filename=utf8",
        "-XMP-dc:Title",
        "-XMP-dc:Description",
        "-XMP-dc:Subject",
        "-IPTC:Caption-Abstract",
        "-EXIF:XPComment",
        "-ItemList:Comment",
        "-QuickTime:Description",
        *[str(p.resolve()) for p in samples],
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return [f"  [VERIFY-WARN] Could not read back tags: {proc.stderr.strip()}"]

    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ["  [VERIFY-WARN] Unexpected non-JSON response during read-back."]

    for item in parsed:
        fname = Path(item.get("SourceFile", "")).name
        title_v = item.get("Title") or "-"
        desc_v = item.get("Description") or item.get("Caption-Abstract") or item.get("XPComment") or "-"
        if isinstance(desc_v, str) and len(desc_v) > 72:
            desc_v = desc_v[:69] + "..."
        subj_v = item.get("Subject")
        tags_s = ", ".join(subj_v) if isinstance(subj_v, list) else str(subj_v or "-")
        lines.append(f"  [VERIFY] {fname}: Title='{title_v}' | Tags=[{tags_s}] | Desc='{desc_v}'")
    return lines




@dataclass
class OverviewMapValidationResult:
    """Validation outcome pairing one ``DayXX_summary.md`` with its ``DayXX_overview_map.jpg``."""

    summary: DaySummary
    map_path: Path | None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    missing_map: bool = False

    @property
    def ok(self) -> bool:
        """Return ``True`` when the summary is valid and its target overview map exists."""
        return (not self.errors) and (not self.missing_map) and (self.map_path is not None)


def resolve_overview_map_path(
    summary: DaySummary,
    output_root: Path,
    maps_subdir: str = "_maps",
) -> Path | None:
    """Locate ``output/<date>/_maps/DayXX_overview_map.jpg`` for a parsed ``DaySummary``."""
    if not output_root.exists():
        return None

    target_name = summary.overview_map_filename
    if summary.date:
        day_dir = output_root / summary.date
        maps_dir = day_dir / maps_subdir if maps_subdir else day_dir
        direct = maps_dir / target_name
        if direct.is_file():
            return direct
        if maps_dir.is_dir():
            low_target = target_name.lower()
            for cand in maps_dir.iterdir():
                if cand.is_file() and cand.name.lower() == low_target:
                    return cand

    # Fallback search across date directories if date is omitted or differs
    pattern = f"*/{maps_subdir}/{target_name}" if maps_subdir else f"*/{target_name}"
    matches = sorted(p for p in output_root.glob(pattern) if p.is_file())
    if len(matches) == 1:
        return matches[0]
    return None


def validate_day_summary(
    summary: DaySummary,
    output_root: Path,
    maps_subdir: str = "_maps",
    strict: bool = False,
    cfg: CairnConfig | None = None,
) -> OverviewMapValidationResult:
    """Validate one ``DayXX_summary.md`` against IPTC/XMP limits and locate ``DayXX_overview_map.jpg``."""
    iptc_max = cfg.tagging.iptc_max_bytes if cfg else IPTC_CAPTION_MAX_BYTES
    insta_max = cfg.tagging.instagram_story_max_chars if cfg else INSTAGRAM_STORY_MAX_CHARS

    map_path = resolve_overview_map_path(summary, output_root, maps_subdir=maps_subdir)
    res = OverviewMapValidationResult(
        summary=summary,
        map_path=map_path,
        missing_map=(map_path is None),
    )

    if not summary.summary.strip():
        res.errors.append(f"{summary.source_path.name}: Empty ## Summary section — nothing to embed.")

    if summary.title and len(summary.title) > 64:
        msg = (
            f"Frontmatter title is {len(summary.title)} chars (> 64-char legacy IPTC:ObjectName limit); "
            "XMP-dc:Title and EXIF:XPTitle keep the full string."
        )
        if strict:
            res.errors.append(msg)
        else:
            res.warnings.append(msg)

    sum_bytes = len(summary.summary.encode("utf-8"))
    if sum_bytes > iptc_max:
        msg = (
            f"## Summary is {sum_bytes:,} UTF-8 bytes (> {iptc_max:,}-byte IPTC:Caption-Abstract cap); "
            "XMP-dc:Description and EXIF:XPComment preserve the full text."
        )
        if strict:
            res.errors.append(msg)
        else:
            res.warnings.append(msg)
    elif len(summary.summary) > insta_max:
        msg = f"## Summary is {len(summary.summary):,} chars (exceeds {insta_max:,}-char limit)."
        if strict:
            res.errors.append(msg)
        else:
            res.warnings.append(msg)

    return res


def apply_overview_map_metadata(
    validation: OverviewMapValidationResult,
    exiftool_bin: Path,
    cfg: CairnConfig | None = None,
) -> subprocess.CompletedProcess[str]:
    """Embed a validated ``DayXX_summary.md`` title, tags, and summary into ``DayXX_overview_map.jpg``."""
    if validation.map_path is None:
        raise RuntimeError("Overview map validation passed without a resolved map_path.")
    video_exts = cfg.media.video_exts if cfg else VIDEO_EXTS
    summary = validation.summary
    record = build_exiftool_record(
        file_path=validation.map_path,
        description=summary.summary,
        title=summary.title,
        tags=summary.tags,
        video_exts=video_exts,
    )

    with tempfile.TemporaryDirectory(prefix="cairn_exif_map_") as tmp_dir:
        tmp = Path(tmp_dir)
        json_path = tmp / "metadata.json"
        files_path = tmp / "files.txt"
        json_path.write_text(json.dumps([record], ensure_ascii=False, indent=2), encoding="utf-8")
        files_path.write_text(record["SourceFile"] + "\n", encoding="utf-8")

        cmd = [
            str(exiftool_bin),
            f"-json={json_path}",
            "-charset", "utf8",
            "-charset", "filename=utf8",
            "-charset", "iptc=utf8",
            "-api", "LargeFileSupport=1",
            "-overwrite_original",
            "-P",
            "-@", str(files_path),
        ]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )


def verify_overview_map_readback(map_path: Path, exiftool_bin: Path) -> list[str]:
    """Read back written EXIF/IPTC/XMP tags from a tagged ``DayXX_overview_map.jpg``."""
    cmd = [
        str(exiftool_bin),
        "-json",
        "-charset", "utf8",
        "-charset", "filename=utf8",
        "-XMP-dc:Title",
        "-XMP-dc:Description",
        "-XMP-dc:Subject",
        "-IPTC:Caption-Abstract",
        "-EXIF:XPComment",
        str(map_path.resolve()),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return [f"  [VERIFY-WARN] Could not read back tags: {proc.stderr.strip()}"]
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ["  [VERIFY-WARN] Unexpected non-JSON response during read-back."]

    lines: list[str] = []
    for item in parsed:
        fname = Path(item.get("SourceFile", "")).name
        title_v = item.get("Title") or "-"
        desc_v = item.get("Description") or item.get("Caption-Abstract") or item.get("XPComment") or "-"
        if isinstance(desc_v, str) and len(desc_v) > 72:
            desc_v = desc_v[:69] + "..."
        subj_v = item.get("Subject")
        tags_s = ", ".join(subj_v) if isinstance(subj_v, list) else str(subj_v or "-")
        lines.append(f"  [VERIFY] {fname}: Title='{title_v}' | Tags=[{tags_s}] | Desc='{desc_v}'")
    return lines


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``tag`` subcommand arguments onto ``parser``."""
    parser.add_argument("--unit", nargs="+", help="Specific story-unit ID(s) to process (e.g., Day01_01 Day01_02).")
    parser.add_argument("--day", nargs="+", help="Trip day number(s) (e.g., 1 2) or ISO date(s) (e.g., 2026-11-22).")
    parser.add_argument("--all", action="store_true", help="Process all description files (default if no filter).")
    parser.add_argument("--dry-run", action="store_true", help="Validate without modifying or copying any files.")
    parser.add_argument("--strict", action="store_true", help="Treat IPTC and Instagram length warnings as hard errors.")
    parser.add_argument("--verify", action="store_true", help="Read back written metadata from sample files after tagging.")
    rev_group = parser.add_mutually_exclusive_group()
    rev_group.add_argument("--copy-review", dest="copy_review", action="store_true", default=None, help="Copy validated descriptions into _review/ (off by default).")
    rev_group.add_argument("--no-copy-review", dest="copy_review", action="store_false", help="Skip copying validated descriptions into _review/.")
    ov_group = parser.add_mutually_exclusive_group()
    ov_group.add_argument(
        "--tag-overview-maps",
        dest="tag_overview_maps",
        action="store_true",
        default=None,
        help="Embed DayXX_summary.md title, tags, and summary into DayXX_overview_map.jpg (off by default).",
    )
    ov_group.add_argument(
        "--no-tag-overview-maps",
        dest="tag_overview_maps",
        action="store_false",
        help="Skip embedding DayXX_summary.md into DayXX_overview_map.jpg even if enabled in config.",
    )
    parser.add_argument(
        "--overview-maps-only",
        action="store_true",
        help="Only tag DayXX_overview_map.jpg files from DayXX_summary.md (skip story-unit media).",
    )
    parser.add_argument("--descriptions-dir", type=Path, default=None, help="Override paths.descriptions_dir.")
    parser.add_argument("--output-dir", type=Path, default=None, help="Override paths.output_dir.")
    parser.add_argument("--exiftool", type=Path, default=None, help="Override paths.exiftool_path.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI options for metadata tagging."""
    parser = argparse.ArgumentParser(
        description="Validate descriptions and embed titles/tags/captions into exported media via ExifTool."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Validate descriptions and embed metadata into exported story-unit media via ExifTool."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))

    descriptions_dir = args.descriptions_dir or cfg.paths.descriptions_dir
    output_dir = args.output_dir or cfg.paths.output_dir
    copy_to_review = cfg.tagging.sync_to_review if args.copy_review is None else args.copy_review
    overview_maps_only = bool(getattr(args, "overview_maps_only", False))
    tag_ov_arg = getattr(args, "tag_overview_maps", None)
    do_overview_maps = True if overview_maps_only else (
        cfg.tagging.tag_overview_maps if tag_ov_arg is None else tag_ov_arg
    )
    review_subdir = cfg.paths.review_subdir
    maps_subdir = cfg.maps.output_subdir

    print("=" * 96)
    print(
        f"CAIRN-LOG :: MEDIA METADATA TAGGER  "
        f"(dry_run={args.dry_run}, strict={args.strict}, verify={args.verify}, "
        f"sync_review={copy_to_review}, overview_maps={do_overview_maps})"
    )
    print("=" * 96)

    targets: list[StoryUnitDescription] = []
    parse_errors = 0
    if not overview_maps_only:
        md_files = discover_description_files(descriptions_dir)
        if not md_files and not do_overview_maps:
            print(f"No .md description files found in {descriptions_dir.resolve()}.")
            return 0
        parsed: list[StoryUnitDescription] = []
        for md_path in md_files:
            try:
                parsed.append(parse_description_file(md_path))
            except Exception as exc:
                parse_errors += 1
                print(f"[PARSE ERROR] {md_path}: {exc}")
        targets = parsed if args.all else filter_descriptions(parsed, args.unit, args.day)
        targets.sort(key=lambda d: (d.date or "", d.unit.lower(), str(d.source_path)))

    # Discover optional DayXX_summary.md files when overview-map tagging is enabled
    ov_targets: list[DaySummary] = []
    run_ov_stage = do_overview_maps and (overview_maps_only or not args.unit or bool(args.day) or bool(args.all))
    if run_ov_stage:
        summary_files = discover_day_summary_files(descriptions_dir)
        parsed_ov: list[DaySummary] = []
        for sm_path in summary_files:
            try:
                parsed_ov.append(parse_day_summary_file(sm_path))
            except Exception as exc:
                parse_errors += 1
                print(f"[PARSE ERROR] {sm_path}: {exc}")
        ov_targets = parsed_ov if (args.all or not args.day) else filter_day_summaries(parsed_ov, args.day)
        ov_targets.sort(key=lambda s: (s.date or "", s.canonical_day_id.lower(), str(s.source_path)))

    if not targets and not ov_targets:
        if overview_maps_only:
            print(f"No matching DayXX_summary.md files found in {descriptions_dir.resolve()}.")
        else:
            print("No matching description files for the requested --unit / --day filter.")
        return 1 if parse_errors else 0

    dup_units = find_duplicate_units(targets)
    dup_days = find_duplicate_day_summaries(ov_targets)

    exiftool_bin: Path | None = None
    if not args.dry_run:
        exiftool_bin = find_exiftool(args.exiftool, config_path_val=cfg.paths.exiftool_path)
        print(f"ExifTool: {exiftool_bin}")

    units_ok = 0
    units_failed = parse_errors
    total_files_tagged = 0
    total_review_synced = 0
    ov_ok = 0
    ov_skipped = 0
    reported_dup_units: set[str] = set()
    reported_dup_days: set[str] = set()

    for desc in targets:
        uid_low = desc.unit.lower()
        if uid_low in dup_units:
            if uid_low not in reported_dup_units:
                reported_dup_units.add(uid_low)
                units_failed += 1
                dups = ", ".join(str(d.source_path) for d in dup_units[uid_low])
                print(f"\n[{desc.unit}] [ERROR] Duplicate description files found for unit '{desc.unit}':")
                print(f"  Files : {dups}")
                print("  [SKIP]  Remove or archive the duplicate file — zero files modified in this unit.")
            continue

        val = validate_unit(desc, output_dir, strict=args.strict, cfg=cfg)
        n_vid = sum(1 for _, p in val.matched_files if p.suffix.lower() in cfg.media.video_exts)
        n_img = len(val.matched_files) - n_vid

        rel_src = desc.source_path
        try:
            rel_src = desc.source_path.relative_to(descriptions_dir)
        except ValueError:
            pass

        print(f"\n[{desc.unit}] {rel_src} -> {val.unit_dir or '<UNRESOLVED>'}")
        if desc.title:
            print(f"  Title   : {desc.title}")
        if desc.time:
            print(f"  Time    : {desc.time}")
        if desc.tags:
            print(f"  Tags    : {', '.join(desc.tags)}")
        print(
            f"  Items   : {len(desc.media)} listed ({n_img} photos/screenshots, {n_vid} videos; matched by filename) | "
            f"Story: {len(desc.story):,} chars"
        )

        for warn in val.warnings:
            print(f"  [WARN]  {warn}")

        if not val.ok:
            units_failed += 1
            for err in val.errors:
                print(f"  [ERROR] {err}")
            print("  [SKIP]  Validation failed — zero files modified in this unit.")
            continue

        if val.unit_dir is None:
            raise RuntimeError(f"Validated unit {desc.unit} is missing unit_dir.")
        review_dest = get_review_destination(desc, val.unit_dir, review_subdir=review_subdir, cfg=cfg)

        if args.dry_run:
            units_ok += 1
            sync_note = f"; would sync -> {review_dest}" if copy_to_review else ""
            print(
                f"  [DRY-RUN OK] All {len(val.matched_files)} file(s) validated by filename "
                f"and ready to tag{sync_note}."
            )
            continue

        if exiftool_bin is None:
            raise RuntimeError("ExifTool binary was not resolved for live tagging.")
        proc = apply_unit_metadata(val, exiftool_bin, cfg=cfg)
        if proc.returncode != 0:
            units_failed += 1
            print(f"  [EXIFTOOL ERROR] exit={proc.returncode}")
            if proc.stdout.strip():
                print(f"    stdout: {proc.stdout.strip()}")
            if proc.stderr.strip():
                print(f"    stderr: {proc.stderr.strip()}")
            continue

        units_ok += 1
        total_files_tagged += len(val.matched_files)
        summary_line = " | ".join(
            ln.strip() for ln in proc.stdout.splitlines() if ln.strip()
        )
        print(f"  [OK] Tagged {len(val.matched_files)} file(s). ({summary_line or 'done'})")
        if proc.stderr.strip():
            for err_ln in proc.stderr.splitlines():
                if err_ln.strip():
                    print(f"  [EXIFTOOL NOTE] {err_ln.strip()}")

        if copy_to_review:
            synced_path = sync_description_to_review(desc, val.unit_dir, review_subdir=review_subdir, cfg=cfg)
            total_review_synced += 1
            print(f"  [OK] Synced review copy -> {synced_path}")

        if args.verify:
            for vline in verify_sample_readback(val, exiftool_bin, cfg=cfg):
                print(vline)

    # Optional stage: embed DayXX_summary.md metadata into DayXX_overview_map.jpg
    for summary in ov_targets:
        did_low = summary.canonical_day_id.lower()
        if did_low in dup_days:
            if did_low not in reported_dup_days:
                reported_dup_days.add(did_low)
                units_failed += 1
                dups = ", ".join(str(s.source_path) for s in dup_days[did_low])
                print(f"\n[{summary.canonical_day_id} overview] [ERROR] Duplicate day summary files found:")
                print(f"  Files : {dups}")
                print("  [SKIP]  Remove or archive the duplicate summary — overview map untouched.")
            continue

        ov_val = validate_day_summary(summary, output_dir, maps_subdir=maps_subdir, strict=args.strict, cfg=cfg)
        rel_src = summary.source_path
        try:
            rel_src = summary.source_path.relative_to(descriptions_dir)
        except ValueError:
            pass

        print(f"\n[{summary.canonical_day_id} overview] {rel_src} -> {ov_val.map_path or '<NOT RENDERED YET>'}")
        if summary.title:
            print(f"  Title   : {summary.title}")
        if summary.tags:
            print(f"  Tags    : {', '.join(summary.tags)}")
        print(f"  Summary : {len(summary.summary):,} chars ({len(summary.summary.encode('utf-8')):,} UTF-8 bytes)")

        for warn in ov_val.warnings:
            print(f"  [WARN]  {warn}")

        if ov_val.errors:
            units_failed += 1
            for err in ov_val.errors:
                print(f"  [ERROR] {err}")
            print("  [SKIP]  Validation failed — overview map untouched.")
            continue

        if ov_val.missing_map:
            ov_skipped += 1
            print(
                f"  [SKIP]  {summary.overview_map_filename} not found under {output_dir} "
                "(run `cairn maps` first, then `cairn tag --overview-maps-only`)."
            )
            continue

        if ov_val.map_path is None:
            raise RuntimeError(f"Validated overview map {ov_val.summary.day_id} is missing map_path.")
        if args.dry_run:
            ov_ok += 1
            print(f"  [DRY-RUN OK] Ready to embed day summary into {ov_val.map_path.name}.")
            continue

        if exiftool_bin is None:
            raise RuntimeError("ExifTool binary was not resolved for overview map tagging.")
        proc = apply_overview_map_metadata(ov_val, exiftool_bin, cfg=cfg)
        if proc.returncode != 0:
            units_failed += 1
            print(f"  [EXIFTOOL ERROR] exit={proc.returncode}")
            if proc.stdout.strip():
                print(f"    stdout: {proc.stdout.strip()}")
            if proc.stderr.strip():
                print(f"    stderr: {proc.stderr.strip()}")
            continue

        ov_ok += 1
        total_files_tagged += 1
        summary_line = " | ".join(ln.strip() for ln in proc.stdout.splitlines() if ln.strip())
        print(f"  [OK] Tagged overview map {ov_val.map_path.name}. ({summary_line or 'done'})")
        if proc.stderr.strip():
            for err_ln in proc.stderr.splitlines():
                if err_ln.strip():
                    print(f"  [EXIFTOOL NOTE] {err_ln.strip()}")

        if args.verify:
            for vline in verify_overview_map_readback(ov_val.map_path, exiftool_bin):
                print(vline)

    print("\n" + "=" * 96)
    if args.dry_run:
        mode_lbl = "VALIDATED (dry-run)"
    else:
        sync_lbl = f", {total_review_synced} synced to {review_subdir}/" if (copy_to_review and review_subdir) else (
            f", {total_review_synced} synced" if copy_to_review else ""
        )
        mode_lbl = f"TAGGED ({total_files_tagged} files{sync_lbl})"
    if (not args.dry_run) and (units_ok > 0 or ov_ok > 0):
        snap = save_resolved_config(cfg, command_name="tag")
        print(f"Config snap : {snap}")

    ov_part = ""
    if ov_ok or ov_skipped:
        skip_s = f", {ov_skipped} unrendered skipped" if ov_skipped else ""
        ov_part = f", {ov_ok} overview map(s){skip_s}"
    print(f"SUMMARY: {units_ok} unit(s){ov_part} {mode_lbl}, {units_failed} failed.")
    return 1 if units_failed > 0 else 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.tagger``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())