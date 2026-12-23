"""
cairn-log :: Persistent Trip Field Notes Parser & Unit Matcher
==============================================================

Parses an optional, human-editable ``field_notes.md`` log stored inside each
trip workspace (``trips/<slug>/field_notes.md`` or legacy ``data/field_notes.md``)
and attaches notes to the appropriate day and story unit when building
``manifest.md`` during ``cairn units``.

If ``field_notes.md`` does not exist, all functions return ``None`` / empty
plans silently with zero warnings or errors.

Supported Markdown Format
-------------------------
Sections are delimited by ``## Trip`` (or ``## Overview`` / ``## General``) and
per-day headings containing an ISO date (e.g., ``## 2026-11-22`` or
``## Day 1 — 2026-11-22``). Bullet items may optionally begin with a bracketed,
pipe-delimited metadata prefix ``[...]`` containing any combination of:

- **Local capture time:** ``HH:MM`` or ``HH:MM:SS`` (24-hour or ``AM``/``PM``)
- **Explicit GPS coordinates:** ``lat, lon`` (e.g., ``36.0598, -112.2219``)
- **Exact media filename:** e.g., ``20261122_144715.jpg`` or ``clip.mp4``
- **Privacy flag:** ``private`` (archived in ``field_notes.md``; omitted from
  ``manifest.md`` unless ``--include-private-notes`` is passed)
- **Source / category tags:** short tokens such as ``audio`` (for voice-to-text
  GPS Logger memos) or ``retro`` (post-chat recollections)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING

from cairn_log.core.geo import extract_date_str
from cairn_log.core.gpx_io import interpolate_gpx

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig


from cairn_log.core.descriptions import SECTION_HEADING_RE as SECTION_H2_RE
BULLET_RE = re.compile(r"^\s*[-*]\s+(.*)$")
PREFIX_BRACKET_RE = re.compile(r"^\[([^\]]+)\]\s*(.*)$")

TIME_24_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
TIME_12_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(am|pm)$", re.IGNORECASE)
COORDS_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*°?\s*,\s*([+-]?\d+(?:\.\d+)?)\s*°?$")
SHORT_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,23}$")
MEDIA_FILENAME_RE = re.compile(
    r"^`?([^`/\n]+?\.(?:jpg|jpeg|heic|heif|tif|tiff|webp|png|mp4|mov|m4v))`?$",
    re.IGNORECASE,
)

TRIP_SECTION_NAMES: frozenset[str] = frozenset({
    "trip",
    "trip notes",
    "trip overview",
    "overview",
    "general",
    "all days",
})

FIELD_NOTES_TEMPLATE = """# Trip Field Notes

<!--
Optional timestamped, GPS-tagged, or frame-anchored trail notes.
Automatically ingested into each day's manifest.md by `cairn units`, and
silently ignored if this file is absent.

