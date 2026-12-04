"""
cairn-log :: Story-Unit Exporter, Contact Sheet Renderer & Manifest Generator
=============================================================================

Purpose
-------
Converts daily trail photo/video folders and matching OnX Backcountry GPX tracks
into Facebook-ready "story units" (<= 24 items per subfolder), plus a day-level
review bundle containing numbered contact sheets and a rich Markdown manifest
designed for visual analysis and narrative drafting with an LLM.

This module is strictly non-destructive: original files in ``data/photos/`` are
never moved, renamed, or modified. All exported folders and review artifacts are
written under ``output/``.

Directory Layout
----------------
Expected inputs::

    cairn-log/
    ├── data/
    │   ├── gpx/
    │   │   └── onx-YYYYMMDD-*.gpx          # One (or more) GPX tracks per trip day
    │   └── photos/
    │       ├── 2026-11-22/                 # Daily media folders (photos + .mp4 videos)
    │       └── ...
    └── export_units.py

Generated outputs (per exported day)::

    output/
    └── 2026-11-22/
        ├── _review/                        # Day-level bundle for easy drag-and-drop
        │   ├── manifest.md                 # Full trail telemetry & numbered item tables
        │   ├── Day01_01_contact_sheet.jpg  # Numbered thumbnail grid matching manifest #01..#NN
        │   ├── Day01_02_contact_sheet.jpg
        │   └── Day01_03_contact_sheet.jpg
        ├── Day01_01/                       # Story unit 1 (copied photos & .mp4 videos)
        ├── Day01_02/                       # Story unit 2
        └── Day01_03/                       # Story unit 3

Pipeline Stages
---------------
1. **GPX Loading & Elevation Smoothing:**
   Parses every ``.gpx`` file in ``data/gpx/``, computes cumulative Haversine
   trail mileage, and calculates cumulative climb/descent using a rolling-average
   smoother plus a hysteresis deadband (12 ft) to suppress GPS elevation chatter.
2. **Global Media Ingestion & MST Re-Bucketing:**
   Scans all daily folders under ``data/photos/`` together (including photos,
   ``*_GPS Status.jpg`` screenshots, and ``.mp4`` videos). Every item is assigned
   to its true Arizona local date (MST, UTC-7; Arizona does not observe DST),
   which automatically fixes UTC midnight rollover where late-night camp photos
   (e.g., 23:12–23:38 MST) landed in the next day's folder.
3. **GPX Interpolation & Phase Tagging:**
   Each media item is matched by timestamp to its day's GPX track and tagged as:
   - ``PRE``  : captured before GPX recording started (anchored to mile 0.00)
   - ``TRAIL``: linearly interpolated along the GPX track
   - ``POST`` : captured after GPX recording ended (anchored to track end)
   For off-site ``PRE``/``POST`` units (e.g., post-hike drive or dinner >= 1 mi
   from the trailhead), actual EXIF GPS coordinates are preserved and flagged.
4. **Globally Optimal Story-Unit Partitioning (Dynamic Programming):**
   Partitions each day's chronological timeline into story units of <= 24 items
   (photos + videos combined). Dynamic programming minimizes unnecessary
   fragmentation while rewarding splits at large time gaps, trail/GPS distance
   jumps, and ``PRE``/``TRAIL``/``POST`` transitions. A large-gap override
   (>= 90 min or >= 5 mi) permits smaller standalone units (3–5 items) so distinct
   dawn or late-night photo sets are not glued onto adjacent hike/sunset units.
5. **Export, Contact Sheets & Manifest:**
   Copies each unit's raw files into ``output/<date>/DayXX_YY/`` using
   ``shutil.copy2`` (preserving timestamps), renders an EXIF-oriented,
   aspect-preserving contact sheet (with placeholder tiles for ``.mp4`` videos),
   and writes a day-level ``manifest.md`` into ``output/<date>/_review/``.

Dependencies
------------
Install in your PyCharm virtual environment::

    pip install gpxpy pillow pillow-heif

(``pillow-heif`` is optional and only required if your folders contain ``.heic``
images.)

Usage Examples
--------------
Run directly in PyCharm (uses ``DEFAULT_DAYS`` configured below, set to Day 1)::

    python export_units.py

Export a specific day by 1-based trip day number or ISO date::

    python export_units.py --day 1
    python export_units.py --day 2026-11-22
    python export_units.py --day 1 2 3

Export all 8 days::

    python export_units.py --all

Preview splits without writing any files::

    python export_units.py --all --dry-run

Regenerate contact sheets and ``manifest.md`` only (skip copying raw media)::

    python export_units.py --day 1 --no-copy
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import shutil
import struct
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gpxpy
from PIL import ExifTags, Image, ImageDraw, ImageFont, ImageOps

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_ENABLED = True
except ImportError:
    HEIF_ENABLED = False


# =============================================================================
# Configuration Constants
# =============================================================================

# Input / output directory paths (relative to the cairn-log project root)
GPX_DIR = Path("data/gpx")
PHOTOS_ROOT = Path("data/photos")
OUTPUT_ROOT = Path("output")

# Day-level folder inside output/<YYYY-MM-DD>/ that collects manifest.md and
# all contact sheets together for easy drag-and-drop. Set to "" to place them
# directly in output/<YYYY-MM-DD>/ alongside the DayXX_YY unit folders.
REVIEW_SUBDIR = "_review"

# Optional CSV of named route waypoints (columns: Latitude, Longitude,
# Waypoint_Name). If present, nearest landmark distances are added to manifest.md.
OPTIONAL_WAYPOINTS_CSV = Path("data/waypoints.csv")

# Default target when running `python export_units.py` with no CLI arguments
# (convenient when pressing the green Run button in PyCharm).
# Use ["1"] to test Day 1 first, or None to export all days by default.
DEFAULT_DAYS: list[str] | None = ["1"]

# Arizona does not observe Daylight Saving Time (year-round MST = UTC-7).
AZ_TZ = timezone(timedelta(hours=-7))

# Supported media file extensions
IMAGE_EXTS = {".jpg", ".jpeg", ".heic", ".heif", ".tif", ".tiff", ".webp", ".png"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v"}

# --- DP Story-Unit Partitioning Parameters (validated on all 8 days -> 80 units) ---
MAX_ITEMS_PER_UNIT = 24       # Hard cap per subfolder (photos + videos)
MIN_UNIT_SIZE = 6             # Standard minimum unit size
LARGE_GAP_MIN_UNIT_SIZE = 3   # Smaller floor allowed when isolated by a large gap
LARGE_GAP_MIN = 90.0          # Time gap (minutes) triggering the large-gap override
LARGE_GAP_MI = 5.0            # Off-track GPS jump (miles) triggering the override

UNIT_BASE_COST = 10.5         # Penalty per unit opened (prevents over-fragmentation)
PHASE_CHANGE_BONUS = 6.0      # Reward for splitting on PRE->TRAIL or TRAIL->POST
LARGE_GAP_BONUS = 14.0        # Reward for splitting across a >=90m or >=5mi gap

# --- Elevation Smoothing Parameters ---
ELE_SMOOTH_WINDOW = 5         # Rolling-average point window before gain/loss sum
ELE_DEADBAND_FT = 12.0        # Hysteresis deadband (ft) to reject GPS jitter
OFF_SITE_THRESHOLD_MI = 1.0   # Flag PRE/POST units >= 1 mi from trailhead/camp

# --- Contact Sheet Rendering Parameters ---
SHEET_COLS = 4                # 4 columns x up to 6 rows = 24 crisp tiles
CELL_IMG_W = 560              # Inner thumbnail width (px)
CELL_IMG_H = 420              # Inner thumbnail height (px) (4:3 frame)
CELL_CAPTION_H = 38           # Caption bar height below each thumbnail (px)
CELL_PAD = 14                 # Padding around/between cells (px)
HEADER_H = 88                 # Top summary banner height (px)
JPEG_QUALITY = 88             # Balance between crisp readability and upload size

# Contact sheet color palette (dark neutral background prevents glare on photos)
COLOR_BG = (22, 24, 28)
COLOR_HEADER_BG = (34, 38, 46)
COLOR_CELL_BG = (32, 35, 42)
COLOR_CELL_BORDER = (62, 68, 80)
COLOR_VIDEO_BG = (36, 48, 66)
COLOR_TEXT_PRIMARY = (242, 244, 248)
COLOR_TEXT_MUTED = (182, 190, 204)
COLOR_ACCENT = (110, 195, 255)


# =============================================================================
# Geospatial & Unit Conversion Helpers
# =============================================================================

def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in meters between two WGS84 coordinates."""
    earth_radius_m = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    )
    return 2.0 * earth_radius_m * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def m_to_ft(meters: float) -> float:
    """Convert meters to feet."""
    return meters * 3.28084


