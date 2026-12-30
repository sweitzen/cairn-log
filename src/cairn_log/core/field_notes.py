"""
cairn-log :: Persistent Trip Field Notes Parser & Unit Resolver (`field_notes.py`)
==================================================================================

Parses human-authored ``trips/<slug>/field_notes.md`` bullets across
``## Trip`` / ``## Trip Notes`` and ``## YYYY-MM-DD`` sections, supporting:
  - Plain day/trip observations (``- Cool, crystal-clear morning.``)
  - Bracketed or leading trail timestamps (``- [14:07] Loose cobbles.`` or ``- 14:07 Loose cobbles.``)
  - Geo- and tag-annotated notes (``- [15:10 | 36.0599, -112.2200 | audio] ...``)
  - Frame-linked notes (``- [20261122_160500.jpg | retro] ...``)
  - Privacy tags (``[private]``, leading or inline) excluded from manifests,
    bundles, and journals unless explicitly requested.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path
import re
from typing import Any

from cairn_log.core.gpx_io import interpolate_gpx
from cairn_log.domain.constants import (
    DEFAULT_IMAGE_EXTS,
    DEFAULT_VIDEO_EXTS,
    ISO_DATE_RE,
    SECTION_HEADING_RE,
)
from cairn_log.domain.geo import extract_date_str
from cairn_log.domain.time_windows import parse_local_hhmm

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
BULLET_RE = re.compile(r"^\s*[-*]\s+(?:\[([^\]]+)\]\s*)?(.+?)\s*$")
HHMM_TOKEN_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?$")
LEADING_HHMM_BODY_RE = re.compile(r"^(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm]\b)?)\s+(.+?)\s*$")
INLINE_PRIVATE_TAG_RE = re.compile(r"\[\s*(?:private|secret|personal)\s*\]", re.IGNORECASE)
LATLON_TOKEN_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)$")
SUPPORTED_NOTE_MEDIA_EXTS: frozenset[str] = frozenset(ext.lower() for ext in (*DEFAULT_IMAGE_EXTS, *DEFAULT_VIDEO_EXTS))


@dataclass(frozen=True)
class FieldNoteEntry:
    """Single parsed bullet from ``field_notes.md``."""

    section: str
    text: str
    time_hhmm: str | None = None
    target_filename: str | None = None
    lat: float | None = None
    lon: float | None = None
    tags: tuple[str, ...] = ()
    is_private: bool = False


@dataclass
class FieldNotesBook:
    """All trip-wide and date-keyed field notes loaded from ``field_notes.md``."""

    source_path: Path | None
    trip_notes: list[FieldNoteEntry] = field(default_factory=list)
    by_date: dict[str, list[FieldNoteEntry]] = field(default_factory=dict)
    skipped_headings: tuple[str, ...] = ()

    @property
    def exists(self) -> bool:
        """Return ``True`` if a ``field_notes.md`` file was found on disk."""
        return self.source_path is not None and self.source_path.is_file()

    @property
    def total_notes(self) -> int:
        """Total count of parsed bullets (both public and private)."""
        return len(self.trip_notes) + sum(len(v) for v in self.by_date.values())

    @property
    def private_count(self) -> int:
        """Count of bullets tagged ``[private]`` across the entire book."""
        priv = sum(1 for n in self.trip_notes if n.is_private)
        for notes in self.by_date.values():
            priv += sum(1 for n in notes if n.is_private)
        return priv


@dataclass
class ResolvedDayFieldNotes:
    """Public/visible field notes mapped onto a specific day's GPX track and story units."""

    trip_notes: list[FieldNoteEntry] = field(default_factory=list)
    day_general_notes: list[tuple[FieldNoteEntry, dict[str, Any] | None]] = field(default_factory=list)
    unit_notes: dict[str, list[tuple[FieldNoteEntry, dict[str, Any] | None, str | None]]] = field(default_factory=dict)
    gap_notes: dict[str, list[tuple[FieldNoteEntry, dict[str, Any] | None]]] = field(default_factory=dict)
    omitted_private_count: int = 0
    unmatched_filenames: list[str] = field(default_factory=list)