Optional leading `[...]` metadata tokens (pipe-delimited, any order):
  - Time      : 14:45  or  14:45:10  or  2:45 PM  (interpreted in trip.timezone)
  - GPS       : 36.0598, -112.2219
  - Filename  : 20261122_144715.jpg  (pins note to that photo/video's #NN row)
  - Privacy   : private  (archived here; omitted from manifest.md by default)
  - Source    : audio  |  retro  (optional provenance tags)
-->

## Trip
<!-- - Trip-wide nutrition, pacing, gear, or theme notes go here. -->
<!-- - [private] Personal thought kept in archive only (excluded from manifest.md). -->

<!--
## 2026-11-22
- Morning note: weather, wakeup conditions, or trailhead impressions.
- [14:45] Timestamped trail note (auto-interpolates mile & elevation from GPX).
- [15:20 | 36.0598, -112.2219 | audio] Voice memo transcript from GPS Logger.
- [20261122_144715.jpg] Note anchored to a specific frame.
- [16:10 | private] Private observation omitted from public manifest.md.
-->
"""


@dataclass(frozen=True)
class FieldNote:
    """Single parsed note entry from ``field_notes.md``."""

    text: str
    date_str: str | None = None
    time_str: str | None = None
    time_utc: datetime | None = None
    ts: float | None = None
    lat: float | None = None
    lon: float | None = None
    filename: str | None = None
    private: bool = False
    tags: tuple[str, ...] = ()
    line_no: int = 0


@dataclass
class FieldNotesDocument:
    """Parsed contents of a trip's ``field_notes.md`` file."""

    source_path: Path
    trip_notes: list[FieldNote] = field(default_factory=list)
    notes_by_date: dict[str, list[FieldNote]] = field(default_factory=dict)

    @property
    def all_notes(self) -> list[FieldNote]:
        """Return every parsed note across ``## Trip`` and all dated sections."""
        out = list(self.trip_notes)
        for d_key in sorted(self.notes_by_date.keys()):
            out.extend(self.notes_by_date[d_key])
        return out

    @property
    def total_count(self) -> int:
        """Return total number of notes (including private notes)."""
        return len(self.trip_notes) + sum(len(v) for v in self.notes_by_date.values())

    @property
    def private_count(self) -> int:
        """Return count of notes tagged ``[private]``."""
        return sum(1 for n in self.all_notes if n.private)

    @property
    def dates(self) -> list[str]:
        """Return sorted list of ``YYYY-MM-DD`` dates present in this document."""
        return sorted(self.notes_by_date.keys())


@dataclass
class AssignedFieldNote:
    """One field note enriched with GPX telemetry and unit/frame placement."""

    note: FieldNote
    placement: str                     # "trip" | "day" | "frame" | "in_unit" | "before_unit" | "en_route" | "after_unit"
    unit_id: str | None = None
    matched_index: int | None = None
    matched_filename: str | None = None
    time_local: datetime | None = None
    sort_ts: float = float("inf")
    phase: str | None = None
    cum_mi: float | None = None
    ele_ft: float | None = None
    lat: float | None = None
    lon: float | None = None
    coord_source: str | None = None


@dataclass
class DayFieldNotesPlan:
    """All resolved field notes for a single trip day ready for ``manifest.md``."""

    source_path: Path | None = None
    trip_notes: list[AssignedFieldNote] = field(default_factory=list)
    day_notes: list[AssignedFieldNote] = field(default_factory=list)
    unit_notes: dict[str, list[AssignedFieldNote]] = field(default_factory=dict)
    hidden_private_count: int = 0
    unmatched_filenames: list[str] = field(default_factory=list)

    @property
    def visible_count(self) -> int:
        """Return total number of visible notes across trip, day, and unit buckets."""
        return (
            len(self.trip_notes)
            + len(self.day_notes)
            + sum(len(v) for v in self.unit_notes.values())
        )

    @property
    def has_any(self) -> bool:
        """Return ``True`` if there are any visible notes or hidden private notes."""
        return self.visible_count > 0 or self.hidden_private_count > 0


def _parse_time_token(token: str, date_str: str | None, local_tz: tzinfo) -> tuple[str, datetime | None] | None:
    """Parse ``HH:MM``, ``HH:MM:SS``, or 12-hour ``H:MM AM/PM`` into ``(norm_str, time_utc)``."""
    s = token.strip()
    m12 = TIME_12_RE.match(s)
    if m12:
        hh, mm, ss_s, ampm = m12.groups()
        h = int(hh)
        m = int(mm)
        sec = int(ss_s) if ss_s is not None else 0
        if not (1 <= h <= 12 and 0 <= m <= 59 and 0 <= sec <= 59):
            return None
        if ampm.lower() == "pm" and h != 12:
            h += 12
        elif ampm.lower() == "am" and h == 12:
            h = 0
        norm = f"{h:02d}:{m:02d}:{sec:02d}" if ss_s is not None else f"{h:02d}:{m:02d}"
    else:
        m24 = TIME_24_RE.match(s)
        if not m24:
            return None
        hh, mm, ss_s = m24.groups()
        h = int(hh)
        m = int(mm)
        sec = int(ss_s) if ss_s is not None else 0
        if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= sec <= 59):
            return None
        norm = f"{h:02d}:{m:02d}:{sec:02d}" if ss_s is not None else f"{h:02d}:{m:02d}"

    time_utc: datetime | None = None
    if date_str is not None:
        base = datetime.strptime(date_str, "%Y-%m-%d")
        local_dt = base.replace(hour=h, minute=m, second=sec, tzinfo=local_tz)
        time_utc = local_dt.astimezone(timezone.utc)
    return norm, time_utc