def m_to_mi(meters: float) -> float:
    """Convert meters to statute miles."""
    return meters / 1609.344


def format_duration(seconds: float) -> str:
    """Format a duration in seconds as a compact string like '1h 38m' or '27m'."""
    total_min = int(round(max(0.0, seconds) / 60.0))
    hours, mins = divmod(total_min, 60)
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


def pretty_route_title(gpx_filename: str) -> str:
    """Derive a readable route title from an OnX GPX filename.

    Example:
        'onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx'
        -> 'Hermit Rest TH to Santa Maria Spring'
    """
    stem = Path(gpx_filename).stem
    # Strip leading 'onx-YYYYMMDD-' or 'YYYYMMDD-' prefix if present
    cleaned = re.sub(r"^(?:onx[-_])?20\d{2}[-_]?\d{2}[-_]?\d{2}[-_]?", "", stem, flags=re.I)
    words = [w for w in re.split(r"[-_]+", cleaned) if w]
    if not words:
        return stem
    title_words = []
    for w in words:
        lw = w.lower()
        if lw == "th":
            title_words.append("TH")
        elif lw == "to":
            title_words.append("to")
        else:
            title_words.append(w.capitalize())
    return " ".join(title_words)


# =============================================================================
# GPX Loading, Smoothing & Waypoint Lookup
# =============================================================================

def load_gpx_file(gpx_path: Path) -> dict:
    """Parse a GPX file into sorted trackpoints with cumulative distance and climb/loss.

    Elevation smoothing uses a centered rolling average (``ELE_SMOOTH_WINDOW``)
    followed by a hysteresis deadband (``ELE_DEADBAND_FT``) so minor barometric
    or GPS altitude bounce does not inflate cumulative climb/descent totals.

    Args:
        gpx_path: Path to the ``.gpx`` file.

    Returns:
        Dictionary containing trackpoints, timestamps, embedded GPX waypoints,
        and summary metrics (distance, start/end elevation, smoothed gain/loss).
    """
    with gpx_path.open("r", encoding="utf-8", errors="replace") as f:
        gpx = gpxpy.parse(f)

    # Collect any named waypoints embedded directly in the GPX file
    gpx_waypoints = []
    for wpt in gpx.waypoints:
        if wpt.name:
            gpx_waypoints.append(
                {
                    "name": wpt.name.strip(),
                    "lat": wpt.latitude,
                    "lon": wpt.longitude,
                    "ele_ft": m_to_ft(wpt.elevation) if wpt.elevation is not None else None,
                }
            )

    # Collect all timestamped trackpoints across tracks/segments
    pts = []
    for track in gpx.tracks:
        for seg in track.segments:
            for pt in seg.points:
                if pt.time is None:
                    continue
                dt_utc = (
                    pt.time.astimezone(timezone.utc)
                    if pt.time.tzinfo
                    else pt.time.replace(tzinfo=timezone.utc)
                )
                pts.append(
                    {
                        "time_utc": dt_utc,
                        "ts": dt_utc.timestamp(),
                        "lat": pt.latitude,
                        "lon": pt.longitude,
                        "ele_ft": m_to_ft(pt.elevation) if pt.elevation is not None else None,
                    }
                )

    pts.sort(key=lambda p: p["ts"])

    # Step 1: Accumulate 2D Haversine trail distance in miles
    cum_m = 0.0
    for i, pt in enumerate(pts):
        if i > 0:
            prev = pts[i - 1]
            cum_m += haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
        pt["cum_mi"] = m_to_mi(cum_m)

    # Step 2: Centered rolling average over raw elevations to damp spikes
    raw_eles = [p["ele_ft"] for p in pts]
    half = ELE_SMOOTH_WINDOW // 2
    smooth_eles: list[float | None] = []
    for i in range(len(pts)):
        lo = max(0, i - half)
        hi = min(len(pts), i + half + 1)
        vals = [e for e in raw_eles[lo:hi] if e is not None]
        smooth_eles.append(sum(vals) / len(vals) if vals else None)

    # Step 3: Hysteresis deadband integration for realistic climb & descent
    cum_gain = 0.0
    cum_loss = 0.0
    anchor = next((e for e in smooth_eles if e is not None), None)
    for pt, s_ele in zip(pts, smooth_eles):
        if s_ele is not None and anchor is not None:
            diff = s_ele - anchor
            if diff >= ELE_DEADBAND_FT:
                cum_gain += diff
                anchor = s_ele
            elif diff <= -ELE_DEADBAND_FT:
                cum_loss += -diff
                anchor = s_ele
        pt["cum_gain_ft"] = cum_gain
        pt["cum_loss_ft"] = cum_loss

    dates_mst = sorted({p["time_utc"].astimezone(AZ_TZ).strftime("%Y-%m-%d") for p in pts})
    start_ele = next((p["ele_ft"] for p in pts if p["ele_ft"] is not None), None)
    end_ele = next((p["ele_ft"] for p in reversed(pts) if p["ele_ft"] is not None), None)
    all_eles = [p["ele_ft"] for p in pts if p["ele_ft"] is not None]

    return {
        "path": gpx_path,
        "name": gpx_path.name,
        "route_title": pretty_route_title(gpx_path.name),
        "points": pts,
        "ts": [p["ts"] for p in pts],
        "waypoints": gpx_waypoints,
        "date_mst": dates_mst[0] if dates_mst else None,
        "total_mi": pts[-1]["cum_mi"] if pts else 0.0,
        "start_ele_ft": start_ele,
        "end_ele_ft": end_ele,
        "min_ele_ft": min(all_eles) if all_eles else None,
        "max_ele_ft": max(all_eles) if all_eles else None,
        "total_gain_ft": cum_gain,
        "total_loss_ft": cum_loss,
        "start_mst": pts[0]["time_utc"].astimezone(AZ_TZ) if pts else None,
        "end_mst": pts[-1]["time_utc"].astimezone(AZ_TZ) if pts else None,
    }


