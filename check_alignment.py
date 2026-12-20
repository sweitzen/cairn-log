"""
cairn-log :: Multi-Day Photo EXIF & GPX Track Alignment Diagnostic
==================================================================

Purpose
-------
Performs a read-only pre-flight check across every daily photo folder and GPX
track in a trip before running ``export_units.py``. Compares photo EXIF
timestamps, timezone offsets, and embedded GPS coordinates against time-matched
GPX trackpoints to verify synchronization and surface data quirks early.

This module is strictly read-only: it never creates, modifies, moves, or copies
any files on disk.

Configuration
-------------
Reads paths, trip timezone, supported image extensions, and diagnostic
thresholds from ``config.yml`` via ``config.py`` (overridable via ``--config``
and CLI path flags).

Directory Layout
----------------
Expected inputs::

    cairn-log/
    ├── config.yml
    ├── config.py
    ├── check_alignment.py
    └── data/
        ├── gpx/
        │   └── onx-YYYYMMDD-*.gpx          # One (or more) GPX tracks per trip day
        └── photos/
            ├── 2026-11-22/                 # Daily photo folders (YYYY-MM-DD)
            └── ...

Diagnostic Stages
-----------------
1. **GPX Discovery & Track Parsing:**
   Loads every ``.gpx`` file in ``paths.gpx_dir``, sorts timestamped trackpoints
   chronologically, calculates cumulative Haversine trail distance, measures the
   longest inter-point recording gap, and indexes tracks by local trip date
   (``trip.timezone``). Flags parse errors or GPX files that do not match any
   photo folder.
2. **Photo Folder & EXIF Inventory:**
   Scans each daily folder under ``paths.photos_dir`` and extracts camera
   make/model, EXIF capture timestamps, timezone offsets (falling back to
   ``trip.timezone`` if absent), GPS coordinates, and altitude. Reports
   non-image files (such as ``.mp4`` clips), ignored subdirectories, and image
   read errors.
3. **Window & Spatial Accuracy Evaluation:**
   For every photo folder and each matching GPX file (allowing side-by-side
   comparison when multiple tracks exist for one day, e.g., OnX vs. GPS Logger):
   - Counts photos taken ``BEFORE``, ``INSIDE``, and ``AFTER`` the GPX window.
   - Linearly interpolates the GPX track at each photo's timestamp and measures
     the distance (in feet) between EXIF GPS and the time-matched trackpoint,
     plus the nearest-point-on-track distance and EXIF vs. GPX elevation offset.
4. **Clock / Timezone Shift & Outlier Diagnostics:**
   Tests ``±1h`` and ``±2h`` timestamp shifts across geotagged photos to catch
   cameras left on home time or Daylight Saving Time, lists spatial outliers
   exceeding ``alignment.outlier_threshold_ft``, and flags long GPX recording
   pauses exceeding ``alignment.gpx_gap_warn_min``.
5. **Console Report:**
   Prints a compact cross-day summary table followed by detailed per-day
   breakdowns.

Dependencies
------------
Install in your PyCharm virtual environment::

    pip install -r requirements.txt

Usage
-----
Run from the ``cairn-log/`` project root::

    python check_alignment.py
    python check_alignment.py --config other_trip.yml
"""

from __future__ import annotations

import argparse
import math
import re
import statistics
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

import gpxpy
from PIL import ExifTags, Image

from config import CairnConfig, DEFAULT_CONFIG_PATH, format_utc_offset, load_config
from photo_sources import (
    find_filename_collisions,
    format_source_summary,
    in_date_range,
    scan_media_files,
)

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_ENABLED = True
except ImportError:
    HEIF_ENABLED = False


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


def min_dist_to_track_ft(gpx_pts: list[dict], lat: float, lon: float) -> float:
    """Return the shortest spatial distance (in feet) from ``(lat, lon)`` to a GPX track.

    Uses an equirectangular squared-distance pre-filter scaled by ``cos(lat)``
    to locate the closest trackpoint quickly, then computes the exact Haversine
    distance to that point.
    """
    cos_lat = math.cos(math.radians(lat))
    best_pt = min(
        gpx_pts,
        key=lambda p: (p["lat"] - lat) ** 2 + ((p["lon"] - lon) * cos_lat) ** 2,
    )
    return m_to_ft(haversine_m(lat, lon, best_pt["lat"], best_pt["lon"]))


