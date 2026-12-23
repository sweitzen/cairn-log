"""
cairn-log :: Story-Unit Description Parser, Discovery & Daily Bundle/Unbundle
=============================================================================

Parses, validates, discovers, bundles, and unbundles ``DayXX_YY_descriptions.md``
Markdown files (YAML frontmatter, ``## Story`` prose, and filename-keyed
``## Media`` captions). Strictly decoupled from ExifTool so ``maps``, ``tag``,
``bundle``, ``unbundle``, and downstream exporters share one schema parser.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cairn_log.core.yaml_io import load_yaml_text

SECTION_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
MEDIA_ITEM_RE = re.compile(
    r"^\s*[-*]\s+"
    r"(?:(?:\*\*)?#(\d+)(?:\*\*)?\s*)?"
    r"(?:\(\s*)?`?([^`:\n]+?\.[A-Za-z0-9]{2,5})`?(?:\s*\))?"
    r"\s*[:—-]\s*(.*?)\s*$"
)
UNIT_DAY_RE = re.compile(r"^Day(\d+)_", re.IGNORECASE)
BUNDLE_BEGIN_RE = re.compile(r"^<!-- BEGIN FILE: (.+?) -->$")
BUNDLE_END_RE = re.compile(r"^<!-- END FILE: (.+?) -->$")
BUNDLE_DAY_RE = re.compile(r"^(Day\d{2})_\d{2}_descriptions\.md$")
SUMMARY_FILE_RE = re.compile(r"^(?:trip_summary|Day\d+_summary)\.md$", re.IGNORECASE)


@dataclass
class MediaEntry:
    """Single photo or video caption entry parsed from ``## Media``."""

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
        """Return canonical review filename matching contact sheets (``DayXX_YY_descriptions.md``)."""
        return f"{self.unit}_descriptions.md"

    @property
    def media_by_filename(self) -> dict[str, MediaEntry]:
        """Return case-insensitive filename-keyed lookup of ``## Media`` entries."""
        return {entry.filename.lower(): entry for entry in self.media}


def _clean_optional_str(val: Any) -> str | None:
    """Convert an optional frontmatter scalar to a trimmed string, or ``None``."""
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def parse_description_file(md_path: Path) -> StoryUnitDescription:
    """Parse one story-unit Markdown file into a ``StoryUnitDescription`` object."""
    text = md_path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()

    frontmatter: dict[str, Any] = {}
    body_start_line = 0

    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is None:
            raise ValueError(f"{md_path.name}: Unclosed YAML frontmatter (missing closing '---').")
        loaded_fm = load_yaml_text("\n".join(lines[1:end_idx]), source_name=md_path.name)
        frontmatter = loaded_fm if isinstance(loaded_fm, dict) else {}
        body_start_line = end_idx + 1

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
                prev = media_entries[-1]
                prev.description = f"{prev.description} {stripped}".strip()
            elif stripped.startswith("-") or stripped.startswith("*"):
                raise ValueError(
                    f"{md_path.name} (line {offset}): Could not parse ## Media bullet:\n  {line}\n"
                    "Expected a filename on every entry, e.g.: - **#01** (`filename.jpg`): Description text"
                )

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


def discover_description_files(descriptions_dir: Path) -> list[Path]:
    """Find all story-unit ``.md`` files under ``descriptions_dir`` (flat or per-day folders)."""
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
        and not SUMMARY_FILE_RE.match(p.name)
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


def bundle_descriptions(src_root: Path, out_dir: Path, dry_run: bool = False) -> list[Path]:
    """Combine daily ``DayXX_YY_descriptions.md`` files into ``DayXX_all.md`` review bundles."""
    if not src_root.exists():
        raise FileNotFoundError(f"Descriptions directory not found: {src_root.resolve()}")

    by_day: dict[str, list[Path]] = defaultdict(list)
    for path in sorted(src_root.rglob("Day*_descriptions.md")):
        m = BUNDLE_DAY_RE.match(path.name)
        if m:
            by_day[m.group(1)].append(path)

    written: list[Path] = []
    if not by_day:
        print(f"No DayXX_YY_descriptions.md files found under {src_root.resolve()}.")
        return written

    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)

    for day, files in sorted(by_day.items()):
        chunks: list[str] = []
        for p in sorted(files, key=lambda x: x.name):
            rel = p.relative_to(src_root).as_posix()
            text = p.read_text(encoding="utf-8-sig").strip()
            chunks.append(f"<!-- BEGIN FILE: {rel} -->\n{text}\n<!-- END FILE: {rel} -->")

        out_path = out_dir / f"{day}_all.md"
        if dry_run:
            print(f"[DRY-RUN] Would write {out_path} ({len(files)} unit(s))")
        else:
            out_path.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
            print(f"[OK] Wrote {out_path} ({len(files)} unit(s))")
        written.append(out_path)

    return written


def split_descriptions(
    bundle_path: Path,
    dst_root: Path,
    dry_run: bool = False,
    glob_pattern: str = "Day*_all.md",
) -> int:
    """Split edited bundle file(s) (``DayXX_all.md`` or ``trip_summaries.md``) back into ``descriptions/``."""
    if not bundle_path.exists():
        raise FileNotFoundError(f"Bundle target not found: {bundle_path.resolve()}")

    targets = sorted(bundle_path.glob(glob_pattern)) if bundle_path.is_dir() else [bundle_path]
    written = 0

    for bfile in targets:
        current_rel: str | None = None
        buf: list[str] = []

        for line in bfile.read_text(encoding="utf-8-sig").splitlines():
            m_begin = BUNDLE_BEGIN_RE.match(line.strip())
            m_end = BUNDLE_END_RE.match(line.strip())

            if m_begin:
                current_rel = m_begin.group(1)
                buf = []
            elif m_end:
                if m_end.group(1) != current_rel:
                    raise ValueError(f"Mismatched END marker in {bfile}: {m_end.group(1)} != {current_rel}")
                out_path = dst_root / current_rel
                content = "\n".join(buf).strip() + "\n"
                if dry_run:
                    print(f"[DRY-RUN] Would update {out_path} ({len(content)} chars)")
                else:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_text(content, encoding="utf-8")
                    print(f"[OK] Updated {out_path}")
                written += 1
                current_rel = None
                buf = []
            elif current_rel is not None:
                buf.append(line)

        if current_rel is not None:
            raise ValueError(f"Unclosed BEGIN marker in {bfile}: {current_rel}")

    print(f"Done ({written} file(s) {'checked' if dry_run else 'written'}).")
    return written