def _is_media_filename_token(token: str) -> bool:
    """Return ``True`` if ``token`` is a bare filename with a supported image or video extension."""
    if "/" in token or "\\" in token:
        return False
    return Path(token).suffix.lower() in SUPPORTED_NOTE_MEDIA_EXTS


def _parse_bracket_meta(
    raw_meta: str | None,
) -> tuple[str | None, str | None, float | None, float | None, tuple[str, ...], bool]:
    """Parse ``[15:10 | 36.0599, -112.2200 | audio | private]`` metadata tokens."""
    if not raw_meta:
        return None, None, None, None, (), False

    time_hhmm: str | None = None
    target_fn: str | None = None
    lat: float | None = None
    lon: float | None = None
    tags: list[str] = []
    is_priv = False

    for raw_part in raw_meta.split("|"):
        part = raw_part.strip()
        if not part:
            continue
        low = part.lower()
        if low in ("private", "secret", "personal"):
            is_priv = True
        elif HHMM_TOKEN_RE.match(part):
            time_hhmm = part
        elif LATLON_TOKEN_RE.match(part):
            m = LATLON_TOKEN_RE.match(part)
            if m:
                lat, lon = float(m.group(1)), float(m.group(2))
        elif _is_media_filename_token(part):
            target_fn = part
        else:
            tags.append(part)

    return time_hhmm, target_fn, lat, lon, tuple(tags), is_priv


