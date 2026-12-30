"""
cairn-log :: Story-Unit Description Markdown Parser & Bundler (`descriptions.py`)
=================================================================================

Parses, validates, bundles, and unbundles ``DayXX_YY_description.md`` (and
``DayXX_YY_descriptions.md``) narrative files containing YAML frontmatter,
``## Story``, and ``## Media`` bulleted per-file captions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re

from cairn_log.domain.constants import (
    BUNDLE_BEGIN_RE,
    BUNDLE_END_RE,
    DEFAULT_INSTAGRAM_MAX_CHARS,
    DEFAULT_IPTC_MAX_BYTES,
    IPTC_OBJECT_NAME_MAX_BYTES,
    ISO_DATE_DIR_RE,
    UNIT_FOLDER_RE,
)
from cairn_log.domain.yaml_io import (
    coerce_yaml_int,
    parse_frontmatter_tags,
    split_frontmatter,
    split_markdown_sections,
)

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
MEDIA_BULLET_RE = re.compile(
    r"^\s*(?:[-*]\s*(?:\*\*#?(\d+)\*\*\s*)?|(\d+)[.)]\s*)\(?`([^`]+)`\)?\s*(?::|—|--|-)\s*(.+?)\s*$"
)
UNIT_DESC_FILENAME_RE = re.compile(r"^Day(\d+)_(\d+)_descriptions?\.md$", re.IGNORECASE)
WIN_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
ALLOWED_UNIT_FM_KEYS: frozenset[str] = frozenset({
    "unit", "date", "title", "location", "trail_mile", "elevation_ft", "time", "expected_count", "tags",
})


@dataclass(frozen=True)
class MediaCaptionEntry:
    """Single ``## Media`` bullet mapping a media basename to its human-authored caption."""

    index: int | None
    filename: str
    description: str


@dataclass
class StoryUnitDescription:
    """Parsed frontmatter, ``## Story`` prose, and ``## Media`` captions for one story unit."""

    path: Path
    unit: str
    date: str | None
    title: str | None
    location: str | None = None
    trail_mile: str | None = None
    elevation_ft: str | None = None
    time: str | None = None
    expected_count: int | None = None
    tags: list[str] = field(default_factory=list)
    story: str = ""
    media_entries: list[MediaCaptionEntry] = field(default_factory=list)
    unparsed_media_lines: tuple[str, ...] = ()
    unknown_frontmatter_keys: tuple[str, ...] = ()

    @property
    def media_by_filename(self) -> dict[str, MediaCaptionEntry]:
        """Lookup dictionary mapping lowercase media basenames to ``MediaCaptionEntry``."""
        return {entry.filename.lower(): entry for entry in self.media_entries}


def discover_description_files(descriptions_dir: Path) -> list[Path]:
    """Recursively discover sorted ``DayXX_YY_description[s].md`` files under ``descriptions_dir``."""
    if not descriptions_dir.is_dir():
        return []
    matched: list[tuple[int, int, Path]] = []
    for md in descriptions_dir.rglob("*.md"):
        m = UNIT_DESC_FILENAME_RE.match(md.name)
        if m:
            matched.append((int(m.group(1)), int(m.group(2)), md))
    matched.sort(key=lambda item: (item[0], item[1], item[2].as_posix()))
    return [item[2] for item in matched]


def parse_description_file(path: Path) -> StoryUnitDescription:
    """Parse a ``DayXX_YY_description[s].md`` file into a ``StoryUnitDescription``."""
    raw = path.read_text(encoding="utf-8-sig")
    fm, body = split_frontmatter(raw)

    stem_unit = re.split(r"_descriptions?\.md$", path.name, flags=re.IGNORECASE)[0]
    unit = str(fm.get("unit") or stem_unit).strip()
    if not UNIT_FOLDER_RE.match(unit) or unit.lower() != stem_unit.lower():
        raise ValueError(f"Invalid or mismatched story-unit identifier {unit!r} in {path}.")

    unknown_fm = tuple(sorted(str(k) for k in fm if str(k) not in ALLOWED_UNIT_FM_KEYS))
    tags = parse_frontmatter_tags(fm)
    exp_cnt = coerce_yaml_int(fm["expected_count"], f"{path.name} expected_count") if fm.get("expected_count") is not None else None

    clean_body = HTML_COMMENT_RE.sub("", body)
    sections = split_markdown_sections(clean_body)
    story_lines = sections.get("story", [])
    story_text = "\n".join(story_lines).strip()

    media_entries: list[MediaCaptionEntry] = []
    unparsed_media: list[str] = []
    media_lines = sections.get("media") or sections.get("media captions") or []
    for line in media_lines:
        stripped = line.strip()
        if not stripped:
            continue
        m = MEDIA_BULLET_RE.match(line)
        if m:
            raw_idx = m.group(1) or m.group(2)
            idx_val = int(raw_idx) if raw_idx else None
            media_entries.append(
                MediaCaptionEntry(
                    index=idx_val,
                    filename=m.group(3).strip(),
                    description=m.group(4).strip(),
                )
            )
        else:
            unparsed_media.append(stripped)

    return StoryUnitDescription(
        path=path,
        unit=unit,
        date=str(fm["date"]).strip() if fm.get("date") else None,
        title=str(fm["title"]).strip() if fm.get("title") else None,
        location=str(fm["location"]).strip() if fm.get("location") else None,
        trail_mile=str(fm["trail_mile"]).strip() if fm.get("trail_mile") else None,
        elevation_ft=str(fm["elevation_ft"]).strip() if fm.get("elevation_ft") else None,
        time=str(fm["time"]).strip() if fm.get("time") else None,
        expected_count=exp_cnt,
        tags=tags,
        story=story_text,
        media_entries=media_entries,
        unparsed_media_lines=tuple(unparsed_media),
        unknown_frontmatter_keys=unknown_fm,
    )