# =============================================================================
# Date Parsing Helpers
# =============================================================================

def extract_date_str(name: str) -> str | None:
    """Extract a validated ``YYYY-MM-DD`` date string from a folder or filename.

    Supports compact (``YYYYMMDD``) and delimited (``YYYY-MM-DD``, ``YYYY_MM_DD``)
    formats. Returns ``None`` if no valid calendar date is found.
    """
    m = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})", name)
    if not m:
        return None
    y, mo, d = m.groups()
    try:
        datetime(int(y), int(mo), int(d))
        return f"{y}-{mo}-{d}"
    except ValueError:
        return None


# =============================================================================
# GPX Loading & Time Interpolation
# =============================================================================

def load_gpx_file(gpx_path: Path, local_tz: tzinfo) -> dict:
    """Parse a GPX file into sorted trackpoints with cumulative distance and gap stats.

    Trackpoints lacking timestamps are counted and skipped. Local dates
    (``dates_local``) are derived from trackpoint timestamps in ``local_tz``,
    falling back to the filename date only if no timestamped trackpoints exist.

    Args:
        gpx_path: Path to the ``.gpx`` file.
        local_tz: Local trip ``tzinfo`` resolved from ``config.yml``.

    Returns:
        Dictionary containing parsed trackpoints, parallel UNIX timestamp array,
        segment count, local dates covered, maximum inter-point gap (minutes),
        and any parse error string.
    """
    info = {
        "path": gpx_path,
        "name": gpx_path.name,
        "points": [],
        "ts": [],
        "segments": 0,
        "skipped_no_time": 0,
        "dates_local": [],
        "max_gap_min": 0.0,
        "error": None,
    }
    try:
        with gpx_path.open("r", encoding="utf-8", errors="replace") as f:
            gpx = gpxpy.parse(f)
    except Exception as exc:
        info["error"] = str(exc)
        return info

    # Flatten all timestamped trackpoints across tracks and segments
    raw_pts = []
    for track in gpx.tracks:
        for seg in track.segments:
            info["segments"] += 1
            for pt in seg.points:
                if pt.time is None:
                    info["skipped_no_time"] += 1
                    continue
                dt_utc = (
                    pt.time.astimezone(timezone.utc)
                    if pt.time.tzinfo
                    else pt.time.replace(tzinfo=timezone.utc)
                )
                raw_pts.append(
                    {
                        "time_utc": dt_utc,
                        "ts": dt_utc.timestamp(),
                        "lat": pt.latitude,
                        "lon": pt.longitude,
                        "ele_ft": m_to_ft(pt.elevation) if pt.elevation is not None else None,
                    }
                )

    raw_pts.sort(key=lambda p: p["ts"])

    # Accumulate 2D Haversine mileage, local dates, and longest recording gap
    cum_m = 0.0
    max_gap_sec = 0.0
    dates_seen = set()
    for i, pt in enumerate(raw_pts):
        dates_seen.add(pt["time_utc"].astimezone(local_tz).strftime("%Y-%m-%d"))
        if i > 0:
            prev = raw_pts[i - 1]
            cum_m += haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            gap = pt["ts"] - prev["ts"]
            if gap > max_gap_sec:
                max_gap_sec = gap
        pt["cum_mi"] = m_to_mi(cum_m)

    info["points"] = raw_pts
    info["ts"] = [p["ts"] for p in raw_pts]
    info["dates_local"] = sorted(dates_seen)
    info["max_gap_min"] = max_gap_sec / 60.0

    # Fallback to filename date if the GPX file contained no timestamped points
    if not info["dates_local"]:
        fn_date = extract_date_str(gpx_path.name)
        if fn_date:
            info["dates_local"] = [fn_date]

    return info


