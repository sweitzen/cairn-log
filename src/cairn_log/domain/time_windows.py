"""
cairn-log :: Timezone Resolution & DST-Safe UTC Window Primitives
=================================================================

Provides IANA and fixed-offset ``tzinfo`` resolution, date-aware timezone
abbreviations, local calendar-day UTC bounds, strictly monotonic 3,600,000 ms
UTC hourly bin generation across 23-hour spring-forward and 25-hour fall-back
DST transitions, and travel timezone window parsing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import math
import re
from typing import Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cairn_log.domain.geo import extract_date_str, extract_year_month_str

MINUTE_MS = 60_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000

UTC_OFFSET_RE = re.compile(r"^UTC([+-])(\d{1,2})(?::(\d{2}))?$", re.IGNORECASE)
TIME_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*(?:-|–|to)\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TravelTzWindow:
    """Naive device-clock window ``[start_naive, end_naive]`` mapped to a destination timezone."""

    start_naive: datetime
    end_naive: datetime
    tz: tzinfo
    tz_name: str
    snappable: bool = False


def is_utc_timezone_name(tz_name: str | None) -> bool:
    """Return ``True`` when ``tz_name`` denotes fixed UTC rather than a floating local zone."""
    cleaned = (tz_name or "UTC").strip().upper()
    return cleaned in ("UTC", "Z", "ETC/UTC", "UTC+00:00", "UTC-00:00", "UTC+0", "UTC-0")


def _coerce_reference_dt(tz: tzinfo, ref_dt: datetime | str | None) -> datetime:
    """Resolve an optional ``datetime``, ISO date, or trip slug token into an aware probe ``datetime``."""
    if isinstance(ref_dt, datetime):
        return ref_dt.replace(tzinfo=tz) if ref_dt.tzinfo is None else ref_dt.astimezone(tz)
    if isinstance(ref_dt, str) and ref_dt.strip():
        text = ref_dt.strip()
        ymd = extract_date_str(text)
        if ymd is not None:
            yr, mo, dy = (int(part) for part in ymd.split("-"))
            return datetime(yr, mo, dy, 12, 0, tzinfo=tz)
        ym = extract_year_month_str(text)
        if ym is not None:
            return datetime(ym[0], ym[1], 15, 12, 0, tzinfo=tz)
    return datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc).astimezone(tz)


def format_utc_offset(tz: tzinfo, ref_dt: datetime | str | None = None) -> str:
    """Format a timezone's UTC offset at ``ref_dt`` as ``'UTC+HH:MM'`` or ``'UTC-HH:MM'``."""
    probe = _coerce_reference_dt(tz, ref_dt)
    offset = probe.utcoffset() or timedelta(0)
    total_min = int(round(offset.total_seconds() / 60.0))
    if total_min == 0:
        return "UTC"
    sign = "+" if total_min >= 0 else "-"
    hrs, mins = divmod(abs(total_min), 60)
    return f"UTC{sign}{hrs:02d}:{mins:02d}"


def fixed_offset_tz_from_minutes(offset_min: int) -> tuple[tzinfo, str]:
    """Construct a fixed-offset ``(tzinfo, 'UTC±HH:MM')`` pair from signed UTC offset minutes."""
    if offset_min == 0:
        return timezone.utc, "UTC"
    lbl = format_utc_offset(timezone(timedelta(minutes=offset_min)))
    return timezone(timedelta(minutes=offset_min), name=lbl), lbl


def format_tz_label(
    tz_name: str | None,
    tz_obj: tzinfo,
    *,
    explicit_label: str | None = None,
    ref_dt: datetime | str | None = None,
) -> str:
    """Return a date-aware human-readable timezone abbreviation (e.g. ``MDT`` vs. ``MST``) or UTC offset."""
    if explicit_label and explicit_label.strip():
        return explicit_label.strip()
    if is_utc_timezone_name(tz_name):
        return "UTC"
    probe = _coerce_reference_dt(tz_obj, ref_dt)
    sample_name = probe.tzname()
    if sample_name and not sample_name.startswith(("UTC", "+", "-")):
        return sample_name
    return format_utc_offset(tz_obj, probe)


def event_tz_label(dt_local: datetime, fallback_label: str) -> str:
    """Return ``dt_local``'s specific DST abbreviation when ``fallback_label`` spans multiple zones."""
    if "/" not in fallback_label:
        return fallback_label
    sample = dt_local.tzname()
    if sample and not sample.startswith(("UTC", "+", "-")):
        return sample
    if dt_local.tzinfo is not None:
        return format_utc_offset(dt_local.tzinfo, dt_local)
    return fallback_label