def load_optional_waypoints(csv_path: Path) -> list[dict]:
    """Load optional named waypoints from a CSV file if it exists.

    Expects columns ``Latitude``, ``Longitude``, and ``Waypoint_Name`` (or ``Name``).
    Returns an empty list if the file is not present.
    """
    if not csv_path.exists():
        return []

    waypoints = []
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                lat = float(row.get("Latitude") or row.get("lat") or "")
                lon = float(row.get("Longitude") or row.get("lon") or "")
                name = (row.get("Waypoint_Name") or row.get("Name") or "").strip()
                if name:
                    waypoints.append({"name": name, "lat": lat, "lon": lon})
            except ValueError:
                continue
    return waypoints


def nearest_waypoint(lat: float | None, lon: float | None, waypoints: list[dict]) -> tuple[str, float] | None:
    """Return ``(waypoint_name, distance_mi)`` for the closest named waypoint, if any."""
    if lat is None or lon is None or not waypoints:
        return None
    best_name = None
    best_m = float("inf")
    for w in waypoints:
        d = haversine_m(lat, lon, w["lat"], w["lon"])
        if d < best_m:
            best_m = d
            best_name = w["name"]
    return (best_name, m_to_mi(best_m)) if best_name else None


def interpolate_gpx(gpx: dict, target_ts: float) -> dict:
    """Interpolate trail position, mileage, elevation, and climb/loss at ``target_ts``.

    Items before the track starts are tagged ``PRE`` and anchored to track start
    (mile 0.00); items after the track ends are tagged ``POST`` and anchored to
    track end (final trail mileage). Items inside the track window are linearly
    interpolated between the two bracketing trackpoints.
    """
    pts = gpx["points"]
    ts_list = gpx["ts"]

    if target_ts <= ts_list[0]:
        p = pts[0]
        return {
            "phase": "PRE" if target_ts < ts_list[0] else "TRAIL",
            "lat": p["lat"],
            "lon": p["lon"],
            "ele_ft": p["ele_ft"],
            "cum_mi": 0.0,
            "cum_gain_ft": 0.0,
            "cum_loss_ft": 0.0,
        }
    if target_ts >= ts_list[-1]:
        p = pts[-1]
        return {
            "phase": "POST" if target_ts > ts_list[-1] else "TRAIL",
            "lat": p["lat"],
            "lon": p["lon"],
            "ele_ft": p["ele_ft"],
            "cum_mi": p["cum_mi"],
            "cum_gain_ft": p["cum_gain_ft"],
            "cum_loss_ft": p["cum_loss_ft"],
        }

    # Binary search locates the exact trackpoint interval bracketing target_ts
    idx = bisect_left(ts_list, target_ts)
    p1, p2 = pts[idx - 1], pts[idx]
    span = p2["ts"] - p1["ts"]
    frac = (target_ts - p1["ts"]) / span if span > 0 else 0.0

    ele = None
    if p1["ele_ft"] is not None and p2["ele_ft"] is not None:
        ele = p1["ele_ft"] + frac * (p2["ele_ft"] - p1["ele_ft"])

    return {
        "phase": "TRAIL",
        "lat": p1["lat"] + frac * (p2["lat"] - p1["lat"]),
        "lon": p1["lon"] + frac * (p2["lon"] - p1["lon"]),
        "ele_ft": ele,
        "cum_mi": p1["cum_mi"] + frac * (p2["cum_mi"] - p1["cum_mi"]),
        "cum_gain_ft": p1["cum_gain_ft"] + frac * (p2["cum_gain_ft"] - p1["cum_gain_ft"]),
        "cum_loss_ft": p1["cum_loss_ft"] + frac * (p2["cum_loss_ft"] - p1["cum_loss_ft"]),
    }


# =============================================================================
# Media Metadata Extraction (Photos + MP4 Videos)
# =============================================================================

def safe_float(val) -> float | None:
    """Safely coerce an EXIF IFDRational or numeric value to float."""
    try:
        return float(val)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def dms_to_decimal(dms, ref: str | None) -> float | None:
    """Convert EXIF degrees/minutes/seconds tuple + hemisphere ref to decimal degrees."""
    if not dms or len(dms) != 3:
        return None
    d, m, s = (safe_float(x) for x in dms)
    if None in (d, m, s):
        return None
    dec = d + m / 60.0 + s / 3600.0
    return -dec if ref in ("S", "W") else dec


def parse_tz_offset(offset_str: str | None) -> timezone | None:
    """Parse EXIF timezone offset strings such as '-07:00' into a datetime.timezone."""
    if not offset_str or not isinstance(offset_str, str):
        return None
    s = offset_str.strip()
    if len(s) >= 6 and s[0] in ("+", "-") and s[3] == ":":
        try:
            sign = 1 if s[0] == "+" else -1
            return timezone(timedelta(minutes=sign * (int(s[1:3]) * 60 + int(s[4:6]))))
        except ValueError:
            return None
    return None


def parse_filename_time_utc(filename: str) -> datetime | None:
    """Parse Samsung-style local timestamps (YYYYMMDD_HHMMSS) assuming MST (UTC-7)."""
    m = re.search(r"(20\d{2})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})", filename)
    if not m:
        return None
    y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
    try:
        return datetime(y, mo, d, hh, mm, ss, tzinfo=AZ_TZ).astimezone(timezone.utc)
    except ValueError:
        return None


def parse_mp4_mvhd_utc(path: Path) -> datetime | None:
    """Pure-Python fallback that reads MP4/MOV creation time from the moov/mvhd atom."""
    mp4_epoch = datetime(1904, 1, 1, tzinfo=timezone.utc)
    try:
        with path.open("rb") as f:
            file_size = path.stat().st_size

            def read_boxes(start: int, end: int) -> datetime | None:
                pos = start
                while pos + 8 <= end:
                    f.seek(pos)
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        break
                    size, box_type = struct.unpack(">I4s", hdr)
                    hdr_len = 8
                    if size == 1:
                        # 64-bit extended box size
                        ext = f.read(8)
                        if len(ext) < 8:
                            break
                        size = struct.unpack(">Q", ext)[0]
                        hdr_len = 16
                    elif size == 0:
                        size = end - pos
                    if size < hdr_len or pos + size > end:
                        break

                    body_start = pos + hdr_len
                    body_end = pos + size
                    if box_type == b"moov":
                        found = read_boxes(body_start, body_end)
                        if found:
                            return found
                    elif box_type == b"mvhd":
                        f.seek(body_start)
                        ver_bytes = f.read(4)
                        if len(ver_bytes) == 4:
                            ver = ver_bytes[0]
                            if ver == 0:
                                raw = f.read(4)
                                secs = struct.unpack(">I", raw)[0] if len(raw) == 4 else 0
                            else:
                                raw = f.read(8)
                                secs = struct.unpack(">Q", raw)[0] if len(raw) == 8 else 0
                            if secs > 0:
                                return mp4_epoch + timedelta(seconds=secs)
                    pos = body_end
                return None

            return read_boxes(0, file_size)
    except Exception:
        return None