def load_descriptions_map(
    descriptions_dir: Path,
    *,
    strict: bool = False,
    warnings_out: list[str] | None = None,
) -> dict[str, StoryUnitDescription]:
    """Load all unit descriptions under ``descriptions_dir`` keyed by lowercase unit ID."""
    out: dict[str, StoryUnitDescription] = {}
    for md in discover_description_files(descriptions_dir):
        try:
            parsed = parse_description_file(md)
            key = parsed.unit.lower()
            if key in out:
                dup_msg = f"Duplicate unit description for {parsed.unit}: {out[key].path} vs {md}."
                if strict:
                    raise ValueError(dup_msg)
                if warnings_out is not None:
                    warnings_out.append(dup_msg)
                continue
            out[key] = parsed
        except (OSError, ValueError) as exc:
            if strict:
                raise
            if warnings_out is not None:
                warnings_out.append(f"{md.name}: skipped malformed description ({exc}).")
    return out


def validate_unit_description(
    desc: StoryUnitDescription,
    *,
    disk_filenames: list[str] | None = None,
    expected_date: str | None = None,
    iptc_max_bytes: int = DEFAULT_IPTC_MAX_BYTES,
    instagram_max_chars: int = DEFAULT_INSTAGRAM_MAX_CHARS,
    check_story_iptc: bool = False,
    strict: bool = False,
) -> tuple[list[str], list[str]]:
    """Validate ``desc`` against disk files, single-line bullet syntax, and byte/character limits."""
    errors: list[str] = []
    warnings: list[str] = []
    soft_target = errors if strict else warnings

    if not desc.title:
        soft_target.append(f"{desc.unit}: Missing frontmatter 'title'.")
    else:
        title_bytes = len(desc.title.encode("utf-8"))
        if title_bytes > IPTC_OBJECT_NAME_MAX_BYTES:
            soft_target.append(
                f"{desc.unit}: Frontmatter 'title' ({title_bytes} UTF-8 bytes) exceeds "
                f"{IPTC_OBJECT_NAME_MAX_BYTES}-byte IPTC:ObjectName limit."
            )

    if desc.unknown_frontmatter_keys:
        soft_target.append(f"{desc.unit}: Unknown frontmatter key(s): {list(desc.unknown_frontmatter_keys)}.")

    parent_date = desc.path.parent.name if ISO_DATE_DIR_RE.match(desc.path.parent.name) else None
    ref_date = expected_date or parent_date
    if desc.date and ref_date and desc.date != ref_date:
        soft_target.append(f"{desc.unit}: Frontmatter date {desc.date!r} does not match expected date {ref_date!r}.")

    if not desc.story:
        soft_target.append(f"{desc.unit}: Empty '## Story' section.")
    else:
        if len(desc.story) > instagram_max_chars:
            errors.append(
                f"{desc.unit}: '## Story' length ({len(desc.story)} chars) exceeds {instagram_max_chars}-char social limit."
            )
        if check_story_iptc:
            story_utf8 = len(desc.story.encode("utf-8"))
            if story_utf8 > iptc_max_bytes:
                errors.append(
                    f"{desc.unit}: '## Story' ({story_utf8} UTF-8 bytes) exceeds {iptc_max_bytes}-byte IPTC ceiling for map tagging."
                )

    for bad_line in desc.unparsed_media_lines:
        errors.append(
            f"{desc.unit}: Malformed or multi-line ## Media entry (expected single-line bullet with backticked filename): {bad_line[:90]!r}."
        )

    seen_names: set[str] = set()
    for entry in desc.media_entries:
        low = entry.filename.lower()
        if low in seen_names:
            errors.append(f"{desc.unit}: Duplicate ## Media entry for '{entry.filename}'.")
        seen_names.add(low)
        utf8_len = len(entry.description.encode("utf-8"))
        if utf8_len > iptc_max_bytes:
            errors.append(
                f"{desc.unit}: Caption for '{entry.filename}' ({utf8_len} UTF-8 bytes) exceeds {iptc_max_bytes}-byte IPTC ceiling."
            )

    if desc.expected_count is not None and len(desc.media_entries) != desc.expected_count:
        errors.append(
            f"{desc.unit}: expected_count={desc.expected_count} does not match {len(desc.media_entries)} ## Media caption(s)."
        )

    if disk_filenames is not None:
        disk_map = {fn.lower(): fn for fn in disk_filenames}
        desc_set = set(seen_names)
        disk_set = set(disk_map.keys())
        missing_in_md = sorted(disk_map[k] for k in (disk_set - desc_set))
        extra_in_md = sorted(e.filename for e in desc.media_entries if e.filename.lower() not in disk_set)
        if missing_in_md:
            errors.append(f"{desc.unit}: Disk file(s) missing from ## Media: {missing_in_md}.")
        if extra_in_md:
            errors.append(f"{desc.unit}: ## Media lists file(s) absent from output folder: {extra_in_md}.")

    return errors, warnings


