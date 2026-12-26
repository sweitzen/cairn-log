"""
cairn-log :: Geodesic, Web Mercator & Screen-Box Geometry Primitives
====================================================================

Pure mathematical helpers for WGS84 Haversine distance, imperial/metric unit
conversions, EPSG:3857 Web Mercator projection, aspect-locked viewport framing,
2D screen-space bounding-box collision checks, and ISO date token extraction.
"""

from __future__ import annotations

from datetime import date
import math
import re
from typing import Sequence

EARTH_R_M = 6371000.0
MERCATOR_R_M = 6378137.0
MAX_MERCATOR_LAT = 85.05112878
FT_PER_M = 3.280839895013123
FT_PER_MI = 5280.0
M_PER_MI = 1609.344
KG_PER_LB = 0.45359237
G_PER_LB = 453.59237
LB_PER_L_WATER = 1.0 / KG_PER_LB

DATE_TOKEN_RE = re.compile(r"(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)")
YEAR_MONTH_TOKEN_RE = re.compile(r"(20\d{2})[-_](0[1-9]|1[0-2])")


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle WGS84 Haversine distance in meters between two coordinates."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * EARTH_R_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def haversine_ft(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle WGS84 Haversine distance in international feet."""
    return haversine_m(lat1, lon1, lat2, lon2) * FT_PER_M


def m_to_ft(meters: float) -> float:
    """Convert meters to international feet."""
    return meters * FT_PER_M


def ft_to_m(feet: float) -> float:
    """Convert international feet to meters."""
    return feet / FT_PER_M


def m_to_mi(meters: float) -> float:
    """Convert meters to statute miles."""
    return meters / M_PER_MI


def format_duration(seconds: float) -> str:
    """Format elapsed seconds as compact ``'Xh YYm'`` or ``'Ym'``."""
    total_min = max(0, int(round(seconds / 60.0)))
    hrs, mins = divmod(total_min, 60)
    return f"{hrs}h {mins:02d}m" if hrs > 0 else f"{mins}m"


def format_hhmmss(seconds: float) -> str:
    """Format elapsed seconds as zero-padded ``'HH:MM:SS'``."""
    total_sec = max(0, int(round(seconds)))
    hrs, rem = divmod(total_sec, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


def extract_date_str(name: str) -> str | None:
    """Extract a valid Gregorian ISO ``YYYY-MM-DD`` date from a filename or folder token if present."""
    for match in DATE_TOKEN_RE.finditer(name):
        year, month, day = match.group(1), match.group(2), match.group(3)
        try:
            valid = date(int(year), int(month), int(day))
        except ValueError:
            continue
        return valid.isoformat()
    return None


def extract_year_month_str(name: str) -> tuple[int, int] | None:
    """Extract a valid ``(year, month)`` pair from a date or ``YYYY-MM`` / ``YYYY_MM`` slug token."""
    found_ymd = extract_date_str(name)
    if found_ymd is not None:
        parts = found_ymd.split("-")
        return int(parts[0]), int(parts[1])
    match = YEAR_MONTH_TOKEN_RE.search(name)
    if match:
        return int(match.group(1)), int(match.group(2))
    return None


def format_elevation_range_ft(
    ele_start_ft: float | None,
    ele_end_ft: float | None,
    *,
    min_delta_ft: float = 15.0,
) -> str:
    """Format an elevation span in feet, showing ``'start → end ft'`` when ``|end - start| >= min_delta_ft``."""
    if ele_start_ft is not None and ele_end_ft is not None:
        if abs(ele_end_ft - ele_start_ft) >= min_delta_ft:
            return f"{ele_start_ft:,.0f} → {ele_end_ft:,.0f} ft"
        return f"{ele_start_ft:,.0f} ft"
    if ele_start_ft is not None:
        return f"{ele_start_ft:,.0f} ft"
    if ele_end_ft is not None:
        return f"{ele_end_ft:,.0f} ft"
    return ""



def lonlat_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    """Project WGS84 ``(lon, lat)`` degrees to EPSG:3857 Web Mercator meters ``(x, y)``."""
    clamped_lat = max(-MAX_MERCATOR_LAT, min(MAX_MERCATOR_LAT, lat))
    x = MERCATOR_R_M * math.radians(lon)
    y = MERCATOR_R_M * math.log(math.tan(math.pi / 4.0 + math.radians(clamped_lat) / 2.0))
    return x, y


def mercator_to_lonlat(x: float, y: float) -> tuple[float, float]:
    """Unproject EPSG:3857 Web Mercator meters ``(x, y)`` back to WGS84 ``(lon, lat)`` degrees."""
    lon = math.degrees(x / MERCATOR_R_M)
    lat = math.degrees(2.0 * math.atan(math.exp(y / MERCATOR_R_M)) - math.pi / 2.0)
    return lon, lat


def mercator_to_px(
    mx: float,
    my: float,
    bounds: tuple[float, float, float, float],
    width_px: int,
    height_px: int,
) -> tuple[float, float]:
    """Project EPSG:3857 meters ``(mx, my)`` onto viewport pixel coordinates ``(px, py)``."""
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)
    return (mx - xmin) / span_x * width_px, (ymax - my) / span_y * height_px