def extract_media_item(path: Path, source_folder: str) -> dict | None:
    """Extract capture timestamp and optional EXIF GPS from a photo or video file.

    Photos (including ``*_GPS Status.jpg`` screenshots) read EXIF
    ``DateTimeOriginal`` + ``OffsetTimeOriginal`` first, falling back to filename
    timestamps. Videos prefer Samsung's local ``YYYYMMDD_HHMMSS`` filename, then
    the MP4 ``mvhd`` creation atom, then filesystem ``mtime``.

    Returns:
        Media metadata dict, or ``None`` if the file extension is unsupported.
    """
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        kind = "photo"
    elif ext in VIDEO_EXTS:
        kind = "video"
    else:
        return None

    item = {
        "path": path,
        "filename": path.name,
        "source_folder": source_folder,
        "kind": kind,
        "is_gps_status": "gps status" in path.name.lower(),
        "time_utc": None,
        "time_source": None,
        "exif_lat": None,
        "exif_lon": None,
        "exif_ele_ft": None,
    }

    if kind == "photo":
        try:
            with Image.open(path) as img:
                exif = img.getexif()
                if exif:
                    exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
                    dt_str = (
                        exif_ifd.get(36867)      # DateTimeOriginal
                        or exif_ifd.get(36868)   # DateTimeDigitized
                        or exif.get(306)         # DateTime
                    )
                    offset_str = (
                        exif_ifd.get(36881)      # OffsetTimeOriginal
                        or exif_ifd.get(36882)   # OffsetTimeDigitized
                        or exif_ifd.get(36880)   # OffsetTime
                    )
                    if dt_str:
                        naive = datetime.strptime(str(dt_str).strip(), "%Y:%m:%d %H:%M:%S")
                        tz = parse_tz_offset(offset_str) or AZ_TZ
                        item["time_utc"] = naive.replace(tzinfo=tz).astimezone(timezone.utc)
                        item["time_source"] = "EXIF"

                    gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
                    if gps_ifd:
                        lat = dms_to_decimal(gps_ifd.get(2), gps_ifd.get(1))
                        lon = dms_to_decimal(gps_ifd.get(4), gps_ifd.get(3))
                        if lat is not None and lon is not None and (lat != 0.0 or lon != 0.0):
                            item["exif_lat"] = lat
                            item["exif_lon"] = lon
                        alt = safe_float(gps_ifd.get(6))
                        if alt is not None:
                            if gps_ifd.get(5, 0) in (1, b"\x01"):
                                alt = -alt
                            item["exif_ele_ft"] = m_to_ft(alt)
        except Exception:
            pass

        if item["time_utc"] is None:
            fn_t = parse_filename_time_utc(path.name)
            if fn_t:
                item["time_utc"] = fn_t
                item["time_source"] = "filename"
    else:
        fn_t = parse_filename_time_utc(path.name)
        if fn_t:
            item["time_utc"] = fn_t
            item["time_source"] = "filename"
        else:
            mvhd_t = parse_mp4_mvhd_utc(path)
            if mvhd_t:
                item["time_utc"] = mvhd_t
                item["time_source"] = "mp4_mvhd"
            else:
                item["time_utc"] = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                item["time_source"] = "mtime"

    return item


# =============================================================================
# DP Story-Unit Partitioning Engine
# =============================================================================

def gap_metrics(a: dict, b: dict) -> dict:
    """Score the narrative boundary strength between consecutive items ``a`` and ``b``.

    Combines elapsed time, trail distance (or EXIF GPS displacement when off-track),
    phase transitions (``PRE``/``TRAIL``/``POST``), and a large-gap flag
    (>= 90 min or >= 5 mi).
    """
    dt_min = max(0.0, (b["ts"] - a["ts"]) / 60.0)
    phase_change = a["phase"] != b["phase"]

    if a["phase"] == "TRAIL" and b["phase"] == "TRAIL":
        dist_mi = abs(b["cum_mi"] - a["cum_mi"])
        dist_src = "trail"
    else:
        lat1 = a["exif_lat"] if a["exif_lat"] is not None else a["lat"]
        lon1 = a["exif_lon"] if a["exif_lon"] is not None else a["lon"]
        lat2 = b["exif_lat"] if b["exif_lat"] is not None else b["lat"]
        lon2 = b["exif_lon"] if b["exif_lon"] is not None else b["lon"]
        if None not in (lat1, lon1, lat2, lon2):
            dist_mi = m_to_mi(haversine_m(lat1, lon1, lat2, lon2))
            dist_src = "gps"
        else:
            dist_mi = 0.0
            dist_src = "none"

    is_large_gap = (dt_min >= LARGE_GAP_MIN) or (dist_mi >= LARGE_GAP_MI)

    time_score = math.log1p(dt_min) * 1.4
    dist_score = min(dist_mi, 1.5) * 4.0
    phase_bonus = PHASE_CHANGE_BONUS if phase_change else 0.0
    large_bonus = LARGE_GAP_BONUS if is_large_gap else 0.0
    cut_reward = time_score + dist_score + phase_bonus + large_bonus

    return {
        "dt_min": dt_min,
        "dist_mi": dist_mi,
        "dist_src": dist_src,
        "phase_change": phase_change,
        "phase_label": f"{a['phase']}->{b['phase']}" if phase_change else a["phase"],
        "is_large_gap": is_large_gap,
        "cut_reward": cut_reward,
    }


def unit_size_penalty(length: int, isolated_by_large_gap: bool) -> float:
    """Return the DP cost penalty for a candidate story unit of ``length`` items.

    Sizes 12–24 sit in the preferred sweet spot; sizes 6–11 incur a gentle
    penalty; sizes 3–5 are permitted ONLY when bounded on both sides by a large
    gap (or day boundary) so distinct dawn/night photo sets remain intact.
    """
    if length >= 12:
        return 0.08 * (MAX_ITEMS_PER_UNIT - length)
    if length >= MIN_UNIT_SIZE:
        return 0.96 + 0.65 * (12 - length)
    if isolated_by_large_gap:
        return 4.5 + 1.0 * (MIN_UNIT_SIZE - length)
    return 1e6


def partition_story_units_dp(items: list[dict]) -> list[tuple[list[dict], dict | None]]:
    """Globally partition chronological day items into optimal <=24-item story units.

    Uses O(N * MAX_ITEMS_PER_UNIT) dynamic programming where ``dp[end]`` stores
    the minimum cumulative cost to partition ``items[0:end]``.

    Returns:
        List of ``(unit_items, incoming_gap)`` tuples in chronological order,
        where ``incoming_gap`` is ``None`` for the first unit of the day.
    """
    n = len(items)
    if n == 0:
        return []
    if n < MIN_UNIT_SIZE:
        return [(items, None)]

    # Precompute boundary metrics between every adjacent pair (items[i-1], items[i])
    gaps: list[dict | None] = [None] * n
    for i in range(1, n):
        gaps[i] = gap_metrics(items[i - 1], items[i])

    inf = float("inf")
    dp = [inf] * (n + 1)
    prev_cut = [-1] * (n + 1)
    dp[0] = 0.0

    for end in range(1, n + 1):
        start_lo = max(0, end - MAX_ITEMS_PER_UNIT)
        for start in range(start_lo, end):
            if dp[start] == inf:
                continue
            length = end - start

            # Large-gap isolation allows small standalone groups (e.g., 3 night shots)
            left_large = (start == 0) or gaps[start]["is_large_gap"]
            right_large = (end == n) or gaps[end]["is_large_gap"]
            isolated = left_large and right_large

            if length < MIN_UNIT_SIZE:
                if not (isolated and length >= LARGE_GAP_MIN_UNIT_SIZE):
                    continue

            cut_reward = gaps[start]["cut_reward"] if start > 0 else 0.0
            seg_cost = UNIT_BASE_COST + unit_size_penalty(length, isolated) - cut_reward
            total_cost = dp[start] + seg_cost

            if total_cost < dp[end]:
                dp[end] = total_cost
                prev_cut[end] = start

    # Backtrack through prev_cut to recover the optimal unit boundaries
    bounds = []
    cur = n
    while cur > 0:
        st = prev_cut[cur]
        bounds.append((st, cur))
        cur = st
    bounds.reverse()

    return [(items[st:en], gaps[st] if st > 0 else None) for st, en in bounds]


