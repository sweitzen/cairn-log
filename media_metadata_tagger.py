"""
cairn-log :: Story-Unit Description Parser, Validator & Lossless Media Tagger
=============================================================================

Purpose
-------
Reads human-edited, per-story-unit Markdown description files stored in
``data/descriptions/`` and losslessly embeds each file's individual caption,
unit title, and frontmatter tags into the exported copies inside ``output/``
using **ExifTool**—then copies each validated Markdown file into the day's
``output/<YYYY-MM-DD>/_review/`` bundle alongside ``manifest.md`` and the
numbered contact sheets.

This module is strictly non-destructive toward raw source data: original files
in ``data/photos/``, ``data/gpx/``, and ``data/descriptions/`` are never moved,
renamed, or modified. Only the exported story-unit copies under
``output/<YYYY-MM-DD>/DayXX_YY/`` and synced review copies under
``output/<YYYY-MM-DD>/_review/`` are written (with original media modification
timestamps preserved via ExifTool ``-P``).

Filename-First Matching Guarantee
---------------------------------
Every entry under ``## Media`` is matched to its target file **strictly by
filename** (case-insensitive on disk lookup, never by list position or ``#NN``
index). Even if photos in a Markdown file appear out of chronological order,
have reordered ``#NN`` numbers, or differ from directory sort order, every
caption is guaranteed to land on the exact named file.

In addition to tagging local media files, the Markdown parser and data classes
(``StoryUnitDescription``, ``MediaEntry``, ``parse_description_file``) are
intentionally self-contained so future apps—such as an Instagram, Facebook, or
blog publisher—can import this module directly to read each unit's ``## Story``
narrative, frontmatter metadata (including ``time``, ``location``,
``trail_mile``, and ``elevation_ft``), and per-item ``## Media`` captions.

Directory Layout
----------------
Expected master inputs (per-day subfolders recommended; flat layout also works)::

    cairn-log/
    ├── media_metadata_tagger.py
    ├── data/
    │   └── descriptions/
    │       └── 2026-11-22/
    │           ├── Day01_01_descriptions.md
    │           ├── Day01_02_descriptions.md
    │           └── Day01_03_descriptions.md
    └── output/
        └── 2026-11-22/
            ├── _review/                        # Auto-synced copies placed beside sheets & manifest
            │   ├── manifest.md
            │   ├── Day01_01_contact_sheet.jpg
            │   ├── Day01_01_descriptions.md
            │   └── ...
            ├── Day01_01/                       # Exported photos, screenshots & .mp4 clips
            ├── Day01_02/
            └── Day01_03/

Markdown Schema (One File Per Story Unit)
-----------------------------------------
Each ``.md`` file uses YAML frontmatter followed by ``## Story`` (unit-level
narrative; NOT written to individual files) and ``## Media`` (1-to-1 per-file
captions keyed by filename)::

    ---
    unit: Day01_03
    date: 2026-11-22
    title: "Dripping Springs Junction, Sunset Alpenglow & Nightfall at Santa Maria Spring"
    location: "Dripping Springs Junction to Santa Maria Spring, Hermit Trail, Grand Canyon National Park"
    trail_mile: "1.79–2.37 mi"
    elevation_ft: "5,108 -> 4,856 ft (net -1,722 ft)"
    time: "5:14 PM – 7:50 PM MST (2h 36m)"
    expected_count: 19
    tags:
    - Grand Canyon
    - Hermit Trail
    - Dripping Springs
    - Santa Maria Spring
    - Day01_03
    ---

    ## Story

    Overall Facebook/Instagram post narrative for this story unit...

    ## Media

    - **#01** (`20261122_171441.jpg`): Caption for this exact filename.
    - **#02** (`20261122_171449.jpg`): Caption for this exact filename.

Note on Frontmatter ``time``:
  ``time`` (along with ``location``, ``trail_mile``, and ``elevation_ft``) is
  parsed as a first-class story-unit attribute for reporting and downstream
  publishing apps. It is **not** written over individual photos' EXIF capture
  timestamps (``DateTimeOriginal``), which remain untouched.

Metadata Field Mapping (Cross-App Compatibility)
------------------------------------------------
Writes UTF-8 metadata losslessly (without re-compressing image pixels or video
streams) across overlapping standards so **Windows File Explorer**, **Google
Photos**, **Adobe Lightroom**, and Apple Photos all display the same values:

- **JPEG (`.jpg`, `.jpeg`, including `*_GPS Status.jpg` screenshots):**
  - *Description:* ``XMP-dc:Description``, ``IPTC:Caption-Abstract``,
    ``EXIF:ImageDescription``, ``EXIF:XPComment``, ``EXIF:XPSubject``
  - *Title (unit title):* ``XMP-dc:Title``, ``IPTC:ObjectName``,
    ``EXIF:XPTitle``
  - *Tags (keywords):* ``XMP-dc:Subject`` (list), ``IPTC:Keywords`` (list),
    ``EXIF:XPKeywords`` (semicolon-delimited for Windows)
  - *Encoding:* ``IPTC:CodedCharacterSet = "UTF8"``
- **MP4 / MOV / M4V videos (`.mp4`, `.mov`, `.m4v`):**
  - *Description:* ``XMP-dc:Description``, ``QuickTime:Description``,
    ``QuickTime:Comment``, ``ItemList:Description``, ``ItemList:Comment``
  - *Title (unit title):* ``XMP-dc:Title``, ``QuickTime:Title``,
    ``ItemList:Title``
  - *Tags (keywords):* ``XMP-dc:Subject`` (list), ``QuickTime:Keywords``
    (comma-delimited)
- **PNG (`.png`):**
  - *Description:* ``XMP-dc:Description``, ``PNG:Description``
  - *Title:* ``XMP-dc:Title``, ``PNG:Title``
  - *Tags:* ``XMP-dc:Subject`` (list)
- **HEIC / HEIF / TIFF / WebP:**
  - *Description:* ``XMP-dc:Description``, ``EXIF:ImageDescription``,
    ``EXIF:XPComment``, ``EXIF:XPSubject`` (+ ``IPTC:Caption-Abstract`` for TIFF)
  - *Title:* ``XMP-dc:Title``, ``EXIF:XPTitle`` (+ ``IPTC:ObjectName`` for TIFF)
  - *Tags:* ``XMP-dc:Subject`` (list), ``EXIF:XPKeywords`` (+ ``IPTC:Keywords`` for TIFF)

Pre-Flight Validation Gate (Fail-Fast Per Unit)
-----------------------------------------------
Before ExifTool modifies a single file in a story unit, the script verifies:

1. No duplicate description files claim the same story unit ID.
2. Target folder ``output/<date>/<unit>/`` exists (resolved via frontmatter
   ``date`` + ``unit``, or by scanning ``output/*/<unit>/``).
3. Exact item count matches between parsed ``## Media`` entries, actual media
   files in the output subfolder, and frontmatter ``expected_count`` (if set).
4. Strict 1-to-1 **filename** alignment (completely independent of list or
   directory order): no duplicate filenames, no missing files, no extra
   untagged media files in the folder, and no empty descriptions.
5. Length compliance checks:
   - Warns above 1,000 characters per photo/video (Google Photos UI comfort zone).
   - Warns (or fails under ``--strict``) above 2,000 UTF-8 bytes per photo/video
     (IPTC ``Caption-Abstract`` storage limit).
   - Warns (or fails under ``--strict``) if ``## Story`` exceeds 2,200 characters
     (Instagram post caption limit).

If any validation error occurs for a unit, **zero files in that unit are
written or copied**, and a detailed diagnostic report is printed.

Dependencies & ExifTool Setup (Windows)
---------------------------------------
- **Python:** Standard library only (Python 3.10+). Optionally uses ``PyYAML``
  if installed, with a built-in pure-Python frontmatter parser fallback.
- **ExifTool:** Download the Windows executable from https://exiftool.org/,
  rename ``exiftool(-k).exe`` to ``exiftool.exe`` (keeping the bundled
  ``exiftool_files/`` directory next to it), and place it either:
  - on your system ``PATH`` (e.g., ``C:\\Tools\\ExifTool\\``), or
  - inside ``cairn-log/tools/exiftool.exe`` (auto-detected automatically), or
  - pass its exact path with ``--exiftool "C:\\path\\to\\exiftool.exe"``.

Usage Examples
--------------
Validate and preview without modifying any files (safe first run)::

    python media_metadata_tagger.py --dry-run

Tag all story units found in ``data/descriptions/`` (and sync copies to ``_review/``)::

    python media_metadata_tagger.py

Tag one or more specific story units (and verify read-back afterward)::

    python media_metadata_tagger.py --unit Day01_01 --verify
    python media_metadata_tagger.py --unit Day01_01 Day01_02 Day01_03

Tag every story unit belonging to a specific trip day or date::

    python media_metadata_tagger.py --day 1
    python media_metadata_tagger.py --day 2026-11-22

Tag without copying Markdown files into ``output/<date>/_review/``::

    python media_metadata_tagger.py --day 1 --no-copy-review

Treat IPTC/Instagram length warnings as hard errors::

    python media_metadata_tagger.py --day 1 --strict
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml  # Optional; built-in fallback parser handles standard frontmatter

    YAML_ENABLED = True
except ImportError:
    YAML_ENABLED = False


# =============================================================================
# Configuration Constants
# =============================================================================

# Default project paths (relative to the cairn-log project root)
DESCRIPTIONS_DIR = Path("data/descriptions")
OUTPUT_ROOT = Path("output")

# Day-level review subfolder inside output/<YYYY-MM-DD>/ where contact sheets,
# manifest.md, and synced DayXX_YY_descriptions.md copies live together.
# Matches REVIEW_SUBDIR in export_units.py. Set to "" for day root.
REVIEW_SUBDIR = "_review"

# Optional explicit path to exiftool.exe (leave None for automatic discovery)
EXIFTOOL_PATH: Path | None = None

# Supported media extensions (matches export_units.py)
JPEG_EXTS = {".jpg", ".jpeg"}
TIFF_EXTS = {".tif", ".tiff"}
PNG_EXTS = {".png"}
OTHER_IMAGE_EXTS = {".heic", ".heif", ".webp"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v"}
ALL_MEDIA_EXTS = JPEG_EXTS | TIFF_EXTS | PNG_EXTS | OTHER_IMAGE_EXTS | VIDEO_EXTS

# OS junk files ignored when scanning story-unit folders in output/
IGNORED_FILENAMES = {"thumbs.db", "desktop.ini", ".ds_store"}

# Character & byte length validation thresholds
GOOGLE_PHOTOS_WARN_CHARS = 1000   # Comfort zone for Google Photos caption UI
IPTC_MAX_BYTES = 2000             # IPTC Caption-Abstract strict byte limit
INSTAGRAM_STORY_MAX_CHARS = 2200  # Instagram post caption limit for ## Story

# Regex patterns for parsing Markdown structure
SECTION_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
# Filename is required and serves as the primary key; #NN index is optional/informational.
# Supports Samsung burst filenames containing parentheses like 20261123_114954(0).jpg.
# Matches:
#   - **#01** (`20261122_135031.jpg`): Caption text
#   - #01 (`20261122_135031.jpg`): Caption text
#   - `20261122_135031.jpg`: Caption text
#   - 20261122_135031.jpg: Caption text
MEDIA_ITEM_RE = re.compile(
    r"^\s*[-*]\s+"
    r"(?:(?:\*\*)?#(\d+)(?:\*\*)?\s*)?"
    r"(?:\(\s*)?`?([^`:\n]+?\.[A-Za-z0-9]{2,5})`?(?:\s*\))?"
    r"\s*[:—-]\s*(.*?)\s*$"
)
UNIT_DAY_RE = re.compile(r"^Day(\d+)_", re.IGNORECASE)


# =============================================================================
# Data Models (Reusable By Future Publishing / Social Apps)
# =============================================================================

@dataclass
class MediaEntry:
    """Single photo or video caption entry parsed from the ``## Media`` section.

    ``filename`` is the primary identifier used to match files on disk.
    ``index`` (the optional ``#NN`` label) is preserved for display only and is
    never used to resolve files.
    """

    filename: str
    description: str
    index: int | None = None
    line_no: int = 0


@dataclass
class StoryUnitDescription:
    """Structured representation of one ``DayXX_YY_descriptions.md`` file."""

    source_path: Path
    unit: str
    date: str | None = None
    title: str | None = None
    location: str | None = None
    trail_mile: str | None = None
    elevation_ft: str | None = None
    time: str | None = None
    expected_count: int | None = None
    tags: list[str] = field(default_factory=list)
    extra_frontmatter: dict[str, Any] = field(default_factory=dict)
    story: str = ""
    media: list[MediaEntry] = field(default_factory=list)

    @property
    def day_num(self) -> int | None:
        """Extract 1-based integer day number from unit ID (e.g., ``Day01_01`` -> ``1``)."""
        m = UNIT_DAY_RE.match(self.unit)
        return int(m.group(1)) if m else None

    @property
    def canonical_filename(self) -> str:
        """Return the canonical review filename matching contact sheets (``DayXX_YY_descriptions.md``)."""
        return f"{self.unit}_descriptions.md"

    @property
    def media_by_filename(self) -> dict[str, MediaEntry]:
        """Return a case-insensitive filename-keyed lookup of ``## Media`` entries."""
        return {entry.filename.lower(): entry for entry in self.media}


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
# YAML Frontmatter & Markdown Parser
# =============================================================================

def _unquote_yaml_scalar(raw: str) -> Any:
    """Convert a simple YAML scalar token into a Python str, int, bool, or None."""
    val = raw.strip()
    if not val or val.lower() in {"null", "~"}:
        return None
    if (len(val) >= 2) and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        inner = val[1:-1]
        if val[0] == '"':
            # Unescape common double-quoted sequences
            inner = inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    return val


def parse_frontmatter_fallback(yaml_text: str) -> dict[str, Any]:
    """Pure-Python parser for simple YAML frontmatter (scalars, block & inline lists).

    Supports both indented (``  - Tag``) and unindented (``- Tag``) YAML block
    lists. Used automatically if ``PyYAML`` is not installed, avoiding extra
    ``pip`` dependencies.
    """
    data: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in yaml_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        # Block list item (both indented "  - Tag" and unindented "- Tag")
        if stripped.startswith("- ") and current_list_key is not None:
            item_val = _unquote_yaml_scalar(stripped[2:])
            if item_val is not None:
                data[current_list_key].append(str(item_val))
            continue

        # Standard "key: value" pair
        if ":" in raw_line:
            key_part, _, val_part = raw_line.partition(":")
            key = key_part.strip()
            val_str = val_part.strip()
            if not key:
                continue

            if not val_str:
                # Start of a block list on subsequent "- " lines
                data[key] = []
                current_list_key = key
            elif val_str.startswith("[") and val_str.endswith("]"):
                # Inline list (e.g., tags: [Grand Canyon, Hermit Trail])
                inner = val_str[1:-1].strip()
                items = []
                if inner:
                    for part in inner.split(","):
                        parsed = _unquote_yaml_scalar(part)
                        if parsed is not None and str(parsed).strip():
                            items.append(str(parsed).strip())
                data[key] = items
                current_list_key = None
            else:
                data[key] = _unquote_yaml_scalar(val_str)
                current_list_key = None

    return data


def parse_frontmatter(yaml_text: str) -> dict[str, Any]:
    """Parse YAML frontmatter using PyYAML if available, else the built-in fallback."""
    if YAML_ENABLED:
        loaded = yaml.safe_load(yaml_text)
        return loaded if isinstance(loaded, dict) else {}
    return parse_frontmatter_fallback(yaml_text)


def _clean_optional_str(val: Any) -> str | None:
    """Convert an optional frontmatter scalar to a trimmed string, or ``None``."""
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def parse_description_file(md_path: Path) -> StoryUnitDescription:
    """Parse one story-unit Markdown file into a ``StoryUnitDescription`` object.

    Splits optional leading YAML frontmatter (delimited by ``---`` lines), then
    extracts the ``## Story`` narrative block and every filename-keyed bullet
    entry inside ``## Media`` (including indented continuation lines).

    Args:
        md_path: Path to a story-unit description Markdown file.

    Returns:
        Populated ``StoryUnitDescription`` dataclass.

    Raises:
        ValueError: If frontmatter is malformed or an unparseable bullet line
            appears inside ``## Media``.
    """
    text = md_path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()

    frontmatter: dict[str, Any] = {}
    body_start_line = 0

    # 1. Extract leading YAML frontmatter block (--- ... ---)
    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is None:
            raise ValueError(f"{md_path.name}: Unclosed YAML frontmatter (missing closing '---').")
        frontmatter = parse_frontmatter("\n".join(lines[1:end_idx]))
        body_start_line = end_idx + 1

    # 2. Split Markdown body by level-2 headings (## Story, ## Media, etc.)
    current_section: str | None = None
    story_lines: list[str] = []
    media_entries: list[MediaEntry] = []

    for offset, line in enumerate(lines[body_start_line:], start=body_start_line + 1):
        heading_m = SECTION_HEADING_RE.match(line)
        if heading_m:
            current_section = heading_m.group(1).strip().lower()
            continue

        if current_section == "story":
            story_lines.append(line)
        elif current_section == "media":
            stripped = line.strip()
            if not stripped:
                continue

            item_m = MEDIA_ITEM_RE.match(line)
            if item_m:
                idx_str, filename, desc_text = item_m.groups()
                # Normalize to basename only so accidental subpath prefixes never break lookup
                clean_name = Path(filename.strip()).name
                media_entries.append(
                    MediaEntry(
                        filename=clean_name,
                        description=desc_text.strip(),
                        index=int(idx_str) if idx_str else None,
                        line_no=offset,
                    )
                )
            elif media_entries and (line.startswith("  ") or line.startswith("\t")):
                # Support multi-line wrapped captions indented beneath a bullet item
                prev = media_entries[-1]
                prev.description = f"{prev.description} {stripped}".strip()
            elif stripped.startswith("-") or stripped.startswith("*"):
                raise ValueError(
                    f"{md_path.name} (line {offset}): Could not parse ## Media bullet:\n  {line}\n"
                    "Expected a filename on every entry, e.g.: - **#01** (`filename.jpg`): Description text"
                )

    # 3. Normalize frontmatter fields into strongly typed attributes
    unit = _clean_optional_str(frontmatter.get("unit")) or md_path.stem

    raw_tags = frontmatter.get("tags") or []
    if isinstance(raw_tags, str):
        tags_list = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags_list = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags_list = []

    exp_raw = frontmatter.get("expected_count")
    expected_count = int(exp_raw) if isinstance(exp_raw, int) else (
        int(exp_raw) if isinstance(exp_raw, str) and exp_raw.strip().isdigit() else None
    )

    known_keys = {
        "unit",
        "date",
        "title",
        "location",
        "trail_mile",
        "elevation_ft",
        "time",
        "expected_count",
        "tags",
    }
    extra_fm = {k: v for k, v in frontmatter.items() if k not in known_keys}

    return StoryUnitDescription(
        source_path=md_path,
        unit=unit,
        date=_clean_optional_str(frontmatter.get("date")),
        title=_clean_optional_str(frontmatter.get("title")),
        location=_clean_optional_str(frontmatter.get("location")),
        trail_mile=_clean_optional_str(frontmatter.get("trail_mile")),
        elevation_ft=_clean_optional_str(frontmatter.get("elevation_ft")),
        time=_clean_optional_str(frontmatter.get("time")),
        expected_count=expected_count,
        tags=tags_list,
        extra_frontmatter=extra_fm,
        story="\n".join(story_lines).strip(),
        media=media_entries,
    )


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
    review_subdir: str = REVIEW_SUBDIR,
) -> Path:
    """Return the canonical synced copy path inside ``output/<date>/_review/``.

    Always uses ``DayXX_YY_descriptions.md`` so the synced file matches
    ``DayXX_YY_contact_sheet.jpg`` even if the master file in
    ``data/descriptions/`` uses an older naming scheme.
    """
    day_dir = unit_dir.parent
    review_dir = day_dir / review_subdir if review_subdir else day_dir
    return review_dir / desc.canonical_filename


