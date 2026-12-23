"""
cairn-log :: Day-Level Summaries, Trip Intro/Outro & Compact Summary Bundler
============================================================================

Supports the upper two narrative layers stored cleanly inside ``descriptions/``:

- ``descriptions/trip_summary.md`` — Trip-wide ``## Intro`` and ``## Outro``
- ``descriptions/<YYYY-MM-DD>/DayXX_summary.md`` — Day-level chapter arc pairing
  1-to-1 with ``output/<YYYY-MM-DD>/_maps/DayXX_overview_map.jpg``

Also builds a compact ``output/_bundles/trip_summary_input.md`` packet combining
exact GPX telemetry, optional weather, biometrics/CGM, and Looney LCDA
energy/pack-weight summary tables, audited story-unit ``## Story`` prose (with
``## Media`` lines stripped to save ~75% context), and non-private
``field_notes.md`` entries so an LLM can draft all day chapters plus the trip
intro/outro in one pass.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cairn_log.core.descriptions import (
    SECTION_HEADING_RE as SECTION_H2_RE,
    StoryUnitDescription,
    discover_description_files,
    parse_description_file,
)
from cairn_log.core.field_notes import load_field_notes
from cairn_log.core.geo import format_duration
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.biometrics import analyze_trip_biometrics, format_summary_input_biometrics_section
from cairn_log.core.energy import analyze_trip_energy, format_summary_input_energy_section
from cairn_log.core.weather import analyze_trip_weather, format_summary_input_weather_section
from cairn_log.core.yaml_io import load_yaml_text

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig


TRIP_SUMMARY_FILENAME = "trip_summary.md"
DAY_SUMMARY_RE = re.compile(r"^Day(\d+)_summary\.md$", re.IGNORECASE)
DAY_ID_RE = re.compile(r"^Day(\d+)$", re.IGNORECASE)


@dataclass
class DaySummary:
    """Structured representation of one ``DayXX_summary.md`` chapter file."""

    source_path: Path
    day: str
    date: str | None = None
    title: str | None = None
    route: str | None = None
    distance_mi: str | None = None
    elevation_ft: str | None = None
    time: str | None = None
    tags: list[str] = field(default_factory=list)
    extra_frontmatter: dict[str, Any] = field(default_factory=dict)
    summary: str = ""

    @property
    def day_num(self) -> int | None:
        """Extract 1-based integer day number (e.g., ``Day01`` -> ``1``)."""
        m = DAY_ID_RE.match(self.day.strip())
        if m:
            return int(m.group(1))
        m_file = DAY_SUMMARY_RE.match(self.source_path.name)
        return int(m_file.group(1)) if m_file else None

    @property
    def canonical_day_id(self) -> str:
        """Return zero-padded canonical day ID (e.g., ``Day01``)."""
        n = self.day_num
        return f"Day{n:02d}" if n is not None else self.day

    @property
    def canonical_filename(self) -> str:
        """Return canonical summary filename (``DayXX_summary.md``)."""
        return f"{self.canonical_day_id}_summary.md"

    @property
    def overview_map_filename(self) -> str:
        """Return paired overview map JPEG filename (``DayXX_overview_map.jpg``)."""
        return f"{self.canonical_day_id}_overview_map.jpg"


@dataclass
class TripSummary:
    """Structured representation of ``descriptions/trip_summary.md``."""

    source_path: Path
    trip: str | None = None
    title: str | None = None
    dates: str | None = None
    days: int | None = None
    distance_mi: str | None = None
    elevation_gain_ft: str | None = None
    elevation_loss_ft: str | None = None
    tags: list[str] = field(default_factory=list)
    extra_frontmatter: dict[str, Any] = field(default_factory=dict)
    intro: str = ""
    outro: str = ""


def _clean_optional_str(val: Any) -> str | None:
    """Convert an optional frontmatter scalar to a trimmed string, or ``None``."""
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _parse_tags(raw_tags: Any) -> list[str]:
    """Normalize frontmatter ``tags`` into a list of non-empty strings."""
    if isinstance(raw_tags, str):
        return [t.strip() for t in raw_tags.split(",") if t.strip()]
    if isinstance(raw_tags, list):
        return [str(t).strip() for t in raw_tags if str(t).strip()]
    return []


def _split_frontmatter_and_sections(md_path: Path) -> tuple[dict[str, Any], dict[str, str]]:
    """Parse optional YAML frontmatter and ``## Heading`` body sections from a Markdown file."""
    text = md_path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()

    frontmatter: dict[str, Any] = {}
    body_start = 0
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
        body_start = end_idx + 1

    sections: dict[str, list[str]] = {}
    current_sec: str | None = None
    preamble: list[str] = []

    for line in lines[body_start:]:
        h_m = SECTION_H2_RE.match(line)
        if h_m:
            current_sec = h_m.group(1).strip().lower()
            sections.setdefault(current_sec, [])
            continue
        if current_sec is None:
            preamble.append(line)
        else:
            sections[current_sec].append(line)

    out = {k: "\n".join(v).strip() for k, v in sections.items()}
    pre_text = "\n".join(preamble).strip()
    if pre_text:
        out.setdefault("_preamble", pre_text)
    return frontmatter, out