def _parse_coords_token(token: str) -> tuple[float, float] | None:
    """Parse ``lat, lon`` coordinates into validated WGS84 floats."""
    m = COORDS_RE.match(token.strip())
    if not m:
        return None
    lat = float(m.group(1))
    lon = float(m.group(2))
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if lat == 0.0 and lon == 0.0:
        return None
    return lat, lon


def _parse_bullet_prefix(
    raw_body: str,
    date_str: str | None,
    local_tz: tzinfo,
) -> tuple[str, dict]:
    """Extract optional leading ``[tok1 | tok2]`` metadata from a note bullet.

    Leaves prose starting with non-metadata brackets (e.g., ``[Note from partner: ...]``)
    untouched as plain note text.
    """
    m = PREFIX_BRACKET_RE.match(raw_body.strip())
    if not m:
        return raw_body.strip(), {}

    bracket_inner, rest = m.group(1).strip(), m.group(2).strip()
    if not bracket_inner or not rest:
        return raw_body.strip(), {}

    tokens = [t.strip() for t in bracket_inner.split("|") if t.strip()]
    if not tokens:
        return raw_body.strip(), {}

    meta: dict = {
        "time_str": None,
        "time_utc": None,
        "lat": None,
        "lon": None,
        "filename": None,
        "private": False,
        "tags": [],
    }

    for tok in tokens:
        low = tok.lower()
        if low == "private":
            meta["private"] = True
            continue

        t_parsed = _parse_time_token(tok, date_str, local_tz)
        if t_parsed is not None and meta["time_str"] is None:
            meta["time_str"], meta["time_utc"] = t_parsed
            continue

        c_parsed = _parse_coords_token(tok)
        if c_parsed is not None and meta["lat"] is None:
            meta["lat"], meta["lon"] = c_parsed
            continue

        fn_m = MEDIA_FILENAME_RE.match(tok)
        if fn_m is not None and meta["filename"] is None:
            meta["filename"] = Path(fn_m.group(1).strip()).name
            continue

        if SHORT_TAG_RE.match(tok):
            if low not in meta["tags"]:
                meta["tags"].append(low)
            continue

        # Token did not match any valid metadata form -> treat bracket as normal prose
        return raw_body.strip(), {}

    return rest, meta