def interpolate_gpx(
    gpx_pts: list[dict], gpx_ts: list[float], target_ts: float
) -> dict | None:
    """Linearly interpolate lat/lon/elevation/mileage along a GPX track at ``target_ts``.

    Args:
        gpx_pts: Chronologically sorted list of trackpoint dicts.
        gpx_ts: Parallel list of UNIX timestamps matching ``gpx_pts``.
        target_ts: Target UNIX timestamp (seconds).

    Returns:
        Interpolated trackpoint dict including ``nearest_gap_sec`` (seconds to
        the closer bracketing trackpoint), or ``None`` if ``target_ts`` falls
        outside the track's time window.
    """
    if not gpx_pts or target_ts < gpx_ts[0] or target_ts > gpx_ts[-1]:
        return None

    # Binary search locates the trackpoint pair bracketing target_ts
    idx = bisect_left(gpx_ts, target_ts)
    if idx == 0:
        p = gpx_pts[0]
        return {**p, "nearest_gap_sec": abs(target_ts - p["ts"])}
    if idx >= len(gpx_pts):
        p = gpx_pts[-1]
        return {**p, "nearest_gap_sec": abs(target_ts - p["ts"])}

    p1, p2 = gpx_pts[idx - 1], gpx_pts[idx]
    span = p2["ts"] - p1["ts"]
    frac = (target_ts - p1["ts"]) / span if span > 0 else 0.0

    ele = None
    if p1["ele_ft"] is not None and p2["ele_ft"] is not None:
        ele = p1["ele_ft"] + frac * (p2["ele_ft"] - p1["ele_ft"])

    return {
        "lat": p1["lat"] + frac * (p2["lat"] - p1["lat"]),
        "lon": p1["lon"] + frac * (p2["lon"] - p1["lon"]),
        "ele_ft": ele,
        "cum_mi": p1["cum_mi"] + frac * (p2["cum_mi"] - p1["cum_mi"]),
        "nearest_gap_sec": min(target_ts - p1["ts"], p2["ts"] - target_ts),
    }


# =============================================================================
# Photo EXIF Extraction & Daily Folder Loading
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
    if ref in ("S", "W"):
        dec = -dec
    return dec


def parse_tz_offset(offset_str: str | None) -> timezone | None:
    """Parse EXIF timezone offset strings such as ``'-07:00'`` into a ``timezone``."""
    if not offset_str or not isinstance(offset_str, str):
        return None
    s = offset_str.strip()
    if len(s) >= 6 and s[0] in ("+", "-") and s[3] == ":":
        try:
            sign = 1 if s[0] == "+" else -1
            hours = int(s[1:3])
            mins = int(s[4:6])
            return timezone(timedelta(minutes=sign * (hours * 60 + mins)))
        except ValueError:
            return None
    return None