def is_summary_file(path: Path) -> bool:
    """Return ``True`` if ``path`` is ``trip_summary.md`` or a ``DayXX_summary.md`` file."""
    low = path.name.lower()
    return low == TRIP_SUMMARY_FILENAME or bool(DAY_SUMMARY_RE.match(path.name))


def parse_day_summary_file(md_path: Path) -> DaySummary:
    """Parse one ``DayXX_summary.md`` file into a ``DaySummary`` object."""
    fm, sections = _split_frontmatter_and_sections(md_path)

    raw_day = _clean_optional_str(fm.get("day"))
    if raw_day is None:
        m_file = DAY_SUMMARY_RE.match(md_path.name)
        raw_day = f"Day{int(m_file.group(1)):02d}" if m_file else md_path.stem
    elif re.fullmatch(r"\d+", raw_day):
        raw_day = f"Day{int(raw_day):02d}"

    summary_text = ""
    for key in ("summary", "day summary", "story", "narrative", "_preamble"):
        if sections.get(key):
            summary_text = sections[key]
            break

    known_keys = {"day", "date", "title", "route", "distance_mi", "elevation_ft", "time", "tags"}
    extra_fm = {k: v for k, v in fm.items() if k not in known_keys}

    return DaySummary(
        source_path=md_path,
        day=raw_day,
        date=_clean_optional_str(fm.get("date")),
        title=_clean_optional_str(fm.get("title")),
        route=_clean_optional_str(fm.get("route")),
        distance_mi=_clean_optional_str(fm.get("distance_mi")),
        elevation_ft=_clean_optional_str(fm.get("elevation_ft")),
        time=_clean_optional_str(fm.get("time")),
        tags=_parse_tags(fm.get("tags")),
        extra_frontmatter=extra_fm,
        summary=summary_text,
    )


def parse_trip_summary_file(md_path: Path) -> TripSummary:
    """Parse ``descriptions/trip_summary.md`` into a ``TripSummary`` object."""
    fm, sections = _split_frontmatter_and_sections(md_path)

    intro_text = ""
    for key in ("intro", "trip intro", "introduction", "overview"):
        if sections.get(key):
            intro_text = sections[key]
            break

    outro_text = ""
    for key in ("outro", "trip outro", "closing", "epilogue", "reflection", "reflections"):
        if sections.get(key):
            outro_text = sections[key]
            break

    days_raw = fm.get("days")
    days_int = int(days_raw) if isinstance(days_raw, int) else (
        int(days_raw) if isinstance(days_raw, str) and days_raw.strip().isdigit() else None
    )

    known_keys = {
        "trip",
        "title",
        "dates",
        "days",
        "distance_mi",
        "elevation_gain_ft",
        "elevation_loss_ft",
        "tags",
    }
    extra_fm = {k: v for k, v in fm.items() if k not in known_keys}

    return TripSummary(
        source_path=md_path,
        trip=_clean_optional_str(fm.get("trip")),
        title=_clean_optional_str(fm.get("title")),
        dates=_clean_optional_str(fm.get("dates")),
        days=days_int,
        distance_mi=_clean_optional_str(fm.get("distance_mi")),
        elevation_gain_ft=_clean_optional_str(fm.get("elevation_gain_ft")),
        elevation_loss_ft=_clean_optional_str(fm.get("elevation_loss_ft")),
        tags=_parse_tags(fm.get("tags")),
        extra_frontmatter=extra_fm,
        intro=intro_text,
        outro=outro_text,
    )


def discover_day_summary_files(descriptions_dir: Path) -> list[Path]:
    """Find all ``DayXX_summary.md`` files under ``descriptions_dir`` (flat or per-day folders)."""
    if not descriptions_dir.is_dir():
        return []
    return sorted(
        p for p in descriptions_dir.rglob("*.md")
        if p.is_file() and DAY_SUMMARY_RE.match(p.name)
    )