def _normalize_body_time_and_privacy(
    body_txt: str,
    time_hhmm: str | None,
    is_priv: bool,
) -> tuple[str, str | None, bool]:
    """Extract optional leading ``HH:MM`` and inline ``[private]`` markers from ``body_txt``."""
    cleaned = body_txt
    eff_time = time_hhmm
    eff_priv = is_priv

    m_lead = LEADING_HHMM_BODY_RE.match(cleaned)
    if m_lead and eff_time is None:
        eff_time = m_lead.group(1)
        cleaned = m_lead.group(2).strip()

    if INLINE_PRIVATE_TAG_RE.search(cleaned):
        eff_priv = True
        cleaned = INLINE_PRIVATE_TAG_RE.sub("", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()

    # Re-check leading bracketed meta if leading HH:MM preceded `[private] ...`
    if cleaned.startswith("[") and "]" in cleaned:
        inner, rem = cleaned[1:].split("]", 1)
        p_time, _, _, _, _, p_priv = _parse_bracket_meta(inner)
        if p_priv:
            eff_priv = True
            if eff_time is None and p_time is not None:
                eff_time = p_time
            cleaned = rem.strip()

    return cleaned, eff_time, eff_priv


def load_field_notes(path: Path | None) -> FieldNotesBook:
    """Parse ``field_notes.md`` silently returning an empty ``FieldNotesBook`` when absent."""
    if path is None or not path.is_file():
        return FieldNotesBook(source_path=None)

    raw = HTML_COMMENT_RE.sub("", path.read_text(encoding="utf-8-sig"))
    trip_notes: list[FieldNoteEntry] = []
    by_date: dict[str, list[FieldNoteEntry]] = defaultdict(list)
    skipped_headings: list[str] = []
    cur_sec: str | None = None

    for line in raw.splitlines():
        m_sec = SECTION_HEADING_RE.match(line)
        if m_sec:
            heading = m_sec.group(1).strip()
            if heading.lower().startswith("trip"):
                cur_sec = "trip"
            elif ISO_DATE_RE.match(heading[:10]) and extract_date_str(heading[:10]) == heading[:10]:
                cur_sec = heading[:10]
            else:
                skipped_headings.append(heading)
                cur_sec = None
            continue

        if cur_sec is None:
            continue

        m_bul = BULLET_RE.match(line)
        if not m_bul:
            continue
        meta_raw, body_txt = m_bul.group(1), m_bul.group(2).strip()
        if not body_txt or body_txt.startswith("<!--"):
            continue

        time_hhmm, target_fn, lat, lon, tags, is_priv = _parse_bracket_meta(meta_raw)
        clean_body, time_hhmm, is_priv = _normalize_body_time_and_privacy(body_txt, time_hhmm, is_priv)
        if not clean_body:
            continue

        entry = FieldNoteEntry(
            section=cur_sec,
            text=clean_body,
            time_hhmm=time_hhmm,
            target_filename=target_fn,
            lat=lat,
            lon=lon,
            tags=tags,
            is_private=is_priv,
        )
        if cur_sec == "trip":
            trip_notes.append(entry)
        else:
            by_date[cur_sec].append(entry)

    return FieldNotesBook(source_path=path, trip_notes=trip_notes, by_date=dict(by_date), skipped_headings=tuple(skipped_headings))


def resolve_day_field_notes(
    book: FieldNotesBook,
    date_str: str,
    units: list[dict[str, Any]],
    gpx: dict[str, Any] | None,
    local_tz: tzinfo,
    *,
    include_private: bool = False,
) -> ResolvedDayFieldNotes:
    """Align trip-wide and ``date_str`` field notes against ``units`` and ``gpx``."""
    out = ResolvedDayFieldNotes()
    if not book.exists:
        return out

    for tn in book.trip_notes:
        if tn.is_private and not include_private:
            out.omitted_private_count += 1
            continue
        out.trip_notes.append(tn)

    day_entries = book.by_date.get(date_str, [])
    if not day_entries:
        return out

    frame_map: dict[str, tuple[str, int, str, dict[str, Any]]] = {}
    for u in units:
        uid = u["unit_id"]
        u_items = u.get("prepared_items") or u.get("items") or []
        for pos, it in enumerate(u_items, start=1):
            disp_i = it.get("display_idx", pos)
            frame_map[it["filename"].lower()] = (uid, disp_i, it["filename"], it)

    for entry in day_entries:
        if entry.is_private and not include_private:
            out.omitted_private_count += 1
            continue

        if entry.target_filename:
            hit = frame_map.get(entry.target_filename.lower())
            if hit is not None:
                uid, disp_i, real_fn, item_d = hit
                frame_lbl = f"#{disp_i:02d} (`{real_fn}`)"
                gpx_ctx = {
                    "cum_mi": item_d.get("cum_mi"),
                    "ele_ft": item_d.get("ele_ft"),
                }
                out.unit_notes.setdefault(uid, []).append((entry, gpx_ctx, frame_lbl))
                continue
            out.unmatched_filenames.append(entry.target_filename)
            out.day_general_notes.append((entry, None))
            continue

        if entry.time_hhmm:
            try:
                dt_loc = parse_local_hhmm(date_str, entry.time_hhmm, local_tz)
                ts_val = dt_loc.timestamp()
            except ValueError:
                out.day_general_notes.append((entry, None))
                continue

            gpx_ctx = interpolate_gpx(gpx, ts_val) if (gpx and gpx.get("points")) else None
            placed = False
            for idx, u in enumerate(units):
                u_items = u.get("prepared_items") or u.get("items") or []
                if not u_items:
                    continue
                t0 = float(u.get("ts_start", u_items[0]["ts"]))
                t1 = float(u.get("ts_end", u_items[-1]["ts"]))
                if (t0 - 120.0) <= ts_val <= (t1 + 120.0):
                    out.unit_notes.setdefault(u["unit_id"], []).append((entry, gpx_ctx, None))
                    placed = True
                    break
                if idx > 0:
                    prev_items = units[idx - 1].get("prepared_items") or units[idx - 1].get("items") or []
                    prev_end = float(units[idx - 1].get("ts_end", prev_items[-1]["ts"])) if prev_items else t0
                    if prev_end < ts_val < t0:
                        out.gap_notes.setdefault(u["unit_id"], []).append((entry, gpx_ctx))
                        placed = True
                        break
            if not placed:
                out.day_general_notes.append((entry, gpx_ctx))
            continue

        out.day_general_notes.append((entry, None))

    return out