def sync_description_to_review(
    desc: StoryUnitDescription,
    unit_dir: Path,
    review_subdir: str = REVIEW_SUBDIR,
) -> Path:
    """Copy a validated master description file into ``output/<date>/_review/``.

    Uses ``shutil.copy2`` to preserve file timestamps and guards against
    copying a file onto itself. Never modifies the master file in
    ``data/descriptions/``.
    """
    dest_path = get_review_destination(desc, unit_dir, review_subdir=review_subdir)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if desc.source_path.resolve() != dest_path.resolve():
        shutil.copy2(desc.source_path, dest_path)
    return dest_path


def validate_unit(
    desc: StoryUnitDescription,
    output_root: Path,
    strict: bool = False,
) -> ValidationResult:
    """Validate counts, 1-to-1 filename alignment, non-empty captions, and length limits.

    Matching is strictly filename-based: every ``MediaEntry`` is looked up in
    ``actual_by_lower`` by ``entry.filename.lower()``, completely ignoring both
    Markdown bullet order and ``#NN`` index numbers. Returns a
    ``ValidationResult`` whose ``ok`` property must be ``True`` before ExifTool
    is permitted to tag the unit.
    """
    res = ValidationResult(desc=desc)

    # 1. Story length check (Instagram 2,200-char compatibility)
    if desc.story and len(desc.story) > INSTAGRAM_STORY_MAX_CHARS:
        msg = (
            f"## Story is {len(desc.story):,} chars "
            f"(exceeds Instagram's {INSTAGRAM_STORY_MAX_CHARS:,}-char limit)."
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
        if child.suffix.lower() in ALL_MEDIA_EXTS:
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
        if byte_len > IPTC_MAX_BYTES:
            msg = (
                f"Line {entry.line_no} ({entry.filename}): Description is {byte_len:,} UTF-8 bytes "
                f"(exceeds IPTC {IPTC_MAX_BYTES:,}-byte limit)."
            )
            if strict:
                res.errors.append(msg)
            else:
                res.warnings.append(msg)
        elif char_len > GOOGLE_PHOTOS_WARN_CHARS:
            res.warnings.append(
                f"Line {entry.line_no} ({entry.filename}): Description is {char_len:,} chars "
                f"(above {GOOGLE_PHOTOS_WARN_CHARS:,}-char Google Photos comfort zone)."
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

def find_exiftool(explicit_path: Path | None = None) -> Path:
    """Locate the ``exiftool`` / ``exiftool.exe`` executable on the local machine.

    Search order:
      1. ``explicit_path`` CLI flag (``--exiftool``)
      2. ``EXIFTOOL_PATH`` module constant or ``EXIFTOOL_PATH`` environment variable
      3. System ``PATH`` (``shutil.which``)
      4. Common local project and Windows installation directories

    Raises:
        FileNotFoundError: With step-by-step Windows setup instructions if not found.
    """
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(explicit_path)
    if EXIFTOOL_PATH:
        candidates.append(EXIFTOOL_PATH)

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
        "  3. Either place both in 'cairn-log/tools/' or add their folder to your Windows PATH,\n"
        "     or pass --exiftool \"C:\\path\\to\\exiftool.exe\".\n"
        "  (Tip: Run with --dry-run to validate your Markdown files without ExifTool.)"
    )


def build_exiftool_record(
    file_path: Path,
    description: str,
    title: str | None,
    tags: list[str],
) -> dict[str, Any]:
    """Build one ExifTool ``-json=`` import dictionary bound to ``file_path``'s exact filename.

    Each file type receives the exact overlapping metadata tags read by Windows
    File Explorer, Google Photos, Adobe Lightroom, and Apple Photos without
    emitting cross-format tag warnings.
    """
    ext = file_path.suffix.lower()
    # ExifTool matches SourceFile strictly by exact path/filename (order-independent)
    record: dict[str, Any] = {
        "SourceFile": str(file_path.resolve()).replace("\\", "/"),
    }

    if ext in JPEG_EXTS:
        # Full EXIF + IPTC + XMP triad (also covers *_GPS Status.jpg screenshots)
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

    elif ext in VIDEO_EXTS:
        # MP4 / MOV / M4V: QuickTime + ItemList (Windows Explorer) + XMP (Lightroom/Google Photos)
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
) -> subprocess.CompletedProcess[str]:
    """Write validated metadata to every file in one story unit in a single ExifTool batch.

    Uses ExifTool's ``-json=<file>`` import together with a UTF-8 filelist
    argfile (``-@ <filelist>``). ExifTool resolves every JSON record strictly by
    its ``SourceFile`` path (filename), independent of file order.
    """
    desc = validation.desc
    records = [
        build_exiftool_record(
            file_path=file_path,
            description=entry.description,
            title=desc.title,
            tags=desc.tags,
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
) -> list[str]:
    """Read back written tags on sample photo/video files in the unit for confirmation."""
    samples: list[Path] = []
    # Pick first photo and first video (if present) for a fast sanity check
    for _, p in validation.matched_files:
        if p.suffix.lower() not in VIDEO_EXTS:
            samples.append(p)
            break
    for _, p in validation.matched_files:
        if p.suffix.lower() in VIDEO_EXTS:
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


# =============================================================================
# Discovery, Duplicate Detection, Filtering & CLI Entry Point
# =============================================================================

def discover_description_files(descriptions_dir: Path) -> list[Path]:
    """Find all story-unit ``.md`` files under ``data/descriptions/`` (flat or per-day folders)."""
    if not descriptions_dir.exists():
        raise FileNotFoundError(
            f"Descriptions directory not found: {descriptions_dir.resolve()}\n"
            "Create it and place your edited DayXX_YY_descriptions.md files inside "
            "(flat or in per-day YYYY-MM-DD/ subfolders)."
        )
    return sorted(
        p for p in descriptions_dir.rglob("*.md")
        if p.is_file()
        and not p.name.startswith("_")
        and p.name.lower() not in {"readme.md", "manifest.md"}
    )


def find_duplicate_units(descriptions: list[StoryUnitDescription]) -> dict[str, list[StoryUnitDescription]]:
    """Return a map of lowercased unit IDs declared by more than one Markdown file."""
    by_unit: dict[str, list[StoryUnitDescription]] = defaultdict(list)
    for desc in descriptions:
        by_unit[desc.unit.lower()].append(desc)
    return {uid: items for uid, items in by_unit.items() if len(items) > 1}


def filter_descriptions(
    descriptions: list[StoryUnitDescription],
    unit_args: list[str] | None,
    day_args: list[str] | None,
) -> list[StoryUnitDescription]:
    """Filter loaded description files by ``--unit`` and/or ``--day`` selectors."""
    if not unit_args and not day_args:
        return descriptions

    want_units = {u.strip().lower().removesuffix(".md") for u in (unit_args or [])}
    want_day_nums: set[int] = set()
    want_dates: set[str] = set()
    for d in (day_args or []):
        s = d.strip()
        if re.fullmatch(r"\d+", s):
            want_day_nums.add(int(s))
        else:
            want_dates.add(s)

    selected: list[StoryUnitDescription] = []
    for desc in descriptions:
        match_unit = desc.unit.lower() in want_units if want_units else False
        match_day = (
            (desc.day_num in want_day_nums)
            or (desc.date is not None and desc.date in want_dates)
        ) if (want_day_nums or want_dates) else False

        if match_unit or match_day:
            selected.append(desc)
    return selected


def parse_args() -> argparse.Namespace:
    """Parse CLI options for target selection, validation strictness, and ExifTool."""
    parser = argparse.ArgumentParser(
        description=(
            "Validate data/descriptions/**/*.md files, embed titles/tags/descriptions "
            "into exported media under output/ using ExifTool, and copy validated "
            "DayXX_YY_descriptions.md files into output/<date>/_review/."
        )
    )
    parser.add_argument(
        "--unit",
        nargs="+",
        help="Specific story-unit ID(s) to process (e.g., Day01_01 Day01_02).",
    )
    parser.add_argument(
        "--day",
        nargs="+",
        help="Trip day number(s) (e.g., 1 2) or ISO date(s) (e.g., 2026-11-22).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Process all description files found under data/descriptions/ (default if no filter).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and run all validation checks without modifying or copying any files.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat IPTC (>2,000 bytes) and Instagram (>2,200 chars) length warnings as errors.",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Read back written metadata from sample files after tagging to confirm success.",
    )
    parser.add_argument(
        "--no-copy-review",
        action="store_true",
        help="Skip copying validated DayXX_YY_descriptions.md files into output/<date>/_review/.",
    )
    parser.add_argument(
        "--descriptions-dir",
        type=Path,
        default=DESCRIPTIONS_DIR,
        help=f"Directory containing DayXX_YY_descriptions.md files (default: {DESCRIPTIONS_DIR}).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=OUTPUT_ROOT,
        help=f"Root output directory created by export_units.py (default: {OUTPUT_ROOT}).",
    )
    parser.add_argument(
        "--exiftool",
        type=Path,
        default=None,
        help="Optional explicit path to exiftool.exe.",
    )
    return parser.parse_args()


def main() -> int:
    """Entry point: load, validate, tag story-unit media, and sync copies to _review/."""
    args = parse_args()
    copy_to_review = not args.no_copy_review

    print("=" * 96)
    print(
        f"CAIRN-LOG :: MEDIA METADATA TAGGER  "
        f"(dry_run={args.dry_run}, strict={args.strict}, verify={args.verify}, "
        f"sync_review={copy_to_review})"
    )
    print("=" * 96)

    md_files = discover_description_files(args.descriptions_dir)
    if not md_files:
        print(f"No .md description files found in {args.descriptions_dir.resolve()}.")
        return 0

    # Parse all discovered Markdown files
    parsed: list[StoryUnitDescription] = []
    parse_errors = 0
    for md_path in md_files:
        try:
            parsed.append(parse_description_file(md_path))
        except Exception as exc:
            parse_errors += 1
            print(f"[PARSE ERROR] {md_path}: {exc}")

    targets = parsed if args.all else filter_descriptions(parsed, args.unit, args.day)
    if not targets:
        print("No matching description files for the requested --unit / --day filter.")
        return 1 if parse_errors else 0

    # Sort deterministically by (date, unit) so output is always chronological
    targets.sort(key=lambda d: (d.date or "", d.unit.lower(), str(d.source_path)))

    # Fail fast on duplicate unit IDs (e.g., leftover old filename alongside renamed file)
    dup_units = find_duplicate_units(targets)

    # Locate ExifTool up front (skip requirement during --dry-run)
    exiftool_bin: Path | None = None
    if not args.dry_run:
        exiftool_bin = find_exiftool(args.exiftool)
        print(f"ExifTool: {exiftool_bin}")

    units_ok = 0
    units_failed = parse_errors
    total_files_tagged = 0
    total_review_synced = 0
    reported_dup_units: set[str] = set()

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

        val = validate_unit(desc, args.output_dir, strict=args.strict)
        n_vid = sum(1 for _, p in val.matched_files if p.suffix.lower() in VIDEO_EXTS)
        n_img = len(val.matched_files) - n_vid

        rel_src = desc.source_path
        try:
            rel_src = desc.source_path.relative_to(args.descriptions_dir)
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

        assert val.unit_dir is not None
        review_dest = get_review_destination(desc, val.unit_dir)

        if args.dry_run:
            units_ok += 1
            sync_note = f"; would sync -> {review_dest}" if copy_to_review else ""
            print(
                f"  [DRY-RUN OK] All {len(val.matched_files)} file(s) validated by filename "
                f"and ready to tag{sync_note}."
            )
            continue

        assert exiftool_bin is not None
        proc = apply_unit_metadata(val, exiftool_bin)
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
            synced_path = sync_description_to_review(desc, val.unit_dir)
            total_review_synced += 1
            print(f"  [OK] Synced review copy -> {synced_path}")

        if args.verify:
            for vline in verify_sample_readback(val, exiftool_bin):
                print(vline)

    print("\n" + "=" * 96)
    if args.dry_run:
        mode_lbl = "VALIDATED (dry-run)"
    else:
        sync_lbl = f", {total_review_synced} synced to {REVIEW_SUBDIR}/" if copy_to_review else ""
        mode_lbl = f"TAGGED ({total_files_tagged} files{sync_lbl})"
    print(f"SUMMARY: {units_ok} unit(s) {mode_lbl}, {units_failed} failed.")
    return 1 if units_failed > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