def find_trip_summary_file(descriptions_dir: Path) -> Path | None:
    """Locate ``descriptions/trip_summary.md`` if present, else return ``None``."""
    if not descriptions_dir.is_dir():
        return None
    direct = descriptions_dir / TRIP_SUMMARY_FILENAME
    if direct.is_file():
        return direct
    for p in sorted(descriptions_dir.iterdir()):
        if p.is_file() and p.name.lower() == TRIP_SUMMARY_FILENAME:
            return p
    return None


def find_duplicate_day_summaries(summaries: list[DaySummary]) -> dict[str, list[DaySummary]]:
    """Return a map of lowercased canonical day IDs declared by more than one summary file."""
    by_day: dict[str, list[DaySummary]] = defaultdict(list)
    for item in summaries:
        by_day[item.canonical_day_id.lower()].append(item)
    return {k: v for k, v in by_day.items() if len(v) > 1}


def filter_day_summaries(
    summaries: list[DaySummary],
    day_args: list[str] | None,
) -> list[DaySummary]:
    """Filter loaded ``DaySummary`` objects by ``--day`` selectors (day numbers or ISO dates)."""
    if not day_args:
        return summaries

    want_day_nums: set[int] = set()
    want_dates: set[str] = set()
    for d in day_args:
        s = d.strip()
        if re.fullmatch(r"\d+", s):
            want_day_nums.add(int(s))
        else:
            m_d = DAY_ID_RE.match(s)
            if m_d:
                want_day_nums.add(int(m_d.group(1)))
            else:
                want_dates.add(s)

    selected: list[DaySummary] = []
    for item in summaries:
        match_num = item.day_num in want_day_nums if want_day_nums else False
        match_date = (item.date is not None and item.date in want_dates) if want_dates else False
        if match_num or match_date:
            selected.append(item)
    return selected


def bundle_summary_files(src_root: Path, out_path: Path, dry_run: bool = False) -> Path | None:
    """Combine existing ``trip_summary.md`` and ``DayXX_summary.md`` files into one review bundle."""
    if not src_root.exists():
        raise FileNotFoundError(f"Descriptions directory not found: {src_root.resolve()}")

    files: list[Path] = []
    trip_p = find_trip_summary_file(src_root)
    if trip_p is not None:
        files.append(trip_p)
    files.extend(discover_day_summary_files(src_root))

    if not files:
        print(f"No trip_summary.md or DayXX_summary.md files found under {src_root.resolve()}.")
        return None

    chunks: list[str] = []
    for p in files:
        rel = p.relative_to(src_root).as_posix()
        text = p.read_text(encoding="utf-8-sig").strip()
        chunks.append(f"<!-- BEGIN FILE: {rel} -->\n{text}\n<!-- END FILE: {rel} -->")

    if dry_run:
        print(f"[DRY-RUN] Would write {out_path} ({len(files)} summary file(s))")
        return out_path

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
    print(f"[OK] Wrote {out_path} ({len(files)} summary file(s))")
    return out_path