def extract_photo_metadata(photo_path: Path, default_tz: tzinfo) -> dict:
    """Extract camera, timestamp, timezone offset, and GPS metadata from an image.

    When an image has a capture timestamp but no EXIF ``OffsetTime*`` tag,
    ``default_tz`` is assumed and the offset label is suffixed with ``*`` so
    assumed timezones stand out in the console report.

    Args:
        photo_path: Path to an image file.
        default_tz: Fallback local trip ``tzinfo`` used when EXIF offset is absent.

    Returns:
        Metadata dictionary containing filename, camera model, UTC timestamp,
        timezone offset string, GPS lat/lon/elevation, and any read error.
    """
    meta = {
        "path": photo_path,
        "filename": photo_path.name,
        "camera": "Unknown",
        "time_utc": None,
        "tz_offset_str": None,
        "lat": None,
        "lon": None,
        "ele_ft": None,
        "error": None,
    }

    try:
        with Image.open(photo_path) as img:
            exif = img.getexif()
            if not exif:
                meta["error"] = "No EXIF data"
                return meta

            # Base IFD: camera make (271) and model (272)
            make = str(exif.get(271, "")).strip()
            model = str(exif.get(272, "")).strip()
            camera = f"{make} {model}".strip()
            if camera:
                meta["camera"] = camera

            # Exif sub-IFD: capture timestamp and explicit timezone offset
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
                naive_dt = datetime.strptime(str(dt_str).strip(), "%Y:%m:%d %H:%M:%S")
                tz = parse_tz_offset(offset_str)
                if tz is not None:
                    local_dt = naive_dt.replace(tzinfo=tz)
                    meta["tz_offset_str"] = str(offset_str).strip()
                else:
                    local_dt = naive_dt.replace(tzinfo=default_tz)
                    meta["tz_offset_str"] = f"{format_utc_offset(local_dt)}*"
                meta["time_utc"] = local_dt.astimezone(timezone.utc)

            # GPS sub-IFD: lat (1/2), lon (3/4), and altitude (5/6)
            gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
            if gps_ifd:
                lat = dms_to_decimal(gps_ifd.get(2), gps_ifd.get(1))
                lon = dms_to_decimal(gps_ifd.get(4), gps_ifd.get(3))
                # Reject (0, 0) Null Island placeholders written by some cameras
                if lat is not None and lon is not None and (lat != 0.0 or lon != 0.0):
                    meta["lat"] = lat
                    meta["lon"] = lon

                alt = safe_float(gps_ifd.get(6))
                if alt is not None:
                    alt_ref = gps_ifd.get(5, 0)
                    if alt_ref in (1, b"\x01"):  # 1 = below sea level
                        alt = -alt
                    meta["ele_ft"] = m_to_ft(alt)

    except Exception as exc:
        meta["error"] = str(exc)

    return meta


def load_day_photos(day_dir: Path, cfg: CairnConfig) -> dict:
    """Scan a single daily photo folder and return sorted image metadata + inventory.

    Non-image files (e.g., ``.mp4`` clips) and subdirectories are tallied for
    reporting without raising errors.
    """
    all_entries = sorted(day_dir.iterdir())
    subdirs = [p.name for p in all_entries if p.is_dir()]
    files = [p for p in all_entries if p.is_file()]
    photo_files = [p for p in files if p.suffix.lower() in cfg.media.image_exts]
    other_files = [p for p in files if p.suffix.lower() not in cfg.media.image_exts]

    photos = [extract_photo_metadata(p, cfg.trip.tz) for p in photo_files]
    # Sort chronologically; push photos with missing timestamps to the end
    photos.sort(
        key=lambda m: (
            m["time_utc"] is None,
            m["time_utc"] or datetime.max.replace(tzinfo=timezone.utc),
        )
    )
    return {
        "dir": day_dir,
        "photos": photos,
        "other_exts": Counter(p.suffix.lower() or "<none>" for p in other_files),
        "subdirs": subdirs,
    }


# =============================================================================
# Alignment Evaluation & Clock-Shift Diagnostics
# =============================================================================

