"""
cairn-log :: Automatic Travel Timezone History Resolver
=======================================================

Pure standard-library helpers that derive historical travel timezone windows
from:
  1. Android on-device Google Maps ``shared/Timeline.json`` exports
     (``semanticSegments`` carrying ``startTimeTimezoneUtcOffsetMinutes`` and
     ``endTimeTimezoneUtcOffsetMinutes``), automatically filtering out normal
     home DST changes (e.g., CDT <-> CST) so only genuine away-from-home
     timezone spans are emitted.
  2. An optional gitignored ``shared/timezone_windows.yml`` registry for
     pre-Timeline trips or manual travel overrides (keeping personal travel
     dates completely out of Git-tracked ``config.yml``).

Reusable by LibreView CGM ingestion and any future floating-local-time log
parser without importing ``pipeline/`` or ``sqlite3``.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from cairn_log.adapters.libreview import LibreViewTzWindow, parse_libreview_window_bound
from cairn_log.config import resolve_timezone
from cairn_log.core.yaml_io import load_yaml_file


def _parse_iso_to_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string (with ``Z`` or ``±HH:MM``) into UTC."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_offset_label(offset_min: int) -> str:
    """Format an integer UTC offset in minutes as ``UTC±HH:MM``."""
    sign = "-" if offset_min < 0 else "+"
    hrs, mins = divmod(abs(offset_min), 60)
    return f"UTC{sign}{hrs:02d}:{mins:02d}"


def _home_offset_minutes(dt_utc: datetime, home_tz: tzinfo) -> int:
    """Return ``home_tz``'s UTC offset in integer minutes at ``dt_utc``."""
    off = dt_utc.astimezone(home_tz).utcoffset()
    if off is None:
        return 0
    return int(round(off.total_seconds() / 60.0))


def extract_timeline_tz_windows(
    timeline_path: Path | None,
    home_tz: tzinfo,
    min_span_minutes: float = 10.0,
) -> list[LibreViewTzWindow]:
    """Extract non-home travel timezone windows from an Android ``Timeline.json`` file.

    Returns an empty list silently if ``timeline_path`` is missing, unreadable,
    or lacks ``startTimeTimezoneUtcOffsetMinutes`` / ``endTimeTimezoneUtcOffsetMinutes``
    metadata. Emitted windows are marked ``snappable=True`` so floating-local
    parsers (such as LibreView CGM) can refine entry/exit bounds to the exact
    minute of the device clock flip.
    """
    if timeline_path is None or not timeline_path.is_file():
        return []

    try:
        data = json.loads(timeline_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []

    if isinstance(data, dict):
        segs = data.get("semanticSegments")
    elif isinstance(data, list):
        segs = data
    else:
        return []

    if not isinstance(segs, list) or not segs:
        return []

    # Collect (utc_dt, offset_min) anchors from segments with explicit capture offsets
    anchors: list[tuple[datetime, int]] = []
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        s_off = seg.get("startTimeTimezoneUtcOffsetMinutes")
        e_off = seg.get("endTimeTimezoneUtcOffsetMinutes")
        if s_off is None and e_off is None:
            continue
        if isinstance(s_off, (int, float)) and not isinstance(s_off, bool):
            t_s = _parse_iso_to_utc(seg.get("startTime"))
            if t_s is not None:
                anchors.append((t_s, int(round(s_off))))
        if isinstance(e_off, (int, float)) and not isinstance(e_off, bool):
            t_e = _parse_iso_to_utc(seg.get("endTime"))
            if t_e is not None:
                anchors.append((t_e, int(round(e_off))))

    if not anchors:
        return []

    # Sort chronologically and collapse duplicate timestamps (prefer non-home if tied at boundary)
    anchors.sort(key=lambda x: x[0])
    dedup: list[tuple[datetime, int]] = []
    for t_utc, off_min in anchors:
        if dedup and dedup[-1][0] == t_utc:
            if off_min != _home_offset_minutes(t_utc, home_tz):
                dedup[-1] = (t_utc, off_min)
        else:
            dedup.append((t_utc, off_min))

    # Group contiguous anchors whose offset differs from home_tz at that instant
    windows: list[LibreViewTzWindow] = []
    n = len(dedup)
    i = 0
    while i < n:
        t_utc, off_min = dedup[i]
        if off_min == _home_offset_minutes(t_utc, home_tz):
            i += 1
            continue

        run_start = i
        j = i + 1
        while j < n and dedup[j][1] == off_min and off_min != _home_offset_minutes(dedup[j][0], home_tz):
            j += 1

        first_utc = dedup[run_start][0]
        last_utc = dedup[j - 1][0]
        span_min = (last_utc - first_utc).total_seconds() / 60.0
        # Keep multi-anchor spans or spans >= min_span_minutes (ignore stray 0-min blips)
        if span_min >= min_span_minutes or (j - run_start) >= 2:
            travel_tz = timezone(timedelta(minutes=off_min))
            start_naive = first_utc.astimezone(travel_tz).replace(tzinfo=None)
            end_naive = last_utc.astimezone(travel_tz).replace(tzinfo=None)
            windows.append(
                LibreViewTzWindow(
                    start_naive=start_naive,
                    end_naive=end_naive,
                    tz=travel_tz,
                    tz_name=_format_offset_label(off_min),
                    snappable=True,
                    source="timeline",
                )
            )
        i = j

    return windows


def load_shared_timezone_windows(yaml_path: Path | None) -> list[LibreViewTzWindow]:
    """Load optional personal travel timezone windows from ``shared/timezone_windows.yml``."""
    if yaml_path is None or not yaml_path.is_file():
        return []

    raw = load_yaml_file(yaml_path)
    items: Any = None
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = raw.get("timezone_windows") or raw.get("windows")
    if not isinstance(items, list):
        return []

    out: list[LibreViewTzWindow] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        s_raw = str(entry.get("start") or "").strip()
        e_raw = str(entry.get("end") or "").strip()
        tz_raw = entry.get("timezone")
        if not s_raw or not e_raw or tz_raw is None:
            continue
        fb = float(entry.get("fallback_offset_hours", -7.0))
        tz_name, tz_obj, _lbl = resolve_timezone(tz_raw, fallback_offset_hours=fb)
        out.append(
            LibreViewTzWindow(
                start_naive=parse_libreview_window_bound(s_raw, is_end=False),
                end_naive=parse_libreview_window_bound(e_raw, is_end=True),
                tz=tz_obj,
                tz_name=tz_name,
                snappable=False,
                source="shared_yaml",
            )
        )
    return out