def load_field_notes(path: Path | None, local_tz: tzinfo) -> FieldNotesDocument | None:
    """Load and parse ``field_notes.md`` if present; return ``None`` silently if absent."""
    if path is None or not path.is_file():
        return None

    raw_text = path.read_text(encoding="utf-8-sig")
    # Strip multi-line HTML comments (e.g. template usage hints) while preserving line numbers
    cleaned_lines: list[tuple[int, str]] = []
    in_comment = False
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line
        if in_comment:
            if "-->" in line:
                _, _, line = line.partition("-->")
                in_comment = False
            else:
                continue
        while "<!--" in line:
            before, _, after = line.partition("<!--")
            if "-->" in after:
                _, _, tail = after.partition("-->")
                line = before + tail
            else:
                line = before
                in_comment = True
                break
        cleaned_lines.append((line_no, line))

    doc = FieldNotesDocument(source_path=path)
    current_bucket: str | None = None   # "trip" or "YYYY-MM-DD"
    pending_entries: list[tuple[str, int, str]] = []  # (bucket, line_no, raw_text)

    for line_no, line in cleaned_lines:
        h2_m = SECTION_H2_RE.match(line)
        if h2_m:
            heading = h2_m.group(1).strip()
            low_h = heading.lower()
            if low_h in TRIP_SECTION_NAMES:
                current_bucket = "trip"
            else:
                d_str = extract_date_str(heading)
                current_bucket = d_str if d_str else None
            continue

        if current_bucket is None:
            continue

        stripped = line.strip()
        if not stripped:
            continue

        b_m = BULLET_RE.match(line)
        if b_m:
            body = b_m.group(1).strip()
            if body:
                pending_entries.append((current_bucket, line_no, body))
        elif pending_entries and (line.startswith("  ") or line.startswith("\t")):
            prev_bucket, prev_ln, prev_body = pending_entries[-1]
            if prev_bucket == current_bucket:
                pending_entries[-1] = (prev_bucket, prev_ln, f"{prev_body} {stripped}".strip())

    for bucket, line_no, raw_body in pending_entries:
        date_str = None if bucket == "trip" else bucket
        text, meta = _parse_bullet_prefix(raw_body, date_str, local_tz)
        if not text:
            continue

        time_utc: datetime | None = meta.get("time_utc")
        note = FieldNote(
            text=text,
            date_str=date_str,
            time_str=meta.get("time_str"),
            time_utc=time_utc,
            ts=time_utc.timestamp() if time_utc is not None else None,
            lat=meta.get("lat"),
            lon=meta.get("lon"),
            filename=meta.get("filename"),
            private=bool(meta.get("private", False)),
            tags=tuple(meta.get("tags") or ()),
            line_no=line_no,
        )
        if bucket == "trip":
            doc.trip_notes.append(note)
        else:
            doc.notes_by_date.setdefault(bucket, []).append(note)

    return doc


def assign_day_notes_to_units(
    doc: FieldNotesDocument | None,
    date_str: str,
    gpx: dict,
    unit_summaries: list[dict],
    cfg: CairnConfig,
    include_private: bool = False,
) -> DayFieldNotesPlan:
    """Attach trip/day field notes to their matching day overview or story unit."""
    if doc is None:
        return DayFieldNotesPlan()

    local_tz = cfg.trip.tz
    plan = DayFieldNotesPlan(source_path=doc.source_path)

    # Index every media item across the day's units by lowercased filename
    item_lookup: dict[str, tuple[str, int, dict]] = {}
    unit_windows: list[tuple[str, float, float]] = []
    for u in unit_summaries:
        uid = u["unit_id"]
        items = u["items"]
        if items:
            unit_windows.append((uid, items[0]["ts"], items[-1]["ts"]))
        for idx, it in enumerate(items, start=1):
            item_lookup[it["filename"].lower()] = (uid, idx, it)

    # 1. Trip-wide notes
    for note in doc.trip_notes:
        if note.private and not include_private:
            plan.hidden_private_count += 1
            continue
        plan.trip_notes.append(
            AssignedFieldNote(
                note=note,
                placement="trip",
                lat=note.lat,
                lon=note.lon,
                coord_source="note" if note.lat is not None else None,
            )
        )

    # 2. Dated notes for date_str
    for note in doc.notes_by_date.get(date_str, []):
        if note.private and not include_private:
            plan.hidden_private_count += 1
            continue

        # Case A: Filename-anchored note -> attach directly to that unit & #NN item
        if note.filename is not None:
            hit = item_lookup.get(note.filename.lower())
            if hit is not None:
                uid, idx, it = hit
                lat = note.lat if note.lat is not None else (it.get("exif_lat") if it["phase"] != "TRAIL" and it.get("exif_lat") is not None else it.get("lat"))
                lon = note.lon if note.lon is not None else (it.get("exif_lon") if it["phase"] != "TRAIL" and it.get("exif_lon") is not None else it.get("lon"))
                assigned = AssignedFieldNote(
                    note=note,
                    placement="frame",
                    unit_id=uid,
                    matched_index=idx,
                    matched_filename=it["filename"],
                    time_local=it["time_local"],
                    sort_ts=it["ts"],
                    phase=it["phase"],
                    cum_mi=it["cum_mi"],
                    ele_ft=it["ele_ft"],
                    lat=lat,
                    lon=lon,
                    coord_source="note" if note.lat is not None else "frame",
                )
                plan.unit_notes.setdefault(uid, []).append(assigned)
                continue
            else:
                plan.unmatched_filenames.append(note.filename)

        # Case B: Timestamped note -> interpolate GPX & attach to enclosing or nearest unit
        if note.ts is not None and unit_windows:
            interp = interpolate_gpx(gpx, note.ts)
            t_loc = note.time_utc.astimezone(local_tz) if note.time_utc is not None else None
            lat = note.lat if note.lat is not None else interp["lat"]
            lon = note.lon if note.lon is not None else interp["lon"]
            c_src = "note" if note.lat is not None else "GPX"

            target_uid: str | None = None
            placement = "en_route"
            for uid, u0, u1 in unit_windows:
                if u0 <= note.ts <= u1:
                    target_uid = uid
                    placement = "in_unit"
                    break

            if target_uid is None:
                if note.ts < unit_windows[0][1]:
                    target_uid = unit_windows[0][0]
                    placement = "before_unit"
                elif note.ts > unit_windows[-1][2]:
                    target_uid = unit_windows[-1][0]
                    placement = "after_unit"
                else:
                    # Chronologically nearest unit boundary across the gap
                    best_uid = unit_windows[0][0]
                    best_dt = float("inf")
                    for uid, u0, u1 in unit_windows:
                        d = min(abs(note.ts - u0), abs(note.ts - u1))
                        if d < best_dt:
                            best_dt = d
                            best_uid = uid
                    target_uid = best_uid
                    placement = "en_route"

            assigned = AssignedFieldNote(
                note=note,
                placement=placement,
                unit_id=target_uid,
                time_local=t_loc,
                sort_ts=note.ts,
                phase=interp["phase"],
                cum_mi=interp["cum_mi"],
                ele_ft=interp["ele_ft"],
                lat=lat,
                lon=lon,
                coord_source=c_src,
            )
            plan.unit_notes.setdefault(target_uid, []).append(assigned)
            continue

        # Case C: Undated day-level note (or coords-only note)
        plan.day_notes.append(
            AssignedFieldNote(
                note=note,
                placement="day",
                lat=note.lat,
                lon=note.lon,
                coord_source="note" if note.lat is not None else None,
            )
        )

    for uid in plan.unit_notes:
        plan.unit_notes[uid].sort(key=lambda a: (a.sort_ts, a.note.line_no))

    return plan