def evaluate_alignment(photos: list[dict], gpx: dict, cfg: CairnConfig) -> dict:
    """Evaluate temporal and spatial alignment between a day's photos and one GPX track.

    Categorizes photos relative to the GPX recording window, computes spatial
    and elevation discrepancies for geotagged in-track photos, collects
    outliers above ``cfg.alignment.outlier_threshold_ft``, and tests ``±1h`` /
    ``±2h`` clock shifts to detect timezone or DST misconfigurations.

    Args:
        photos: Chronologically sorted photo metadata dicts for one folder.
        gpx: Parsed GPX track dictionary from ``load_gpx_file``.
        cfg: Loaded ``CairnConfig`` instance.

    Returns:
        Dictionary of window buckets, error distributions, outliers, and
        clock-shift diagnostic results.
    """
    gpx_pts = gpx["points"]
    gpx_ts = gpx["ts"]
    outlier_thresh = cfg.alignment.outlier_threshold_ft
    local_tz = cfg.trip.tz

    before, inside, after, no_time = [], [], [], []
    paired_errs = []
    track_dists = []
    ele_diffs = []
    outliers = []

    for p in photos:
        if p["time_utc"] is None:
            no_time.append(p)
            continue

        ts = p["time_utc"].timestamp()
        if ts < gpx_ts[0]:
            before.append(p)
        elif ts > gpx_ts[-1]:
            after.append(p)
        else:
            match = interpolate_gpx(gpx_pts, gpx_ts, ts)
            inside.append(p)
            if p["lat"] is not None and match is not None:
                err_ft = m_to_ft(haversine_m(p["lat"], p["lon"], match["lat"], match["lon"]))
                off_ft = min_dist_to_track_ft(gpx_pts, p["lat"], p["lon"])
                paired_errs.append(err_ft)
                track_dists.append(off_ft)
                if p["ele_ft"] is not None and match["ele_ft"] is not None:
                    ele_diffs.append(p["ele_ft"] - match["ele_ft"])
                if err_ft > outlier_thresh:
                    outliers.append(
                        {
                            "filename": p["filename"],
                            "time_local": p["time_utc"].astimezone(local_tz),
                            "camera": p["camera"],
                            "err_ft": err_ft,
                            "off_ft": off_ft,
                            "gpx_gap_sec": match["nearest_gap_sec"],
                        }
                    )

    # Test integer-hour clock shifts (-2h..+2h) to catch timezone/DST mismatches
    shift_results: dict[int, tuple[int, float]] = {}
    geotagged = [p for p in photos if p["time_utc"] and p["lat"] is not None]
    for shift_hr in (-2, -1, 0, 1, 2):
        shift_sec = shift_hr * 3600
        errs = []
        for p in geotagged:
            m = interpolate_gpx(gpx_pts, gpx_ts, p["time_utc"].timestamp() + shift_sec)
            if m:
                errs.append(m_to_ft(haversine_m(p["lat"], p["lon"], m["lat"], m["lon"])))
        if errs:
            shift_results[shift_hr] = (len(errs), statistics.median(errs))

    # Flag a non-zero shift only if it matches enough points and halves median error
    best_shift = 0
    if shift_results:
        cur_n, cur_med = shift_results.get(0, (0, float("inf")))
        for hr, (n, med) in shift_results.items():
            if hr != 0 and n >= max(3, cur_n * 0.5) and med < cur_med * 0.5:
                if med < shift_results.get(best_shift, (0, float("inf")))[1]:
                    best_shift = hr

    return {
        "before": before,
        "inside": inside,
        "after": after,
        "no_time": no_time,
        "paired_errs": paired_errs,
        "track_dists": track_dists,
        "ele_diffs": ele_diffs,
        "outliers": outliers,
        "shift_results": shift_results,
        "best_shift": best_shift,
    }


# =============================================================================
# CLI & Report Orchestration
# =============================================================================

def parse_args() -> argparse.Namespace:
    """Parse optional CLI overrides for config path and input directories."""
    parser = argparse.ArgumentParser(
        description="Read-only pre-flight check verifying photo EXIF vs. GPX track alignment."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"Path to YAML configuration file (default: {DEFAULT_CONFIG_PATH}).",
    )
    parser.add_argument(
        "--gpx-dir",
        type=Path,
        default=None,
        help="Override paths.gpx_dir from config.yml.",
    )
    parser.add_argument(
        "--photos-dir",
        type=Path,
        default=None,
        help="Override paths.photos_dir from config.yml.",
    )
    return parser.parse_args()