def format_gap_reason(gap: dict | None) -> str:
    """Format an incoming split gap into a compact human-readable label."""
    if gap is None:
        return "start of day"
    parts = []
    if gap["is_large_gap"]:
        parts.append("[LARGE]")
    if gap["phase_change"]:
        parts.append(gap["phase_label"])
    parts.append(format_duration(gap["dt_min"] * 60.0))
    if gap["dist_mi"] >= 0.02:
        parts.append(f"{gap['dist_mi']:.2f} mi")
    return ", ".join(parts)


# =============================================================================
# Unit Statistics & Coordinate Helpers
# =============================================================================

def effective_coords(item: dict) -> tuple[float | None, float | None, str]:
    """Return ``(lat, lon, source)`` preferring EXIF GPS for off-track PRE/POST items.

    During active hiking (``TRAIL``), interpolated GPX coordinates are authoritative
    (and cover non-geotagged screenshots/videos). During ``PRE``/``POST``, actual
    EXIF GPS reveals whether you stayed at camp or drove miles away from the rim.
    """
    if item["phase"] != "TRAIL" and item["exif_lat"] is not None:
        return item["exif_lat"], item["exif_lon"], "EXIF"
    if item["lat"] is not None:
        return item["lat"], item["lon"], "GPX"
    if item["exif_lat"] is not None:
        return item["exif_lat"], item["exif_lon"], "EXIF"
    return None, None, "none"


def compute_unit_summary(
    unit_id: str,
    u_items: list[dict],
    in_gap: dict | None,
    gpx: dict,
    waypoints: list[dict],
) -> dict:
    """Compute all narrative and geospatial statistics for a single story unit."""
    n_photos = sum(1 for x in u_items if x["kind"] == "photo")
    n_videos = sum(1 for x in u_items if x["kind"] == "video")
    n_gps_status = sum(1 for x in u_items if x["is_gps_status"])

    # Deduplicated sequence of trail phases present in this unit (e.g., PRE+TRAIL)
    phases: list[str] = []
    for x in u_items:
        if not phases or phases[-1] != x["phase"]:
            phases.append(x["phase"])

    # Detect whether any PRE/POST item was shot >= OFF_SITE_THRESHOLD_MI away
    max_offsite_mi = 0.0
    for x in u_items:
        if x["phase"] != "TRAIL" and x["exif_lat"] is not None:
            d = m_to_mi(haversine_m(x["exif_lat"], x["exif_lon"], x["lat"], x["lon"]))
            if d > max_offsite_mi:
                max_offsite_mi = d
    is_offsite = max_offsite_mi >= OFF_SITE_THRESHOLD_MI

    first, mid, last = u_items[0], u_items[len(u_items) // 2], u_items[-1]
    start_coords = effective_coords(first)
    mid_coords = effective_coords(mid)
    end_coords = effective_coords(last)

    # Elevation range inside the unit (prefers EXIF elevation for off-site shots)
    eles = []
    for x in u_items:
        e = x["exif_ele_ft"] if (is_offsite and x["exif_ele_ft"] is not None) else x["ele_ft"]
        if e is not None:
            eles.append(e)

    ele_start = eles[0] if eles else None
    ele_end = eles[-1] if eles else None
    ele_min = min(eles) if eles else None
    ele_max = max(eles) if eles else None

    return {
        "unit_id": unit_id,
        "contact_sheet_name": f"{unit_id}_contact_sheet.jpg",
        "items": u_items,
        "count": len(u_items),
        "n_photos": n_photos,
        "n_videos": n_videos,
        "n_gps_status": n_gps_status,
        "phase_str": "+".join(phases),
        "split_reason": format_gap_reason(in_gap),
        "time_start": first["time_mst"],
        "time_end": last["time_mst"],
        "duration_str": format_duration(last["ts"] - first["ts"]),
        "mile_start": first["cum_mi"],
        "mile_end": last["cum_mi"],
        "mile_span": max(0.0, last["cum_mi"] - first["cum_mi"]),
        "is_offsite": is_offsite,
        "max_offsite_mi": max_offsite_mi,
        "ele_start": ele_start,
        "ele_end": ele_end,
        "ele_min": ele_min,
        "ele_max": ele_max,
        "net_ele_start": first["net_ele_ft"],
        "net_ele_end": last["net_ele_ft"],
        "cum_gain_start": first["cum_gain_ft"],
        "cum_gain_end": last["cum_gain_ft"],
        "cum_loss_start": first["cum_loss_ft"],
        "cum_loss_end": last["cum_loss_ft"],
        "start_coords": start_coords,
        "mid_coords": mid_coords,
        "end_coords": end_coords,
        "nearest_wpt_start": nearest_waypoint(start_coords[0], start_coords[1], waypoints),
        "nearest_wpt_end": nearest_waypoint(end_coords[0], end_coords[1], waypoints),
        "gpx_total_mi": gpx["total_mi"],
    }


# =============================================================================
# Contact Sheet Renderer (Pillow)
# =============================================================================

def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a crisp TrueType font across Windows, macOS, and Linux with safe fallback."""
    candidates = (
        [
            "segoeuib.ttf",
            "arialbd.ttf",
            "DejaVuSans-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "segoeui.ttf",
            "arial.ttf",
            "DejaVuSans.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size=size)
        except OSError:
            continue
    # Pillow >= 10 supports sized default font; older versions ignore size kwarg
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def draw_video_placeholder(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    item: dict,
    font_title: ImageFont.ImageFont,
    font_sub: ImageFont.ImageFont,
) -> None:
    """Render a high-contrast placeholder card inside a contact-sheet tile for .mp4 clips."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    cx, cy = x0 + w // 2, y0 + h // 2 - 24

    # Card fill
    draw.rectangle([x0, y0, x1, y1], fill=COLOR_VIDEO_BG)

    # Play button circle + triangle icon
    r = 44
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=COLOR_ACCENT, width=4)
    tri = [(cx - 14, cy - 22), (cx - 14, cy + 22), (cx + 24, cy)]
    draw.polygon(tri, fill=COLOR_ACCENT)

    # Text labels centered below the play icon
    label_top = "VIDEO CLIP (MP4)"
    label_file = item["filename"]
    label_time = f"{item['time_mst']:%H:%M:%S} MST  |  mi {item['cum_mi']:.2f} ({item['phase']})"

    draw.text((cx, cy + 62), label_top, fill=COLOR_TEXT_PRIMARY, font=font_title, anchor="mt")
    draw.text((cx, cy + 94), label_file, fill=COLOR_ACCENT, font=font_sub, anchor="mt")
    draw.text((cx, cy + 120), label_time, fill=COLOR_TEXT_MUTED, font=font_sub, anchor="mt")


