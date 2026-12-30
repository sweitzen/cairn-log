"""
cairn-log :: Day & Trip Summary Markdown Models & Parsers (`summaries.py`)
==========================================================================

Parses, validates, and unbundles ``descriptions/trip_summary.md`` and
``descriptions/<date>/DayXX_summary.md`` narrative synthesis files.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re

from cairn_log.core.descriptions import HTML_COMMENT_RE, bundle_descriptions_text, unbundle_descriptions_text
from cairn_log.domain.constants import (
    DAY_ID_RE,
    DEFAULT_INSTAGRAM_MAX_CHARS,
    DEFAULT_IPTC_MAX_BYTES,
    IPTC_OBJECT_NAME_MAX_BYTES,
    ISO_DATE_DIR_RE,
)
from cairn_log.domain.yaml_io import (
    coerce_yaml_int,
    parse_frontmatter_tags,
    split_frontmatter,
    split_markdown_sections,
)

DAY_SUMMARY_FILENAME_RE = re.compile(r"^Day(\d+)_summary\.md$", re.IGNORECASE)
ALLOWED_TRIP_SUMMARY_FM_KEYS: frozenset[str] = frozenset({
    "trip", "title", "dates", "days", "distance_mi", "elevation_gain_ft", "elevation_loss_ft", "tags",
})
ALLOWED_DAY_SUMMARY_FM_KEYS: frozenset[str] = frozenset({
    "day", "date", "title", "route", "distance_mi", "elevation_ft", "time", "tags",
})


@dataclass
class TripSummary:
    """Parsed trip-wide ``trip_summary.md`` narrative (``## Intro`` and ``## Outro``)."""

    path: Path
    trip: str | None = None
    title: str | None = None
    dates: str | None = None
    days: int | None = None
    distance_mi: str | None = None
    elevation_gain_ft: str | None = None
    elevation_loss_ft: str | None = None
    tags: list[str] = field(default_factory=list)
    intro: str = ""
    outro: str = ""
    unknown_frontmatter_keys: tuple[str, ...] = ()


@dataclass
class DaySummary:
    """Parsed per-day ``DayXX_summary.md`` narrative and overview map association."""

    path: Path
    day: str
    day_num: int
    date: str | None = None
    title: str | None = None
    route: str | None = None
    distance_mi: str | None = None
    elevation_ft: str | None = None
    time: str | None = None
    tags: list[str] = field(default_factory=list)
    summary: str = ""
    unknown_frontmatter_keys: tuple[str, ...] = ()

    @property
    def overview_map_filename(self) -> str:
        """Expected ``DayXX_overview_map.jpg`` filename tagged from this summary."""
        return f"Day{self.day_num:02d}_overview_map.jpg"


def _stripped_sections(body: str) -> dict[str, str]:
    """Join ``split_markdown_sections(body)`` line lists into stripped block strings."""
    return {key: "\n".join(lines).strip() for key, lines in split_markdown_sections(HTML_COMMENT_RE.sub("", body)).items()}


def find_trip_summary_file(descriptions_dir: Path) -> Path | None:
    """Locate ``trip_summary.md`` inside ``descriptions_dir`` if present."""
    cand = descriptions_dir / "trip_summary.md"
    return cand if cand.is_file() else None


def discover_day_summary_files(descriptions_dir: Path) -> list[Path]:
    """Recursively discover sorted ``DayXX_summary.md`` files under ``descriptions_dir``."""
    if not descriptions_dir.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    for md in descriptions_dir.rglob("*.md"):
        m = DAY_SUMMARY_FILENAME_RE.match(md.name)
        if m:
            found.append((int(m.group(1)), md))
    found.sort(key=lambda t: (t[0], t[1].as_posix()))
    return [t[1] for t in found]


def parse_trip_summary_file(path: Path | None) -> TripSummary | None:
    """Parse ``trip_summary.md`` into a ``TripSummary`` object, or ``None`` if absent."""
    if path is None or not path.is_file():
        return None
    fm, body = split_frontmatter(path.read_text(encoding="utf-8-sig"))
    secs = _stripped_sections(body)
    tags = parse_frontmatter_tags(fm)
    days_val = coerce_yaml_int(fm["days"], f"{path.name} days") if fm.get("days") is not None else None
    unknown_fm = tuple(sorted(str(k) for k in fm if str(k) not in ALLOWED_TRIP_SUMMARY_FM_KEYS))
    return TripSummary(
        path=path,
        trip=str(fm["trip"]).strip() if fm.get("trip") else None,
        title=str(fm["title"]).strip() if fm.get("title") else None,
        dates=str(fm["dates"]).strip() if fm.get("dates") else None,
        days=days_val,
        distance_mi=str(fm["distance_mi"]).strip() if fm.get("distance_mi") is not None else None,
        elevation_gain_ft=str(fm["elevation_gain_ft"]).strip() if fm.get("elevation_gain_ft") is not None else None,
        elevation_loss_ft=str(fm["elevation_loss_ft"]).strip() if fm.get("elevation_loss_ft") is not None else None,
        tags=tags,
        intro=secs.get("intro", ""),
        outro=secs.get("outro", ""),
        unknown_frontmatter_keys=unknown_fm,
    )


def parse_day_summary_file(path: Path) -> DaySummary:
    """Parse a ``DayXX_summary.md`` file into a ``DaySummary`` record."""
    fm, body = split_frontmatter(path.read_text(encoding="utf-8-sig"))
    stem_day = path.name.split("_summary", 1)[0]
    m_stem = DAY_ID_RE.match(stem_day)
    day_id = str(fm.get("day") or stem_day).strip()
    m = DAY_ID_RE.match(day_id)
    if not m or (m_stem and int(m.group(1)) != int(m_stem.group(1))):
        raise ValueError(f"Invalid or mismatched day identifier {day_id!r} in {path}.")
    day_num = int(m.group(1))
    secs = _stripped_sections(body)
    summary_text = secs.get("summary") or secs.get("story") or secs.get("_preamble", "")
    tags = parse_frontmatter_tags(fm)
    unknown_fm = tuple(sorted(str(k) for k in fm if str(k) not in ALLOWED_DAY_SUMMARY_FM_KEYS))

    return DaySummary(
        path=path,
        day=f"Day{day_num:02d}",
        day_num=day_num,
        date=str(fm["date"]).strip() if fm.get("date") else None,
        title=str(fm["title"]).strip() if fm.get("title") else None,
        route=str(fm["route"]).strip() if fm.get("route") else None,
        distance_mi=str(fm["distance_mi"]).strip() if fm.get("distance_mi") is not None else None,
        elevation_ft=str(fm["elevation_ft"]).strip() if fm.get("elevation_ft") else None,
        time=str(fm["time"]).strip() if fm.get("time") else None,
        tags=tags,
        summary=summary_text,
        unknown_frontmatter_keys=unknown_fm,
    )


def load_day_summaries_map(
    descriptions_dir: Path,
    *,
    strict: bool = False,
    warnings_out: list[str] | None = None,
) -> dict[int, DaySummary]:
    """Load all ``DayXX_summary.md`` files under ``descriptions_dir`` keyed by ``day_num``."""
    out: dict[int, DaySummary] = {}
    for md in discover_day_summary_files(descriptions_dir):
        try:
            parsed = parse_day_summary_file(md)
            if parsed.day_num in out:
                dup_msg = f"Duplicate day summary for {parsed.day}: {out[parsed.day_num].path} vs {md}."
                if strict:
                    raise ValueError(dup_msg)
                if warnings_out is not None:
                    warnings_out.append(dup_msg)
                continue
            out[parsed.day_num] = parsed
        except (OSError, ValueError) as exc:
            if strict:
                raise
            if warnings_out is not None:
                warnings_out.append(f"{md.name}: skipped malformed day summary ({exc}).")
    return out


def validate_day_summary(
    day_sum: DaySummary,
    *,
    expected_date: str | None = None,
    iptc_max_bytes: int = DEFAULT_IPTC_MAX_BYTES,
    instagram_max_chars: int = DEFAULT_INSTAGRAM_MAX_CHARS,
    strict: bool = False,
) -> tuple[list[str], list[str]]:
    """Validate ``day_sum`` prose, frontmatter keys, and IPTC/social length ceilings."""
    errors: list[str] = []
    warnings: list[str] = []
    soft_target = errors if strict else warnings

    if not day_sum.summary:
        errors.append(f"{day_sum.day}: Empty '## Summary' section in {day_sum.path.name}.")
    else:
        utf8_len = len(day_sum.summary.encode("utf-8"))
        if utf8_len > iptc_max_bytes:
            errors.append(
                f"{day_sum.day}: Summary ({utf8_len} UTF-8 bytes) exceeds {iptc_max_bytes}-byte IPTC ceiling."
            )
        if len(day_sum.summary) > instagram_max_chars:
            errors.append(
                f"{day_sum.day}: Summary ({len(day_sum.summary)} chars) exceeds {instagram_max_chars}-char social limit."
            )
    if not day_sum.title:
        soft_target.append(f"{day_sum.day}: Missing frontmatter 'title' in {day_sum.path.name}.")
    else:
        title_bytes = len(day_sum.title.encode("utf-8"))
        if title_bytes > IPTC_OBJECT_NAME_MAX_BYTES:
            soft_target.append(
                f"{day_sum.day}: Frontmatter 'title' ({title_bytes} UTF-8 bytes) exceeds "
                f"{IPTC_OBJECT_NAME_MAX_BYTES}-byte IPTC:ObjectName limit."
            )
    if day_sum.unknown_frontmatter_keys:
        soft_target.append(f"{day_sum.day}: Unknown frontmatter key(s): {list(day_sum.unknown_frontmatter_keys)}.")
    parent_date = day_sum.path.parent.name if ISO_DATE_DIR_RE.match(day_sum.path.parent.name) else None
    ref_date = expected_date or parent_date
    if day_sum.date and ref_date and day_sum.date != ref_date:
        soft_target.append(f"{day_sum.day}: Frontmatter date {day_sum.date!r} does not match expected date {ref_date!r}.")
    return errors, warnings


def validate_trip_summary(
    trip_sum: TripSummary,
    *,
    strict: bool = False,
) -> tuple[list[str], list[str]]:
    """Validate ``trip_summary.md`` frontmatter, ``title`` byte length, and ``## Intro`` / ``## Outro`` sections."""
    errors: list[str] = []
    warnings: list[str] = []
    soft_target = errors if strict else warnings

    if not trip_sum.title:
        soft_target.append("trip_summary.md: Missing frontmatter 'title'.")
    else:
        title_bytes = len(trip_sum.title.encode("utf-8"))
        if title_bytes > IPTC_OBJECT_NAME_MAX_BYTES:
            soft_target.append(
                f"trip_summary.md: Frontmatter 'title' ({title_bytes} UTF-8 bytes) exceeds "
                f"{IPTC_OBJECT_NAME_MAX_BYTES}-byte title limit."
            )
    if not trip_sum.intro:
        soft_target.append("trip_summary.md: Missing or empty '## Intro' section.")
    if not trip_sum.outro:
        soft_target.append("trip_summary.md: Missing or empty '## Outro' section.")
    if trip_sum.unknown_frontmatter_keys:
        soft_target.append(f"trip_summary.md: Unknown frontmatter key(s): {list(trip_sum.unknown_frontmatter_keys)}.")
    return errors, warnings


def bundle_existing_summaries_text(descriptions_dir: Path) -> tuple[str, list[Path]]:
    """Bundle ``trip_summary.md`` and all ``DayXX_summary.md`` files into one review document."""
    files: list[Path] = []
    ts = find_trip_summary_file(descriptions_dir)
    if ts is not None:
        files.append(ts)
    files.extend(discover_day_summary_files(descriptions_dir))
    return bundle_descriptions_text(files, descriptions_dir), files


def unbundle_summaries_text(bundle_text: str) -> list[tuple[str, str]]:
    """Unbundle ``trip_summary.md`` and ``DayXX_summary.md`` blocks from a summary bundle."""
    return unbundle_descriptions_text(bundle_text)


def validate_unbundled_summary_entry(rel_posix: str, markdown_text: str) -> None:
    """Validate summary filename, YAML frontmatter, and day identifier before unbundling."""
    fname = Path(rel_posix).name
    fm, body = split_frontmatter(markdown_text)
    secs = _stripped_sections(body)
    if fname.lower() == "trip_summary.md":
        if fm.get("days") is not None:
            coerce_yaml_int(fm["days"], "trip_summary.md days")
        if not fm and not (secs.get("intro") or secs.get("outro") or secs.get("_preamble")):
            raise ValueError("Bundled trip_summary.md is empty.")
        return

    m_file = DAY_SUMMARY_FILENAME_RE.match(fname)
    if not m_file:
        raise ValueError(
            f"Invalid summary filename {fname!r} in bundle (expected trip_summary.md or DayXX_summary.md)."
        )
    stem_day = fname.split("_summary", 1)[0]
    day_id = str(fm.get("day") or stem_day).strip()
    m_day = DAY_ID_RE.match(day_id)
    if not m_day or int(m_day.group(1)) != int(m_file.group(1)):
        raise ValueError(f"Mismatched or invalid frontmatter day {day_id!r} for {fname!r}.")
    if not fm and not (secs.get("summary") or secs.get("story") or secs.get("_preamble")):
        raise ValueError(f"Bundled summary {fname!r} is missing frontmatter and ## Summary content.")
