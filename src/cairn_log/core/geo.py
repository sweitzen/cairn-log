"""
cairn-log :: Shared Geospatial, Unit Conversion & Formatting Primitives
=======================================================================

Single source of truth for Haversine distances, Web Mercator (EPSG:3857)
projections, framed map bounds, date parsing, and duration formatting.
"""

from __future__ import annotations

import math
import re
from datetime import datetime

EARTH_RADIUS_M = 6_371_000.0
EARTH_MERCATOR_RADIUS_M = 6_378_137.0
INITIAL_RES_M_PER_PX = 2.0 * math.pi * EARTH_MERCATOR_RADIUS_M / 256.0
FT_PER_M = 3.280839895013123
FT_PER_MI = 5280.0
M_PER_MI = 1609.344


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle 2D distance in meters between two WGS84 coordinates."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def m_to_ft(meters: float) -> float:
    """Convert meters to feet."""
    return meters * FT_PER_M


def m_to_mi(meters: float) -> float:
    """Convert meters to statute miles."""
    return meters / M_PER_MI


def format_duration(seconds: float) -> str:
    """Format a duration in seconds as a compact label such as ``'1h 38m'`` or ``'27m'``."""
    total_min = int(round(max(0.0, seconds) / 60.0))
    hours, mins = divmod(total_min, 60)
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


def format_hhmmss(seconds: float) -> str:
    """Format a non-negative duration in seconds as ``HH:MM:SS``."""
    total_sec = int(round(max(0.0, seconds)))
    hours, rem = divmod(total_sec, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def extract_date_str(name: str) -> str | None:
    """Extract a validated ``YYYY-MM-DD`` calendar date from a filename or folder name."""
    m = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})", name)
    if not m:
        return None
    y, mo, d = m.groups()
    try:
        datetime(int(y), int(mo), int(d))
        return f"{y}-{mo}-{d}"
    except ValueError:
        return None


def lonlat_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    """Project WGS84 ``(lon, lat)`` in degrees to Web Mercator ``(x, y)`` meters."""
    clamped_lat = max(-85.05112878, min(85.05112878, lat))
    x = math.radians(lon) * EARTH_MERCATOR_RADIUS_M
    y = math.log(math.tan(math.pi / 4.0 + math.radians(clamped_lat) / 2.0)) * EARTH_MERCATOR_RADIUS_M
    return x, y


def mercator_to_lonlat(x: float, y: float) -> tuple[float, float]:
    """Convert Web Mercator ``(x, y)`` meters back to WGS84 ``(lon, lat)`` degrees."""
    lon = math.degrees(x / EARTH_MERCATOR_RADIUS_M)
    lat = math.degrees(2.0 * math.atan(math.exp(y / EARTH_MERCATOR_RADIUS_M)) - math.pi / 2.0)
    return lon, lat


def compute_framed_mercator_bounds(
    points_lonlat: list[tuple[float, float]],
    aspect_w_over_h: float,
    pad_frac: float = 0.18,
    min_span_mi: float = 0.35,
) -> tuple[float, float, float, float]:
    """Compute padded Web Mercator bounds ``(xmin, xmax, ymin, ymax)`` matching ``aspect_w_over_h``."""
    if not points_lonlat:
        raise ValueError("Cannot compute map bounds from an empty coordinate list.")

    xs, ys = zip(*(lonlat_to_mercator(lon, lat) for lon, lat in points_lonlat))
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)

    cx = 0.5 * (xmin + xmax)
    cy = 0.5 * (ymin + ymax)
    _, mid_lat = mercator_to_lonlat(cx, cy)
    merc_scale = 1.0 / max(0.2, math.cos(math.radians(mid_lat)))

    min_span_m = min_span_mi * M_PER_MI * merc_scale
    span_x = max((xmax - xmin) * (1.0 + 2.0 * pad_frac), min_span_m)
    span_y = max((ymax - ymin) * (1.0 + 2.0 * pad_frac), min_span_m / max(0.5, aspect_w_over_h))

    if span_x / span_y < aspect_w_over_h:
        span_x = span_y * aspect_w_over_h
    else:
        span_y = span_x / aspect_w_over_h

    return (
        cx - span_x / 2.0,
        cx + span_x / 2.0,
        cy - span_y / 2.0,
        cy + span_y / 2.0,
    )