def render_contact_sheet(summary: dict, out_path: Path) -> None:
    """Render a numbered, EXIF-oriented contact sheet JPEG for one story unit.

    Images are scaled with aspect ratio preserved (letterboxed on a dark slate
    cell rather than center-cropped) so tall cliffs, panoramas, and ``GPS Status``
    screenshots never lose edges or coordinate readouts.
    """
    items = summary["items"]
    n = len(items)
    cols = min(SHEET_COLS, max(1, n))
    rows = math.ceil(n / cols)

    cell_w = CELL_IMG_W
    cell_h = CELL_IMG_H + CELL_CAPTION_H
    sheet_w = CELL_PAD + cols * (cell_w + CELL_PAD)
    sheet_h = HEADER_H + CELL_PAD + rows * (cell_h + CELL_PAD)

    canvas = Image.new("RGB", (sheet_w, sheet_h), COLOR_BG)
    draw = ImageDraw.Draw(canvas)

    font_hdr_title = load_font(26, bold=True)
    font_hdr_sub = load_font(18, bold=False)
    font_caption = load_font(16, bold=True)
    font_vid_title = load_font(22, bold=True)
    font_vid_sub = load_font(16, bold=False)

    # --- Top Summary Banner ---
    draw.rectangle([0, 0, sheet_w, HEADER_H], fill=COLOR_HEADER_BG)
    draw.line([(0, HEADER_H - 1), (sheet_w, HEADER_H - 1)], fill=COLOR_CELL_BORDER, width=2)

    cnt_parts = [f"{summary['n_photos']} photos"]
    if summary["n_videos"]:
        cnt_parts.append(f"{summary['n_videos']} videos")
    if summary["n_gps_status"]:
        cnt_parts.append(f"{summary['n_gps_status']} GPS Status")

    title_line = (
        f"{summary['unit_id']}   |   {summary['time_start']:%Y-%m-%d}   |   "
        f"{summary['time_start']:%H:%M}–{summary['time_end']:%H:%M} MST ({summary['duration_str']})   |   "
        f"{', '.join(cnt_parts)}"
    )

    mile_tag = (
        f"{summary['mile_start']:.2f}–{summary['mile_end']:.2f} mi"
        if summary["mile_span"] >= 0.01
        else f"{summary['mile_start']:.2f} mi"
    )
    if summary["is_offsite"]:
        mile_tag += f" (OFF-SITE ~{summary['max_offsite_mi']:.1f} mi from track)"

    ele_tag = "-"
    if summary["ele_start"] is not None and summary["ele_end"] is not None:
        if abs(summary["ele_end"] - summary["ele_start"]) >= 15:
            ele_tag = f"{summary['ele_start']:,.0f} -> {summary['ele_end']:,.0f} ft"
        else:
            ele_tag = f"{summary['ele_start']:,.0f} ft"
    net_tag = f"net {summary['net_ele_end']:+,.0f} ft" if summary["net_ele_end"] is not None else ""

    sub_line = (
        f"Phase: {summary['phase_str']}   |   Trail Mile: {mile_tag}   |   "
        f"Ele: {ele_tag} ({net_tag} from day start)"
    )

    draw.text((CELL_PAD + 4, 14), title_line, fill=COLOR_TEXT_PRIMARY, font=font_hdr_title)
    draw.text((CELL_PAD + 4, 50), sub_line, fill=COLOR_TEXT_MUTED, font=font_hdr_sub)

    # --- Render Each Media Tile ---
    for idx, item in enumerate(items):
        r, c = divmod(idx, cols)
        x0 = CELL_PAD + c * (cell_w + CELL_PAD)
        y0 = HEADER_H + CELL_PAD + r * (cell_h + CELL_PAD)
        img_box = (x0, y0, x0 + CELL_IMG_W, y0 + CELL_IMG_H)

        # Tile frame background & border
        draw.rectangle([x0, y0, x0 + cell_w, y0 + cell_h], fill=COLOR_CELL_BG, outline=COLOR_CELL_BORDER, width=1)

        if item["kind"] == "video":
            draw_video_placeholder(draw, img_box, item, font_vid_title, font_vid_sub)
        else:
            try:
                with Image.open(item["path"]) as raw_img:
                    # Apply EXIF orientation so portrait phone shots stand upright
                    oriented = ImageOps.exif_transpose(raw_img)
                    rgb = oriented.convert("RGB")
                    # Preserve full frame aspect ratio inside (CELL_IMG_W, CELL_IMG_H)
                    rgb.thumbnail((CELL_IMG_W - 4, CELL_IMG_H - 4), Image.Resampling.LANCZOS)
                    px = x0 + (CELL_IMG_W - rgb.width) // 2
                    py = y0 + (CELL_IMG_H - rgb.height) // 2
                    canvas.paste(rgb, (px, py))
            except Exception as exc:
                draw.text(
                    (x0 + CELL_IMG_W // 2, y0 + CELL_IMG_H // 2),
                    f"[Read error: {exc}]",
                    fill=(255, 130, 130),
                    font=font_vid_sub,
                    anchor="mm",
                )

        # Caption bar directly beneath the thumbnail
        cap_y = y0 + CELL_IMG_H + 10
        ele_str = f"{item['ele_ft']:,.0f}ft" if item["ele_ft"] is not None else "-"
        tag_extra = " [VID]" if item["kind"] == "video" else (" [GPS]" if item["is_gps_status"] else "")
        phase_abbr = "" if item["phase"] == "TRAIL" else f" {item['phase']}"
        caption = (
            f"#{idx + 1:02d} | {item['time_mst']:%H:%M} | "
            f"mi {item['cum_mi']:.2f} | {ele_str}{phase_abbr}{tag_extra}"
        )
        draw.text((x0 + 8, cap_y), caption, fill=COLOR_TEXT_PRIMARY, font=font_caption)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=JPEG_QUALITY, optimize=True)


# =============================================================================
# Day-Level Markdown Manifest Writer
# =============================================================================

def format_coords(coords: tuple[float | None, float | None, str]) -> str:
    """Format ``(lat, lon, source)`` for manifest output."""
    lat, lon, src = coords
    if lat is None or lon is None:
        return "N/A"
    return f"`{lat:.5f}, {lon:.5f}` ({src})"