def build_summary_input_bundle(
    cfg: CairnConfig,
    out_path: Path,
    include_private_notes: bool = False,
    dry_run: bool = False,
) -> Path:
    """Build a compact ``trip_summary_input.md`` packet for bottom-up LLM summary generation.

    Combines exact trip/day GPX telemetry, audited ``## Story`` blocks (stripping
    per-photo ``## Media`` lines), and optional non-private ``field_notes.md``
    entries into a single lightweight file ready for one LLM chat upload.
    """
    tz_lbl = cfg.trip.tz_label
    trip_name = cfg.trip_root.name if cfg.trip_root is not None else cfg.paths.output_dir.resolve().parent.name

    # 1. Load GPX tracks keyed by local date
    gpx_by_date: dict[str, dict] = {}
    if cfg.paths.gpx_dir.is_dir():
        for g in load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg, tolerate_errors=True):
            if g.get("date_local") and not g.get("error"):
                gpx_by_date[g["date_local"]] = g

    # 2. Load audited story-unit descriptions grouped by date (or day_num fallback)
    units_by_date: dict[str, list[StoryUnitDescription]] = defaultdict(list)
    units_by_daynum: dict[int, list[StoryUnitDescription]] = defaultdict(list)
    if cfg.paths.descriptions_dir.is_dir():
        for md in discover_description_files(cfg.paths.descriptions_dir):
            d = parse_description_file(md)
            if d.date:
                units_by_date[d.date].append(d)
            elif d.day_num is not None:
                units_by_daynum[d.day_num].append(d)

    all_dates = sorted(set(gpx_by_date.keys()) | set(units_by_date.keys()))
    if not all_dates:
        raise FileNotFoundError(
            f"No GPX tracks or story-unit description files found under "
            f"{cfg.paths.gpx_dir} / {cfg.paths.descriptions_dir}."
        )

    # 3. Load optional field_notes.md
    fn_doc = load_field_notes(cfg.paths.field_notes, cfg.trip.tz)
    trip_notes_visible: list[str] = []
    hidden_private = 0
    if fn_doc is not None:
        for n in fn_doc.trip_notes:
            if n.private and not include_private_notes:
                hidden_private += 1
            else:
                tag_s = f"[{' | '.join(n.tags)}] " if n.tags else ""
                trip_notes_visible.append(f"- {tag_s}{n.text}")

    # 4. Aggregate trip-wide telemetry from GPX tracks
    total_mi = sum(g["total_mi"] for g in gpx_by_date.values())
    total_gain = sum(g["total_gain_ft"] for g in gpx_by_date.values())
    total_loss = sum(g["total_loss_ft"] for g in gpx_by_date.values())
    all_mins = [g["min_ele_ft"] for g in gpx_by_date.values() if g.get("min_ele_ft") is not None]
    all_maxs = [g["max_ele_ft"] for g in gpx_by_date.values() if g.get("max_ele_ft") is not None]
    total_units = sum(len(units_by_date.get(d, [])) for d in all_dates) + sum(len(v) for v in units_by_daynum.values())

    lines: list[str] = [
        f"# Trip Summary Input Bundle — {trip_name}",
        "",
        "> Compact bottom-up input generated by `cairn bundle --for-summary`.",
        "> Contains exact GPX telemetry, audited `## Story` unit narratives (`## Media` lines stripped),",
        "> and optional non-private `field_notes.md` recollections.",
        "",
        "## Trip Telemetry Overview",
        f"- **Trip Slug:** `{trip_name}`",
        f"- **Date Span:** {all_dates[0]} → {all_dates[-1]} ({len(all_dates)} day(s))",
        f"- **Story Units Included:** {total_units}",
    ]
    if gpx_by_date:
        lines.append(f"- **Total Tracked Distance:** {total_mi:.2f} mi")
        lines.append(f"- **Total Smoothed Climb / Descent:** +{total_gain:,.0f} ft / -{total_loss:,.0f} ft")
        if all_mins and all_maxs:
            lines.append(f"- **Trip Elevation Range:** {min(all_mins):,.0f} ft – {max(all_maxs):,.0f} ft")
    lines.append("")

    # Per-day telemetry summary table
    lines.extend([
        "## Day-by-Day Telemetry Table",
        f"| Day | Date | Route | Active Window ({tz_lbl}) | Dist (mi) | Ele Start → End (ft) | Net (ft) | Gain / Loss (ft) | Units |",
        "| :--- | :--- | :--- | :--- | ---: | :--- | ---: | :--- | ---: |",
    ])
    for day_idx, date_str in enumerate(all_dates, start=1):
        g = gpx_by_date.get(date_str)
        day_units = sorted(
            units_by_date.get(date_str, []) + units_by_daynum.get(day_idx, []),
            key=lambda u: u.unit.lower(),
        )
        if g:
            route = g["route_title"]
            win = (
                f"{g['start_local']:%H:%M}–{g['end_local']:%H:%M} "
                f"({format_duration((g['end_local'] - g['start_local']).total_seconds())})"
            )
            dist_s = f"{g['total_mi']:.2f}"
            ele_s = f"{g['start_ele_ft']:,.0f} → {g['end_ele_ft']:,.0f}" if g.get("start_ele_ft") is not None else "-"
            net_v = (
                g["end_ele_ft"] - g["start_ele_ft"]
                if (g.get("start_ele_ft") is not None and g.get("end_ele_ft") is not None)
                else None
            )
            net_s = f"{net_v:+,.0f}" if net_v is not None else "-"
            gl_s = f"+{g['total_gain_ft']:,.0f} / -{g['total_loss_ft']:,.0f}"
        else:
            route, win, dist_s, ele_s, net_s, gl_s = "-", "-", "-", "-", "-", "-"
        lines.append(
            f"| **Day{day_idx:02d}** | {date_str} | {route} | {win} | {dist_s} | {ele_s} | {net_s} | {gl_s} | {len(day_units)} |"
        )

    if cfg.weather.enabled and cfg.weather.summary_injection and gpx_by_date:
        weather_report = analyze_trip_weather(cfg, gpx_tracks=list(gpx_by_date.values()))
        if weather_report is not None:
            lines.extend(["", *format_summary_input_weather_section(weather_report)])

    bio_report = None
    if cfg.biometrics.enabled and cfg.biometrics.summary_injection and gpx_by_date:
        bio_report = analyze_trip_biometrics(cfg, gpx_tracks=list(gpx_by_date.values()))
        if bio_report is not None:
            lines.extend(["", *format_summary_input_biometrics_section(bio_report)])

    if cfg.energy.enabled and cfg.energy.summary_injection and gpx_by_date:
        energy_report = analyze_trip_energy(cfg, gpx_tracks=list(gpx_by_date.values()), bio_report=bio_report)
        if energy_report is not None:
            lines.extend(["", *format_summary_input_energy_section(energy_report)])

    if trip_notes_visible:
        lines.extend(["", "## Trip-Wide Field Notes", *trip_notes_visible])

    # Per-day detailed story sections
    target_rel_paths: list[str] = [TRIP_SUMMARY_FILENAME]
    for day_idx, date_str in enumerate(all_dates, start=1):
        g = gpx_by_date.get(date_str)
        route_lbl = f" — {g['route_title']}" if g else ""
        day_units = sorted(
            units_by_date.get(date_str, []) + units_by_daynum.get(day_idx, []),
            key=lambda u: u.unit.lower(),
        )
        target_rel_paths.append(f"{date_str}/Day{day_idx:02d}_summary.md")

        lines.extend(["", "---", "", f"## Day {day_idx} ({date_str}){route_lbl}"])
        if g:
            net_v = (
                g["end_ele_ft"] - g["start_ele_ft"]
                if (g.get("start_ele_ft") is not None and g.get("end_ele_ft") is not None)
                else None
            )
            net_part = f" (net {net_v:+,.0f} ft)" if net_v is not None else ""
            lines.append(
                f"- **Telemetry:** {g['total_mi']:.2f} mi | "
                f"{g['start_ele_ft']:,.0f} → {g['end_ele_ft']:,.0f} ft{net_part} | "
                f"+{g['total_gain_ft']:,.0f} / -{g['total_loss_ft']:,.0f} ft | "
                f"{g['start_local']:%H:%M}–{g['end_local']:%H:%M} {tz_lbl}"
            )

        if fn_doc is not None:
            day_fn_lines: list[str] = []
            for n in fn_doc.notes_by_date.get(date_str, []):
                if n.private and not include_private_notes:
                    hidden_private += 1
                    continue
                badges: list[str] = []
                if n.time_str:
                    badges.append(f"{n.time_str} {tz_lbl}")
                if n.filename:
                    badges.append(n.filename)
                badges.extend(n.tags)
                prefix = f"**[{' | '.join(badges)}]** " if badges else ""
                day_fn_lines.append(f"- {prefix}{n.text}")
            if day_fn_lines:
                lines.extend(["", "### Field Notes", *day_fn_lines])

        if not day_units:
            lines.extend(["", "*(No story-unit description files found for this day.)*"])
            continue

        for u in day_units:
            title_s = f" — {u.title}" if u.title else ""
            meta_bits = [x for x in (u.location, u.trail_mile, u.elevation_ft, u.time) if x]
            lines.extend(["", f"### {u.unit}{title_s}"])
            if meta_bits:
                lines.append(f"*{' | '.join(meta_bits)}*")
            if u.story:
                lines.extend(["", u.story])

    # Explicit target paths for `cairn unbundle` round-trip
    lines.extend([
        "",
        "---",
        "",
        "## Output File Markers (For `cairn unbundle --summaries`)",
        "Wrap each generated summary file inside `<!-- BEGIN FILE: <path> -->` / `<!-- END FILE: <path> -->` using these exact relative paths:",
        "",
        *[f"- `{rel}`" for rel in target_rel_paths],
    ])
    if hidden_private:
        lines.extend(["", f"*({hidden_private} `[private]` field note(s) were omitted from this bundle.)*"])

    content = "\n".join(lines) + "\n"
    if dry_run:
        print(
            f"[DRY-RUN] Would write {out_path} "
            f"({len(all_dates)} day(s), {total_units} unit stories, {len(content):,} chars)"
        )
        return out_path

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    print(
        f"[OK] Wrote {out_path} "
        f"({len(all_dates)} day(s), {total_units} unit stories, {len(content):,} chars)"
    )
    return out_path