def _parse_fixed_utc_offset(text: str) -> tzinfo | None:
    """Parse a ``'UTC±HH[:MM]'`` token into a fixed ``tzinfo``, or ``None`` if out of bounds."""
    match = UTC_OFFSET_RE.match(text)
    if not match:
        return None
    sign = 1 if match.group(1) == "+" else -1
    hrs = int(match.group(2))
    mins = int(match.group(3) or "0")
    if not (0 <= hrs <= 23 and 0 <= mins <= 59):
        return None
    total_min = sign * (hrs * 60 + mins)
    if total_min == 0:
        return timezone.utc
    return timezone(timedelta(minutes=total_min), name=f"UTC{match.group(1)}{hrs:02d}:{mins:02d}")


def localize_monotonic(naive: datetime, local_tz: tzinfo) -> datetime:
    """Attach ``local_tz`` to ``naive``, clamping nonexistent spring-forward gap times to the transition instant."""
    dt0 = naive.replace(tzinfo=local_tz, fold=0)
    dt1 = naive.replace(tzinfo=local_tz, fold=1)
    off0 = dt0.utcoffset()
    off1 = dt1.utcoffset()
    if off0 is None or off1 is None or off0 >= off1:
        return dt0
    roundtrip = dt0.astimezone(timezone.utc).astimezone(local_tz).replace(tzinfo=None)
    if roundtrip == naive:
        return dt0
    lo_sec = int(dt1.astimezone(timezone.utc).timestamp())
    hi_sec = int(dt0.astimezone(timezone.utc).timestamp())
    while lo_sec < hi_sec:
        mid_sec = (lo_sec + hi_sec) // 2
        probe_loc = datetime.fromtimestamp(mid_sec, tz=timezone.utc).astimezone(local_tz)
        if probe_loc.utcoffset() == off0:
            lo_sec = mid_sec + 1
        else:
            hi_sec = mid_sec
    return datetime.fromtimestamp(lo_sec, tz=timezone.utc).astimezone(local_tz)


def resolve_timezone(tz_name: str | None, fallback_offset_hours: float = 0.0) -> tzinfo:
    """Resolve an IANA timezone name or ``'UTC±HH:MM'`` token, falling back to fixed UTC offset."""
    cleaned = (tz_name or "UTC").strip()
    if not cleaned or is_utc_timezone_name(cleaned):
        return timezone.utc

    if UTC_OFFSET_RE.match(cleaned):
        fixed = _parse_fixed_utc_offset(cleaned)
        if fixed is not None:
            return fixed
    else:
        try:
            return ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass

    fb = float(fallback_offset_hours)
    if math.isfinite(fb) and -24.0 < fb < 24.0:
        return timezone(timedelta(hours=fb))
    return timezone.utc


def local_day_bounds_utc(date_str: str, local_tz: tzinfo) -> tuple[datetime, datetime]:
    """Return exact ``(start_utc, end_utc)`` spanning local midnight-to-midnight of ``date_str``.

    Automatically spans 23 hours on DST spring-forward days, 24 hours on standard
    days, and 25 hours on DST fall-back days.
    """
    base = datetime.strptime(date_str, "%Y-%m-%d")
    next_day = base + timedelta(days=1)
    start_local = localize_monotonic(base, local_tz)
    end_local = localize_monotonic(next_day, local_tz)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def iter_utc_hour_bins(date_str: str, local_tz: tzinfo) -> list[tuple[int, int, datetime]]:
    """Generate ``(bin_start_ms, bin_end_ms, hour_local)`` stepped strictly in UTC hours.

    Stepping in UTC milliseconds avoids PEP 495 ``fold`` collisions and preserves
    every distinct 60-minute UTC interval across 23-hour and 25-hour DST days.
    """
    start_utc, end_utc = local_day_bounds_utc(date_str, local_tz)
    start_ms = int(round(start_utc.timestamp() * 1000.0))
    end_ms = int(round(end_utc.timestamp() * 1000.0))
    bins: list[tuple[int, int, datetime]] = []
    cur_ms = start_ms
    while cur_ms < end_ms:
        nxt_ms = min(end_ms, cur_ms + HOUR_MS)
        hour_local = datetime.fromtimestamp(cur_ms / 1000.0, tz=timezone.utc).astimezone(local_tz)
        bins.append((cur_ms, nxt_ms, hour_local))
        cur_ms = nxt_ms
    return bins


def parse_local_hhmm(date_str: str, hhmm: str, local_tz: tzinfo) -> datetime:
    """Parse ``'HH:MM'`` or ``'HH:MM:SS'`` on ``date_str`` in ``local_tz`` (``'24:00'`` -> next-day midnight)."""
    cleaned = hhmm.strip()
    parts = cleaned.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Expected HH:MM or HH:MM:SS time token, got {hhmm!r}.")
    hour = int(parts[0])
    minute = int(parts[1])
    second = int(parts[2]) if len(parts) == 3 else 0
    base = datetime.strptime(date_str, "%Y-%m-%d")
    if hour == 24 and minute == 0 and second == 0:
        return localize_monotonic(base + timedelta(days=1), local_tz)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"Out-of-range time token {hhmm!r} on {date_str}.")
    return localize_monotonic(base.replace(hour=hour, minute=minute, second=second), local_tz)