def write_day_manifest(
    day_num: int,
    date_str: str,
    gpx: dict,
    unit_summaries: list[dict],
    reassigned_for_day: list[dict],
    manifest_path: Path,
) -> None:
    """Write ``manifest.md`` summarizing the day and every story unit for LLM review."""
    total_photos = sum(u["n_photos"] for u in unit_summaries)
    total_videos = sum(u["n_videos"] for u in unit_summaries)
    net_day = (
        gpx["end_ele_ft"] - gpx["start_ele_ft"]
        if (gpx["start_ele_ft"] is not None and gpx["end_ele_ft"] is not None)
        else None
    )

    lines: list[str] = [
        f"# Day {day_num} ({date_str}) — {gpx['route_title']}",
        "",
        "## Day Overview",
        f"- **GPX Track:** `{gpx['name']}`",
        f"- **Active Track Window:** {gpx['start_mst']:%H:%M:%S} – {gpx['end_mst']:%H:%M:%S} MST "
        f"({format_duration((gpx['end_mst'] - gpx['start_mst']).total_seconds())})",
        f"- **Total Trail Distance:** {gpx['total_mi']:.2f} mi",
        f"- **Elevation Profile:** {gpx['start_ele_ft']:,.0f} ft → {gpx['end_ele_ft']:,.0f} ft "
        f"(net {net_day:+,.0f} ft; min {gpx['min_ele_ft']:,.0f} ft, max {gpx['max_ele_ft']:,.0f} ft)",
        f"- **Smoothed Cumulative Climb / Descent:** +{gpx['total_gain_ft']:,.0f} ft / -{gpx['total_loss_ft']:,.0f} ft "
        f"({ELE_SMOOTH_WINDOW}-pt average, {ELE_DEADBAND_FT:.0f} ft deadband)",
        f"- **Media Exported:** {total_photos} photos + {total_videos} videos = {total_photos + total_videos} items "
        f"across **{len(unit_summaries)} story units**",
    ]

    if reassigned_for_day:
        lines.append(
            f"- **Midnight Rollover Reassignments:** {len(reassigned_for_day)} late-night item(s) pulled back "
            f"from the next calendar folder based on MST timestamp"
        )

    # Compact day-level overview table across all story units
    lines.extend(
        [
            "",
            "## Story Units Summary",
            "| Unit | Contact Sheet | Items | Phase | Time (MST) | Trail Mile | Ele (ft) | Net From Day Start | Split Before Unit |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- |",
        ]
    )

    for u in unit_summaries:
        cnt = f"{u['n_photos']}p+{u['n_videos']}v" if u["n_videos"] else f"{u['n_photos']}p"
        mile_s = (
            f"{u['mile_start']:.2f}–{u['mile_end']:.2f}"
            if u["mile_span"] >= 0.01
            else f"{u['mile_start']:.2f}"
        )
        if u["is_offsite"]:
            mile_s += "*"
        ele_s = (
            f"{u['ele_start']:,.0f}→{u['ele_end']:,.0f}"
            if (u["ele_start"] is not None and u["ele_end"] is not None and abs(u["ele_end"] - u["ele_start"]) >= 15)
            else (f"{u['ele_start']:,.0f}" if u["ele_start"] is not None else "-")
        )
        net_s = f"{u['net_ele_end']:+,.0f} ft" if u["net_ele_end"] is not None else "-"
        lines.append(
            f"| **{u['unit_id']}** | `{u['contact_sheet_name']}` | {cnt} | {u['phase_str']} | "
            f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} | {mile_s} | {ele_s} | {net_s} | {u['split_reason']} |"
        )

    lines.append("")
    lines.append("*An asterisk (`*`) in Trail Mile flags an off-site `PRE`/`POST` unit >= 1.0 mi from the GPX trailhead/camp.*")

    # Detailed per-unit sections for Gemini visual analysis & Facebook story drafting
    for u in unit_summaries:
        lines.extend(
            [
                "",
                "---",
                "",
                f"## {u['unit_id']} (`{u['contact_sheet_name']}`)",
                "",
                f"- **Items:** {u['n_photos']} photos, {u['n_videos']} videos"
                + (f" (includes {u['n_gps_status']} `GPS Status` screenshot(s))" if u["n_gps_status"] else ""),
                f"- **Phase & Breakpoint:** `{u['phase_str']}` (split before unit: {u['split_reason']})",
                f"- **Time Window:** {u['time_start']:%H:%M:%S} – {u['time_end']:%H:%M:%S} MST ({u['duration_str']})",
                f"- **Distance From Day Start:** {u['mile_start']:.2f} mi → {u['mile_end']:.2f} mi "
                f"(+{u['mile_span']:.2f} mi within unit; day total {u['gpx_total_mi']:.2f} mi)",
                f"- **Elevation in Unit:** {u['ele_start']:,.0f} ft → {u['ele_end']:,.0f} ft "
                f"(min {u['ele_min']:,.0f} ft, max {u['ele_max']:,.0f} ft)"
                if u["ele_start"] is not None
                else "- **Elevation in Unit:** N/A",
                f"- **Elevation Change From Day Start:** net {u['net_ele_start']:+,.0f} ft → {u['net_ele_end']:+,.0f} ft  |  "
                f"cumulative climb/descent at unit end: +{u['cum_gain_end']:,.0f} ft / -{u['cum_loss_end']:,.0f} ft"
                if u["net_ele_end"] is not None
                else "- **Elevation Change From Day Start:** N/A",
                f"- **GPS Coordinates:** Start {format_coords(u['start_coords'])}  |  "
                f"Mid {format_coords(u['mid_coords'])}  |  End {format_coords(u['end_coords'])}",
            ]
        )

        if u["is_offsite"]:
            lines.append(
                f"- **Off-Site Location Note:** Actual EXIF GPS is up to **{u['max_offsite_mi']:.1f} mi** from the "
                f"GPX endpoint; trail mileage remains anchored to the completed hike."
            )
        if u["nearest_wpt_start"] or u["nearest_wpt_end"]:
            w_parts = []
            if u["nearest_wpt_start"]:
                w_parts.append(f"start {u['nearest_wpt_start'][1]:.2f} mi from {u['nearest_wpt_start'][0]}")
            if u["nearest_wpt_end"]:
                w_parts.append(f"end {u['nearest_wpt_end'][1]:.2f} mi from {u['nearest_wpt_end'][0]}")
            lines.append(f"- **Nearest Named Waypoint:** {' ; '.join(w_parts)}")

        # Numbered item list matching #01..#NN on the contact sheet
        lines.extend(
            [
                "",
                "| # | Kind | Filename | Time (MST) | Phase | Mile | Ele (ft) | Net/Day | Coords |",
                "| ---: | :--- | :--- | :--- | :--- | ---: | ---: | ---: | :--- |",
            ]
        )
        for idx, it in enumerate(u["items"], start=1):
            lat, lon, _ = effective_coords(it)
            coord_s = f"`{lat:.5f}, {lon:.5f}`" if lat is not None else "-"
            ele_s = f"{it['ele_ft']:,.0f}" if it["ele_ft"] is not None else "-"
            net_s = f"{it['net_ele_ft']:+,.0f}" if it["net_ele_ft"] is not None else "-"
            kind_s = "video" if it["kind"] == "video" else ("gps_status" if it["is_gps_status"] else "photo")
            lines.append(
                f"| #{idx:02d} | {kind_s} | `{it['filename']}` | {it['time_mst']:%H:%M:%S} | "
                f"{it['phase']} | {it['cum_mi']:.2f} | {ele_s} | {net_s} | {coord_s} |"
            )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# =============================================================================
# Trip Discovery, Export Orchestration & CLI
# =============================================================================