def format_field_note_markdown(entry: AssignedFieldNote, tz_label: str) -> str:
    """Format one ``AssignedFieldNote`` into a concise Markdown bullet for ``manifest.md``."""
    note = entry.note
    badges: list[str] = []

    if entry.placement == "frame" and entry.matched_index is not None and entry.matched_filename:
        badges.append(f"#{entry.matched_index:02d} (`{entry.matched_filename}`)")

    if entry.time_local is not None:
        fmt = "%H:%M:%S" if (note.time_str and note.time_str.count(":") == 2) else "%H:%M"
        badges.append(f"{entry.time_local.strftime(fmt)} {tz_label}")
    elif note.time_str:
        badges.append(f"{note.time_str} {tz_label}")

    if entry.cum_mi is not None:
        phase_suffix = f" {entry.phase}" if (entry.phase and entry.phase != "TRAIL") else ""
        badges.append(f"mi {entry.cum_mi:.2f}{phase_suffix}")

    if entry.ele_ft is not None:
        badges.append(f"{entry.ele_ft:,.0f} ft")

    if note.lat is not None and note.lon is not None:
        badges.append(f"`{note.lat:.5f}, {note.lon:.5f}`")

    if entry.placement == "before_unit":
        badges.append("before unit")
    elif entry.placement == "en_route":
        badges.append("en route")
    elif entry.placement == "after_unit":
        badges.append("after unit")

    for tag in note.tags:
        badges.append(tag)
    if note.private:
        badges.append("private")

    if badges:
        return f"- **[{' | '.join(badges)}]** {note.text}"
    return f"- {note.text}"