def parse_local_time_window(
    spec: str,
    date_str: str,
    local_tz: tzinfo,
) -> tuple[datetime, datetime]:
    """Parse a local time window like ``'08:30-16:30'`` or ``'00:00-24:00'`` into ``(start_utc, end_utc)``."""
    match = TIME_WINDOW_RE.match(spec or "")
    if not match:
        raise ValueError(
            f"Invalid --time-window value '{spec}'. Expected 'HH:MM-HH:MM' (e.g., '08:30-16:30')."
        )
    start_tok, end_tok = match.group(1), match.group(2)
    if start_tok.split(":", 1)[0] == "24":
        raise ValueError(f"Invalid start time in --time-window '{spec}'.")
    t0_utc = parse_local_hhmm(date_str, start_tok, local_tz).astimezone(timezone.utc)
    t1_utc = parse_local_hhmm(date_str, end_tok, local_tz).astimezone(timezone.utc)
    if t1_utc <= t0_utc:
        raise ValueError(f"--time-window end must be after start: '{spec}'.")
    return t0_utc, t1_utc


def parse_window_bound(raw: str, is_end: bool = False) -> datetime:
    """Parse a naive device-time window bound (``YYYY-MM-DD`` or ``YYYY-MM-DD HH:MM[:SS]``)."""
    text = raw.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        day_dt = datetime.strptime(text, "%Y-%m-%d")
        return day_dt.replace(hour=23, minute=59, second=59) if is_end else day_dt
    except ValueError as exc:
        raise ValueError(
            f"Invalid timezone window bound {raw!r}; expected 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM'."
        ) from exc


def _host_has_iana_tzdata() -> bool:
    """Return ``True`` when the Python runtime can load standard IANA ``zoneinfo`` entries."""
    try:
        ZoneInfo("America/New_York")
        return True
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return False


def make_travel_tz_window(
    start_raw: str,
    end_raw: str,
    tz_name: str,
    *,
    fallback_offset_hours: float | None = None,
    snappable: bool = False,
) -> TravelTzWindow:
    """Validate bounds and IANA/UTC timezone tokens and construct a ``TravelTzWindow``."""
    clean_tz = tz_name.strip()
    if not clean_tz:
        raise ValueError("Missing timezone name in travel timezone window.")
    if is_utc_timezone_name(clean_tz):
        tz_obj: tzinfo = timezone.utc
    elif UTC_OFFSET_RE.match(clean_tz):
        fixed_tz = _parse_fixed_utc_offset(clean_tz)
        if fixed_tz is None:
            raise ValueError(f"Out-of-range UTC offset {clean_tz!r} in travel timezone window.")
        tz_obj = fixed_tz
    else:
        try:
            tz_obj = ZoneInfo(clean_tz)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            if (
                fallback_offset_hours is not None
                and not _host_has_iana_tzdata()
                and math.isfinite(fallback_offset_hours)
                and -24.0 < fallback_offset_hours < 24.0
            ):
                fb = float(fallback_offset_hours)
                tz_obj = timezone.utc if fb == 0.0 else timezone(timedelta(hours=fb))
            else:
                raise ValueError(f"Unknown IANA timezone {clean_tz!r} in travel timezone window.") from exc
    start_naive = parse_window_bound(start_raw, is_end=False)
    end_naive = parse_window_bound(end_raw, is_end=True)
    if end_naive < start_naive:
        raise ValueError(f"Timezone window end ({end_raw!r}) precedes start ({start_raw!r}).")
    return TravelTzWindow(
        start_naive=start_naive,
        end_naive=end_naive,
        tz=tz_obj,
        tz_name=clean_tz,
        snappable=snappable,
    )


def parse_tz_window_spec(spec: str) -> TravelTzWindow:
    """Parse ``'START..END=TIMEZONE'`` CLI/config spec into a ``TravelTzWindow``."""
    if "=" not in spec or ".." not in spec:
        raise ValueError(
            f"Invalid timezone window {spec!r}; expected 'YYYY-MM-DD[ HH:MM]..YYYY-MM-DD[ HH:MM]=IANA_TZ'."
        )
    span_part, tz_part = spec.rsplit("=", 1)
    start_raw, end_raw = span_part.split("..", 1)
    return make_travel_tz_window(start_raw, end_raw, tz_part, snappable=False)


def tz_for_naive(
    dt_naive: datetime,
    default_tz: tzinfo,
    windows: Sequence[TravelTzWindow],
) -> tzinfo:
    """Return the active ``tzinfo`` for ``dt_naive`` across travel windows or ``default_tz``."""
    for win in windows:
        if win.start_naive <= dt_naive <= win.end_naive:
            return win.tz
    return default_tz
