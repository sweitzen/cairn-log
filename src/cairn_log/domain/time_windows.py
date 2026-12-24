"""
cairn-log :: Timezone Resolution & DST-Safe UTC Window Primitives
=================================================================

Provides IANA and fixed-offset ``tzinfo`` resolution, local calendar-day UTC
bounds, strictly monotonic 3,600,000 ms UTC hourly bin generation across 23-hour
spring-forward and 25-hour fall-back DST transitions, and travel timezone window
parsing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MINUTE_MS = 60_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000

UTC_OFFSET_RE = re.compile(r"^UTC([+-])(\d{1,2})(?::(\d{2}))?$", re.IGNORECASE)
TIME_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:-|–|to)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$",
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


def format_utc_offset(tz: tzinfo, ref_dt: datetime | None = None) -> str:
    """Format a timezone's UTC offset at ``ref_dt`` as ``'UTC+HH:MM'`` or ``'UTC-HH:MM'``."""
    probe = ref_dt or datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    if probe.tzinfo is None:
        probe = probe.replace(tzinfo=tz)
    else:
        probe = probe.astimezone(tz)
    offset = probe.utcoffset() or timedelta(0)
    total_min = int(round(offset.total_seconds() / 60.0))
    if total_min == 0:
        return "UTC"
    sign = "+" if total_min >= 0 else "-"
    hrs, mins = divmod(abs(total_min), 60)
    return f"UTC{sign}{hrs:02d}:{mins:02d}"


def resolve_timezone(tz_name: str | None, fallback_offset_hours: float = 0.0) -> tzinfo:
    """Resolve an IANA timezone name or ``'UTC±HH:MM'`` token, falling back to fixed UTC offset."""
    cleaned = (tz_name or "UTC").strip()
    if not cleaned or cleaned.upper() in ("UTC", "Z", "ETC/UTC"):
        return timezone.utc

    match = UTC_OFFSET_RE.match(cleaned)
    if match:
        sign = 1 if match.group(1) == "+" else -1
        hrs = int(match.group(2))
        mins = int(match.group(3) or "0")
        total_min = sign * (hrs * 60 + mins)
        if total_min == 0:
            return timezone.utc
        return timezone(timedelta(minutes=total_min), name=f"UTC{match.group(1)}{hrs:02d}:{mins:02d}")

    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return timezone(timedelta(hours=float(fallback_offset_hours)))


def local_day_bounds_utc(date_str: str, local_tz: tzinfo) -> tuple[datetime, datetime]:
    """Return exact ``(start_utc, end_utc)`` spanning local midnight-to-midnight of ``date_str``.

    Automatically spans 23 hours on DST spring-forward days, 24 hours on standard
    days, and 25 hours on DST fall-back days.
    """
    base = datetime.strptime(date_str, "%Y-%m-%d")
    next_day = base + timedelta(days=1)
    start_local = base.replace(tzinfo=local_tz, fold=0)
    end_local = next_day.replace(tzinfo=local_tz, fold=0)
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
    """Parse ``'HH:MM'`` or ``'HH:MM:SS'`` on ``date_str`` in ``local_tz`` and return aware local datetime."""
    cleaned = hhmm.strip()
    parts = cleaned.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Expected HH:MM or HH:MM:SS time token, got {hhmm!r}.")
    hour = int(parts[0])
    minute = int(parts[1])
    second = int(parts[2]) if len(parts) == 3 else 0
    base = datetime.strptime(date_str, "%Y-%m-%d")
    if hour == 24 and minute == 0 and second == 0:
        return (base + timedelta(days=1)).replace(tzinfo=local_tz) - timedelta(seconds=1)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"Out-of-range time token {hhmm!r} on {date_str}.")
    return base.replace(hour=hour, minute=minute, second=second, tzinfo=local_tz)


def parse_local_time_window(
    spec: str,
    date_str: str,
    local_tz: tzinfo,
) -> tuple[datetime, datetime]:
    """Parse a local time window like ``'08:30-16:30'`` on ``date_str`` into ``(start_utc, end_utc)``."""
    match = TIME_WINDOW_RE.match(spec or "")
    if not match:
        raise ValueError(
            f"Invalid --time-window value '{spec}'. Expected 'HH:MM-HH:MM' (e.g., '08:30-16:30')."
        )
    h1, m1, s1, h2, m2, s2 = (int(x) if x is not None else 0 for x in match.groups())
    base_day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=local_tz)

    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= s1 <= 59):
        raise ValueError(f"Invalid start time in --time-window '{spec}'.")
    t0_loc = base_day.replace(hour=h1, minute=m1, second=s1)

    if h2 == 24 and m2 == 0 and s2 == 0:
        t1_loc = base_day + timedelta(days=1) - timedelta(seconds=1)
    elif 0 <= h2 <= 23 and 0 <= m2 <= 59 and 0 <= s2 <= 59:
        t1_loc = base_day.replace(hour=h2, minute=m2, second=s2)
    else:
        raise ValueError(f"Invalid end time in --time-window '{spec}'.")

    if t1_loc <= t0_loc:
        raise ValueError(f"--time-window end must be after start: '{spec}'.")
    return t0_loc.astimezone(timezone.utc), t1_loc.astimezone(timezone.utc)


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


def parse_tz_window_spec(spec: str) -> TravelTzWindow:
    """Parse ``'START..END=TIMEZONE'`` CLI/config spec into a ``TravelTzWindow``."""
    if "=" not in spec or ".." not in spec:
        raise ValueError(
            f"Invalid timezone window {spec!r}; expected 'YYYY-MM-DD[ HH:MM]..YYYY-MM-DD[ HH:MM]=IANA_TZ'."
        )
    span_part, tz_part = spec.rsplit("=", 1)
    start_raw, end_raw = span_part.split("..", 1)
    tz_name = tz_part.strip()
    if not tz_name:
        raise ValueError(f"Missing timezone name in window spec {spec!r}.")
    # Strictly validate IANA or UTC±HH:MM without silently falling back to UTC on typos
    if tz_name.upper() not in ("UTC", "Z", "ETC/UTC") and not UTC_OFFSET_RE.match(tz_name):
        try:
            tz_obj: tzinfo = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(f"Unknown IANA timezone {tz_name!r} in window spec {spec!r}.") from exc
    else:
        tz_obj = resolve_timezone(tz_name)
    start_naive = parse_window_bound(start_raw, is_end=False)
    end_naive = parse_window_bound(end_raw, is_end=True)
    if end_naive < start_naive:
        raise ValueError(f"Timezone window end precedes start in {spec!r}.")
    return TravelTzWindow(
        start_naive=start_naive,
        end_naive=end_naive,
        tz=tz_obj,
        tz_name=tz_name,
        snappable=False,
    )