def main() -> None:
    """Discover all GPX tracks and photo folders, run diagnostics, and print report."""
    args = parse_args()
    cfg = load_config(args.config)

    gpx_dir = args.gpx_dir or cfg.paths.gpx_dir
    photos_root = args.photos_dir or cfg.paths.photos_dir
    local_tz = cfg.trip.tz
    tz_lbl = cfg.trip.tz_label

    if not gpx_dir.exists():
        raise FileNotFoundError(f"GPX directory not found: {gpx_dir.resolve()}")

    print("=" * 96)
    print(
        f"CAIRN-LOG :: MULTI-DAY METADATA & GPX ALIGNMENT CHECK  "
        f"(TZ={cfg.trip.timezone_name} [{tz_lbl}], HEIC={'ON' if HEIF_ENABLED else 'OFF'})"
    )
    print("=" * 96)

    # 1. Load all GPX tracks and index them by local date(s) covered
    gpx_files = sorted(gpx_dir.glob("*.gpx"))
    gpx_by_date: dict[str, list[dict]] = defaultdict(list)

    loaded_gpx = []
    for gf in gpx_files:
        g = load_gpx_file(gf, local_tz)
        loaded_gpx.append(g)
        for d in g["dates_local"]:
            gpx_by_date[d].append(g)

    # 2. Discover photos via unified photo_sources (data/photos/sources.yml or local folder)
    scan = scan_media_files(photos_root, cfg, extensions=cfg.media.image_exts)
    date_range = scan.plan.date_range

    photos_by_date: dict[str, list[dict]] = defaultdict(list)
    folders_by_date: dict[str, set[str]] = defaultdict(set)
    rollovers_by_date: dict[str, int] = defaultdict(int)
    skipped_date_range = 0

    for df in scan.media_files:
        meta = extract_photo_metadata(df.path, local_tz)
        meta["source_folder"] = df.parent_folder_name
        meta["folder_date"] = df.folder_date
        if meta["time_utc"] is not None:
            local_date = meta["time_utc"].astimezone(local_tz).strftime("%Y-%m-%d")
        else:
            local_date = df.folder_date or "<NO DATE>"

        if local_date != "<NO DATE>" and not in_date_range(local_date, date_range):
            skipped_date_range += 1
            continue

        photos_by_date[local_date].append(meta)
        folders_by_date[local_date].add(df.parent_folder_name)
        if df.folder_date and local_date != "<NO DATE>" and df.folder_date != local_date:
            rollovers_by_date[local_date] += 1

    for d_key in photos_by_date:
        photos_by_date[d_key].sort(
            key=lambda m: (
                m["time_utc"] is None,
                m["time_utc"] or datetime.max.replace(tzinfo=timezone.utc),
                m["filename"],
            )
        )

    photo_dates = {d for d in photos_by_date if d != "<NO DATE>"}
    print(f"\nPhoto source : {format_source_summary(scan)}")
    print(f"Discovered   : {len(photo_dates)} photo date(s) and {len(gpx_files)} GPX file(s).")
    if skipped_date_range:
        print(f"Date filter  : Skipped {skipped_date_range} photo(s) outside sources.yml date_range.")
    if scan.other_exts:
        print(f"Non-images   : {dict(scan.other_exts)} (ignored by alignment check; videos handled by export_units.py)")
    if scan.skipped_subdirs:
        preview = scan.skipped_subdirs[:8]
        extra = f" (+{len(scan.skipped_subdirs) - 8} more)" if len(scan.skipped_subdirs) > 8 else ""
        print(f"Skipped dirs : {preview}{extra}")

    # Surface same-day filename collisions across external source directories
    collisions = find_filename_collisions(photos_by_date)
    if collisions:
        print("\n[!] SAME-DAY FILENAME COLLISIONS ACROSS SOURCE DIRECTORIES (will block export_units.py):")
        for c_date, dups in collisions.items():
            for fn, paths in dups:
                print(f"    - {c_date} :: {fn} -> {', '.join(str(p) for p in paths)}")

    # Surface any GPX files that failed to parse or have no matching photo date
    orphan_gpx = [
        g for g in loaded_gpx
        if g["error"] or not any(d in photo_dates for d in g["dates_local"])
    ]
    if orphan_gpx:
        print("\n[!] GPX FILES WITHOUT MATCHING PHOTOS (OR WITH PARSE ERRORS):")
        for g in orphan_gpx:
            reason = f"ERROR: {g['error']}" if g["error"] else f"dates={g['dates_local'] or 'none'}"
            print(f"    - {g['name']} ({reason})")

    # 3. Evaluate every discovered local date against each matching GPX track
    summary_rows = []
    detailed_sections = []

    for day_key in sorted(photos_by_date.keys()):
        photos = photos_by_date[day_key]
        matched_gpx = gpx_by_date.get(day_key, [])
        src_folders = sorted(folders_by_date.get(day_key, set()))
        folder_disp = ", ".join(src_folders[:3]) + (f" (+{len(src_folders) - 3} more)" if len(src_folders) > 3 else "")

        cameras = Counter(p["camera"] for p in photos)
        tzs = Counter(p["tz_offset_str"] or "missing" for p in photos)
        n_time = sum(p["time_utc"] is not None for p in photos)
        n_gps = sum(p["lat"] is not None for p in photos)
        errs = [p for p in photos if p["error"]]

        detail_lines = [
            "-" * 96,
            f"DAY {day_key}  |  Source(s): {folder_disp}  |  Photos: {len(photos)} "
            f"(time={n_time}, GPS={n_gps}, errors={len(errs)})",
            f"  Cameras : {dict(cameras)}",
            f"  TZs     : {dict(tzs)}",
        ]
        if rollovers_by_date.get(day_key):
            detail_lines.append(
                f"  Rollover: {rollovers_by_date[day_key]} photo(s) re-bucketed into {day_key} "
                f"from another date-named folder using {tz_lbl} EXIF time"
            )
        day_non_imgs: Counter[str] = Counter()
        for sf in src_folders:
            day_non_imgs.update(scan.other_exts_by_dir.get(sf, Counter()))
        if day_non_imgs:
            detail_lines.append(f"  Skipped : non-image files in source folder(s) {dict(day_non_imgs)}")
        if errs:
            for e in errs[:5]:
                detail_lines.append(f"  [ERR] {e['filename']}: {e['error']}")

        if not matched_gpx:
            detail_lines.append("  [!] No matching GPX file found for this date.")
            summary_rows.append(
                (day_key, "<NO GPX>", len(photos), "-", "-", "-", "-", "-", "-", "-")
            )
            detailed_sections.append("\n".join(detail_lines))
            continue

        for g in matched_gpx:
            pts = g["points"]
            if not pts:
                detail_lines.append(f"\n  GPX: {g['name']} -> [ERR] 0 timestamped trackpoints")
                summary_rows.append(
                    (day_key, g["name"], len(photos), 0, "-", "-", "-", "-", "-", "NO_PTS")
                )
                continue

            t0 = pts[0]["time_utc"].astimezone(local_tz)
            t1 = pts[-1]["time_utc"].astimezone(local_tz)
            dist_mi = pts[-1]["cum_mi"]
            eles = [p["ele_ft"] for p in pts if p["ele_ft"] is not None]
            ele_str = f"{eles[0]:,.0f}->{eles[-1]:,.0f}ft" if eles else "no ele"

            res = evaluate_alignment(photos, g, cfg)
            bia_str = f"{len(res['before'])}/{len(res['inside'])}/{len(res['after'])}"

            if res["paired_errs"]:
                med_ft = statistics.median(res["paired_errs"])
                max_ft = max(res["paired_errs"])
                med_str = f"{med_ft:5.1f}ft"
                max_str = f"{max_ft:6.1f}ft"
            else:
                med_ft = None
                med_str = "n/a"
                max_str = "n/a"

            ele_med_str = (
                f"{statistics.median(res['ele_diffs']):+.0f}ft"
                if res["ele_diffs"]
                else "n/a"
            )

            # Build compact status flags for the top summary table
            flags = []
            if res["best_shift"] != 0:
                flags.append(f"SHIFT {res['best_shift']:+d}h?")
            if res["outliers"]:
                flags.append(f"{len(res['outliers'])} out")
            if g["max_gap_min"] >= cfg.alignment.gpx_gap_warn_min:
                flags.append(f"gap {g['max_gap_min']:.0f}m")
            if len(g["dates_local"]) > 1:
                flags.append("multi-day GPX")
            flag_str = ", ".join(flags) if flags else "OK"

            summary_rows.append(
                (
                    day_key,
                    g["name"],
                    len(photos),
                    len(pts),
                    f"{dist_mi:.2f}mi",
                    bia_str,
                    med_str,
                    max_str,
                    ele_med_str,
                    flag_str,
                )
            )

            detail_lines.append(
                f"\n  GPX: {g['name']}  ({len(pts):,} pts, {g['segments']} seg, "
                f"{t0:%H:%M}–{t1:%H:%M} {tz_lbl}, {dist_mi:.2f} mi, {ele_str}, "
                f"max_gap={g['max_gap_min']:.1f}m)"
            )
            detail_lines.append(
                f"    Window  : before={len(res['before'])}, inside={len(res['inside'])}, "
                f"after={len(res['after'])}, no_time={len(res['no_time'])}"
            )
            if res["before"]:
                b0 = res["before"][0]
                detail_lines.append(
                    f"    Earliest: {b0['filename']} ({b0['time_utc'].astimezone(local_tz):%H:%M:%S} {tz_lbl}, "
                    f"{(g['ts'][0] - b0['time_utc'].timestamp()) / 60:.1f}m before GPX)"
                )
            if res["after"]:
                a1 = res["after"][-1]
                detail_lines.append(
                    f"    Latest  : {a1['filename']} ({a1['time_utc'].astimezone(local_tz):%H:%M:%S} {tz_lbl}, "
                    f"+{(a1['time_utc'].timestamp() - g['ts'][-1]) / 60:.1f}m after GPX)"
                )

            if res["paired_errs"]:
                detail_lines.append(
                    f"    Spatial : paired={len(res['paired_errs'])}/{len(res['inside'])}, "
                    f"median={med_ft:.1f}ft, max={max(res['paired_errs']):.1f}ft, "
                    f"off_track_med={statistics.median(res['track_dists']):.1f}ft, "
                    f"ele_diff_med={ele_med_str}"
                )

            # Print clock-shift table only when misalignment is suspected
            if res["best_shift"] != 0 or (med_ft is not None and med_ft > 50.0):
                detail_lines.append("    [!] Clock/TZ shift diagnostic:")
                for hr, (n, med) in sorted(res["shift_results"].items()):
                    mark = " <-- current" if hr == 0 else (" <-- BETTER" if hr == res["best_shift"] else "")
                    detail_lines.append(
                        f"        Shift {hr:+2d}h : matched={n:3d}, median={med:7.1f} ft{mark}"
                    )

            if res["outliers"]:
                max_print = cfg.alignment.max_outliers_per_track
                detail_lines.append(
                    f"    Outliers (> {cfg.alignment.outlier_threshold_ft:.0f} ft): {len(res['outliers'])}"
                )
                for o in res["outliers"][:max_print]:
                    detail_lines.append(
                        f"      - {o['filename']:<28} {o['time_local']:%H:%M:%S} {tz_lbl} | "
                        f"err={o['err_ft']:6.0f}ft | off_trk={o['off_ft']:5.0f}ft | "
                        f"gpx_gap={o['gpx_gap_sec']:4.0f}s | {o['camera']}"
                    )
                if len(res["outliers"]) > max_print:
                    detail_lines.append(
                        f"      ... and {len(res['outliers']) - max_print} more."
                    )

        detailed_sections.append("\n".join(detail_lines))

    # 4. Print compact cross-day summary table first
    print("\nSUMMARY ACROSS ALL DAYS")
    header = (
        f"{'Date':<10} {'GPX File':<36} {'Pics':>4} {'Pts':>6} {'Dist':>7} "
        f"{'B/In/A':>9} {'MedErr':>7} {'MaxErr':>8} {'EleDif':>6}  Status"
    )
    print(header)
    print("-" * len(header))
    for row in summary_rows:
        date_s, gpx_s, pics, pts, dist, bia, med, mx, ele, status = row
        gpx_disp = gpx_s if len(gpx_s) <= 36 else gpx_s[:33] + "..."
        pts_disp = f"{pts:,}" if isinstance(pts, int) else str(pts)
        print(
            f"{date_s:<10} {gpx_disp:<36} {pics:>4} {pts_disp:>6} {dist:>7} "
            f"{bia:>9} {med:>7} {mx:>8} {ele:>6}  {status}"
        )

    # 5. Print detailed per-day sections
    print("\nPER-DAY DETAILS")
    for sec in detailed_sections:
        print(sec)


if __name__ == "__main__":
    main()