def build_trip_plan() -> tuple[list[dict], list[dict]]:
    """Load all GPX tracks and media across all days, returning the complete trip plan.

    Scanning all folders globally before filtering to requested day(s) ensures
    midnight-rollover photos (e.g., 23:35 MST stored in the next morning's folder)
    are always assigned to the right MST evening even when exporting a single day.

    Returns:
        Tuple ``(day_plans, global_reassigned)`` where ``day_plans`` is a
        chronological list of per-day plan dictionaries.
    """
    if not GPX_DIR.exists():
        raise FileNotFoundError(f"GPX directory not found: {GPX_DIR.resolve()}")
    if not PHOTOS_ROOT.exists():
        raise FileNotFoundError(f"Photos directory not found: {PHOTOS_ROOT.resolve()}")

    # 1. Load optional external waypoints + GPX tracks keyed by MST date
    shared_waypoints = load_optional_waypoints(OPTIONAL_WAYPOINTS_CSV)
    gpx_by_date: dict[str, dict] = {}
    for gf in sorted(GPX_DIR.glob("*.gpx")):
        g = load_gpx_file(gf)
        if g["date_mst"]:
            gpx_by_date[g["date_mst"]] = g
            shared_waypoints.extend(g["waypoints"])

    # 2. Scan all media folders and re-bucket every item by true MST date
    items_by_date: dict[str, list[dict]] = defaultdict(list)
    reassigned_by_date: dict[str, list[dict]] = defaultdict(list)
    global_reassigned: list[dict] = []

    for day_dir in sorted(p for p in PHOTOS_ROOT.iterdir() if p.is_dir()):
        for f in sorted(p for p in day_dir.iterdir() if p.is_file()):
            item = extract_media_item(f, day_dir.name)
            if item is None or item["time_utc"] is None:
                continue
            item["ts"] = item["time_utc"].timestamp()
            item["time_mst"] = item["time_utc"].astimezone(AZ_TZ)
            mst_date = item["time_mst"].strftime("%Y-%m-%d")
            item["mst_date"] = mst_date
            items_by_date[mst_date].append(item)

            if mst_date != day_dir.name:
                reassigned_by_date[mst_date].append(item)
                global_reassigned.append(item)

    # 3. Interpolate GPX telemetry and run DP partitioning for every trip day
    all_dates = sorted(set(items_by_date.keys()) | set(gpx_by_date.keys()))
    day_plans: list[dict] = []

    for day_num, date_str in enumerate(all_dates, start=1):
        gpx = gpx_by_date.get(date_str)
        items = sorted(items_by_date.get(date_str, []), key=lambda x: (x["ts"], x["filename"]))
        if not gpx or not items:
            continue

        start_ele = gpx["start_ele_ft"]
        for it in items:
            interp = interpolate_gpx(gpx, it["ts"])
            it.update(interp)
            it["net_ele_ft"] = (
                (it["ele_ft"] - start_ele)
                if (it["ele_ft"] is not None and start_ele is not None)
                else None
            )

        raw_units = partition_story_units_dp(items)
        unit_summaries = []
        for u_idx, (u_items, in_gap) in enumerate(raw_units, start=1):
            unit_id = f"Day{day_num:02d}_{u_idx:02d}"
            unit_summaries.append(
                compute_unit_summary(unit_id, u_items, in_gap, gpx, shared_waypoints)
            )

        day_plans.append(
            {
                "day_num": day_num,
                "date_str": date_str,
                "gpx": gpx,
                "units": unit_summaries,
                "reassigned": reassigned_by_date.get(date_str, []),
            }
        )

    return day_plans, global_reassigned


def select_target_days(day_plans: list[dict], day_args: list[str] | None, run_all: bool) -> list[dict]:
    """Resolve CLI/default selectors (day numbers like '1' or dates like '2026-11-22')."""
    if run_all:
        return day_plans

    selectors = day_args if day_args else DEFAULT_DAYS
    if selectors is None:
        return day_plans

    selected = []
    seen_dates = set()
    by_num = {str(dp["day_num"]): dp for dp in day_plans}
    by_date = {dp["date_str"]: dp for dp in day_plans}

    for sel in selectors:
        key = sel.strip().lstrip("0") or "0"
        match = by_date.get(sel.strip()) or by_num.get(key)
        if not match:
            available = ", ".join(f"{d['day_num']} ({d['date_str']})" for d in day_plans)
            raise ValueError(f"Unknown day selector '{sel}'. Available: {available}")
        if match["date_str"] not in seen_dates:
            selected.append(match)
            seen_dates.add(match["date_str"])
    return selected


def export_day(day_plan: dict, dry_run: bool = False, skip_copy: bool = False) -> None:
    """Export one day's story-unit subfolders, day-level contact sheets, and manifest.md."""
    day_num = day_plan["day_num"]
    date_str = day_plan["date_str"]
    units = day_plan["units"]

    day_out_dir = OUTPUT_ROOT / date_str
    review_dir = day_out_dir / REVIEW_SUBDIR if REVIEW_SUBDIR else day_out_dir
    manifest_path = review_dir / "manifest.md"

    total_items = sum(u["count"] for u in units)
    print(
        f"\nDAY {day_num} ({date_str}) — {day_plan['gpx']['route_title']}\n"
        f"  Units      : {len(units)} story units ({total_items} items)\n"
        f"  Output dir : {day_out_dir}\n"
        f"  Review dir : {review_dir}"
    )

    if dry_run:
        for u in units:
            print(
                f"  [DRY-RUN] {u['unit_id']} -> {u['count']:2d} items | "
                f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} | "
                f"mi {u['mile_start']:.2f}–{u['mile_end']:.2f} | "
                f"sheet: {review_dir / u['contact_sheet_name']}"
            )
        print(f"  [DRY-RUN] manifest -> {manifest_path}")
        return

    # Clean stale DayXX_YY folders and review artifacts for THIS day only before writing
    if day_out_dir.exists():
        if not skip_copy:
            prefix = f"Day{day_num:02d}_"
            for child in day_out_dir.iterdir():
                if child.is_dir() and child.name.startswith(prefix):
                    shutil.rmtree(child)
        if REVIEW_SUBDIR and review_dir.exists():
            shutil.rmtree(review_dir)

    review_dir.mkdir(parents=True, exist_ok=True)

    # Process every story unit: copy raw files (unless --no-copy) & build contact sheet
    for u in units:
        unit_dir = day_out_dir / u["unit_id"]
        if not skip_copy:
            unit_dir.mkdir(parents=True, exist_ok=True)
            for it in u["items"]:
                shutil.copy2(it["path"], unit_dir / it["filename"])

        sheet_path = review_dir / u["contact_sheet_name"]
        render_contact_sheet(u, sheet_path)

        action = "sheet only" if skip_copy else f"copied {u['count']:2d} files + sheet"
        print(
            f"  [OK] {u['unit_id']} ({action}) -> {sheet_path.name}  "
            f"[{u['time_start']:%H:%M}–{u['time_end']:%H:%M}, mi {u['mile_start']:.2f}–{u['mile_end']:.2f}]"
        )

    # Write the consolidated day-level manifest.md into the review folder
    write_day_manifest(
        day_num=day_num,
        date_str=date_str,
        gpx=day_plan["gpx"],
        unit_summaries=units,
        reassigned_for_day=day_plan["reassigned"],
        manifest_path=manifest_path,
    )
    print(f"  [OK] manifest written -> {manifest_path}")


def parse_args() -> argparse.Namespace:
    """Parse command-line options for selecting days and export modes."""
    parser = argparse.ArgumentParser(
        description="Export cairn-log story-unit subfolders, day-level contact sheets, and manifest.md."
    )
    parser.add_argument(
        "--day",
        nargs="+",
        help="Day number(s) (e.g. 1 2) or ISO date(s) (e.g. 2026-11-22) to export.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Export all discovered trip days.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned exports without writing any files.",
    )
    parser.add_argument(
        "--no-copy",
        action="store_true",
        help="Skip copying raw photos/videos; only regenerate contact sheets and manifest.md.",
    )
    return parser.parse_args()


def main() -> None:
    """Entry point: build the trip plan, filter target days, and run the exporter."""
    args = parse_args()

    print("=" * 92)
    print(
        f"CAIRN-LOG :: STORY-UNIT EXPORTER  "
        f"(HEIC={'ON' if HEIF_ENABLED else 'OFF'}, dry_run={args.dry_run}, no_copy={args.no_copy})"
    )
    print("=" * 92)

    day_plans, global_reassigned = build_trip_plan()
    if global_reassigned:
        print(f"Global MST re-bucketing fixed {len(global_reassigned)} midnight-rollover item(s).")

    targets = select_target_days(day_plans, args.day, args.all)
    if not targets:
        print("No matching days to export.")
        return

    for dp in targets:
        export_day(dp, dry_run=args.dry_run, skip_copy=args.no_copy)

    print("\nDone.")


if __name__ == "__main__":
    main()