def bundle_descriptions_text(files: list[Path], base_dir: Path) -> str:
    """Concatenate ``files`` with ``<!-- BEGIN FILE: relpath -->`` delimiters for single-pass review."""
    chunks: list[str] = []
    for fpath in files:
        try:
            rel = fpath.resolve().relative_to(base_dir.resolve()).as_posix()
        except ValueError:
            rel = fpath.name
        body = fpath.read_text(encoding="utf-8-sig").rstrip()
        chunks.append(f"<!-- BEGIN FILE: {rel} -->\n{body}\n<!-- END FILE: {rel} -->")
    return "\n\n".join(chunks) + ("\n" if chunks else "")


def _validate_bundle_relpath(raw_rel: str) -> str:
    """Ensure a bundled ``BEGIN FILE`` target is a safe relative POSIX path without ``..`` traversal."""
    norm = raw_rel.strip().replace("\\", "/")
    parts = [part for part in norm.split("/") if part]
    if (
        not norm
        or not parts
        or norm.startswith("/")
        or WIN_DRIVE_PREFIX_RE.match(norm)
        or ".." in parts
        or "." in parts
    ):
        raise ValueError(f"Refusing path traversal outside descriptions_dir: {raw_rel!r}")
    return "/".join(parts)


def unbundle_descriptions_text(bundle_text: str) -> list[tuple[str, str]]:
    """Split a delimiter-wrapped bundle back into validated ``(relative_posix_path, content)`` pairs."""
    extracted: list[tuple[str, str]] = []
    cur_rel: str | None = None
    buf: list[str] = []

    for line in bundle_text.splitlines():
        m_beg = BUNDLE_BEGIN_RE.match(line.strip())
        if m_beg:
            if cur_rel is not None:
                raise ValueError(f"Nested BEGIN FILE marker before END FILE for '{cur_rel}'.")
            cur_rel = _validate_bundle_relpath(m_beg.group(1))
            buf = []
            continue
        m_end = BUNDLE_END_RE.match(line.strip())
        if m_end:
            if cur_rel is None:
                raise ValueError(f"Mismatched END FILE '{m_end.group(1).strip()}' (expected None).")
            end_rel = _validate_bundle_relpath(m_end.group(1))
            if end_rel != cur_rel:
                raise ValueError(f"Mismatched END FILE '{end_rel}' (expected '{cur_rel}').")
            extracted.append((cur_rel, "\n".join(buf).strip() + "\n"))
            cur_rel = None
            buf = []
            continue
        if cur_rel is not None:
            buf.append(line)

    if cur_rel is not None:
        raise ValueError(f"Unclosed BEGIN FILE block for '{cur_rel}'.")
    return extracted


def validate_unbundled_description_entry(rel_posix: str, markdown_text: str) -> None:
    """Validate target filename, YAML frontmatter, and ``## Media`` bullet integrity before unbundling."""
    fname = Path(rel_posix).name
    if not UNIT_DESC_FILENAME_RE.match(fname):
        raise ValueError(
            f"Invalid unit description filename {fname!r} in bundle (expected DayXX_YY_description[s].md)."
        )
    fm, body = split_frontmatter(markdown_text)
    stem_unit = re.split(r"_descriptions?\.md$", fname, flags=re.IGNORECASE)[0]
    unit = str(fm.get("unit") or stem_unit).strip()
    if not UNIT_FOLDER_RE.match(unit) or unit.lower() != stem_unit.lower():
        raise ValueError(f"Mismatched or invalid frontmatter unit {unit!r} for {fname!r}.")
    if fm.get("expected_count") is not None:
        coerce_yaml_int(fm["expected_count"], f"{fname} expected_count")
    clean_body = HTML_COMMENT_RE.sub("", body)
    secs = split_markdown_sections(clean_body)
    if not fm and not any(k in secs for k in ("story", "media", "media captions")):
        raise ValueError(f"Bundled description {fname!r} is missing YAML frontmatter and ## Story / ## Media sections.")
    media_lines = secs.get("media") or secs.get("media captions") or []
    for line in media_lines:
        if line.strip() and not MEDIA_BULLET_RE.match(line):
            raise ValueError(f"Bundled description {fname!r} has malformed ## Media bullet: {line.strip()[:80]!r}.")