def px_to_mercator(
    px: float,
    py: float,
    bounds: tuple[float, float, float, float],
    width_px: int,
    height_px: int,
) -> tuple[float, float]:
    """Unproject viewport pixel coordinates ``(px, py)`` back to EPSG:3857 meters ``(mx, my)``."""
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)
    return xmin + (px / max(1, width_px)) * span_x, ymax - (py / max(1, height_px)) * span_y


def compute_framed_mercator_bounds(
    lonlat_pts: list[tuple[float, float]],
    aspect_w_over_h: float,
    pad_frac: float,
    min_span_mi: float,
) -> tuple[float, float, float, float]:
    """Compute aspect-locked EPSG:3857 bounds ``(xmin, xmax, ymin, ymax)`` framing ``lonlat_pts``."""
    eff_aspect = max(0.2, float(aspect_w_over_h))
    if not lonlat_pts:
        cx, cy = lonlat_to_mercator(-112.14, 36.06)
        half = 1000.0
        return cx - half * eff_aspect, cx + half * eff_aspect, cy - half, cy + half

    merc_pts = [lonlat_to_mercator(lon, lat) for lon, lat in lonlat_pts]
    xs = [pt[0] for pt in merc_pts]
    ys = [pt[1] for pt in merc_pts]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)

    cx = 0.5 * (xmin + xmax)
    cy = 0.5 * (ymin + ymax)
    _, mid_lat = mercator_to_lonlat(cx, cy)
    cos_lat = max(0.2, math.cos(math.radians(mid_lat)))

    min_merc_span = (min_span_mi * M_PER_MI) / cos_lat
    span_x = max((xmax - xmin) * (1.0 + 2.0 * pad_frac), min_merc_span)
    span_y = max((ymax - ymin) * (1.0 + 2.0 * pad_frac), min_merc_span / eff_aspect)

    if span_x / span_y < eff_aspect:
        span_x = span_y * eff_aspect
    else:
        span_y = span_x / eff_aspect

    return cx - 0.5 * span_x, cx + 0.5 * span_x, cy - 0.5 * span_y, cy + 0.5 * span_y


def boxes_overlap(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
    pad: float = 3.0,
) -> bool:
    """Return ``True`` if two pixel bounding boxes ``(x0, y0, x1, y1)`` overlap within ``pad``."""
    return not (
        box_a[2] + pad <= box_b[0]
        or box_b[2] + pad <= box_a[0]
        or box_a[3] + pad <= box_b[1]
        or box_b[3] + pad <= box_a[1]
    )


def point_to_box_dist_px(px: float, py: float, box: tuple[float, float, float, float]) -> float:
    """Return Euclidean pixel distance from ``(px, py)`` to an axis-aligned ``(x0, y0, x1, y1)`` box."""
    dx = max(box[0] - px, 0.0, px - box[2])
    dy = max(box[1] - py, 0.0, py - box[3])
    return math.hypot(dx, dy)


def angular_diff_deg(angle_a: float, angle_b: float) -> float:
    """Return shortest angular separation in degrees ``[0, 180]`` between two compass bearings."""
    diff = abs((angle_a - angle_b) % 360.0)
    return 360.0 - diff if diff > 180.0 else diff


def segments_intersect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
) -> bool:
    """Return ``True`` if 2D line segments ``p1-p2`` and ``q1-q2`` strictly cross."""

    def _orientation(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        """Compute signed 2D cross-product orientation of three points."""
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    o1 = _orientation(p1, p2, q1)
    o2 = _orientation(p1, p2, q2)
    o3 = _orientation(q1, q2, p1)
    o4 = _orientation(q1, q2, p2)
    return (o1 * o2 < 0.0) and (o3 * o4 < 0.0)


def coords_in_us_3dep_bounds(latlon_pts: Sequence[tuple[float, float]]) -> bool:
    """Return ``True`` if all ``(lat, lon)`` coordinates fall inside USGS 3DEP/GNIS coverage."""
    if not latlon_pts:
        return False
    for lat, lon in latlon_pts:
        in_conus_ak = (24.0 <= lat <= 72.0) and (-170.0 <= lon <= -65.0)
        in_hi = (18.5 <= lat <= 22.5) and (-161.0 <= lon <= -154.0)
        in_pr_vi = (17.5 <= lat <= 18.7) and (-68.0 <= lon <= -64.5)
        if not (in_conus_ak or in_hi or in_pr_vi):
            return False
    return True
