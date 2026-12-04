"""
cairn-log :: GPX-to-Excel & Google Sheets Converter
===================================================

Purpose
-------
Converts all GPX track files in ``data/gpx/`` into a single, clean Microsoft
Excel workbook (``output/gpx_tracks.xlsx``) with one worksheet per GPX file,
plus an optional cross-day ``Summary`` tab and a consolidated ``Waypoints`` tab
(when embedded GPX waypoints are present)—and uploads/converts that workbook
directly into a native **Google Sheet** in your Google Drive account.

Raw GPX XML files are verbose and difficult for LLMs and notebook tools (such as
Gemini sources) to parse accurately at scale. Converting each track into a flat,
Row-1-header worksheet and pushing it to Google Sheets makes every coordinate,
timestamp, mileage marker, and smoothed elevation metric immediately readable by
Gemini, Google Sheets, Excel, and pandas.

Design Notes for AI & Google Sheets Compatibility
-------------------------------------------------
- **Flat tabular sheets:** Every worksheet puts column headers strictly in
  Row 1 with data starting in Row 2 (no merged title banners above Row 1) so
  Google Sheets, pandas, and AI source parsers ingest every sheet cleanly.
- **Pre-computed values (no uncached formulas):** ``openpyxl`` does not evaluate
  Excel formulas on save, leaving formula cells with empty cached values until
  re-saved in Excel. Writing pre-computed numeric values guarantees that AI
  parsers and Google Sheets read every metric immediately without blank cells.
- **In-place Google Sheet updates:** On subsequent runs, the script finds the
  previously uploaded Google Sheet by title (or ``--sheet-id``) and updates its
  contents in place via Google Drive API v3—preserving the same Sheet URL so
  bookmarks and Gemini notebook sources never break.
- **Least-privilege OAuth scope:** Requests only ``drive.file``, restricting
  API access strictly to files and folders created by this script.
- **Metric parity:** 2D Haversine mileage, 5-point rolling elevation smoothing,
  and 12 ft hysteresis deadband climb/descent match ``export_units.py`` and
  ``check_alignment.py`` so stats agree across all ``cairn-log`` artifacts.

Directory Layout
----------------
Expected inputs::

    cairn-log/
    ├── gpx_to_excel.py
    ├── credentials/
    │   ├── client_secret.json              # One-time OAuth Desktop JSON from Google Cloud
    │   └── token.json                      # Auto-generated & refreshed after first sign-in
    └── data/
        └── gpx/
            ├── onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx
            ├── onx-20261123-santa-maria-spring-to-hermit-creek-camp.gpx
            └── ...

Generated outputs::

    output/
    └── gpx_tracks.xlsx                     # Local Excel workbook
    Google Drive -> <sheet_title>           # Native multi-tab Google Sheet

Workbook Structure
------------------
1. ``Summary`` *(included by default; omit with ``--no-summary``)*:
   One row per GPX file with day number, local date, sheet name, route title,
   point/segment counts, local time window, total/moving/stopped durations,
   rest percentage, 2D and 3D distances, elevation stats, smoothed climb/loss,
   and overall/moving speeds.
2. **One worksheet per GPX file** *(ordered chronologically by track start)*:
   Named ``D01_2026-11-22_<RouteSlug>`` (sanitized and word-boundary truncated
   within Excel's 31-character sheet-name limit, with automatic deduplication if
   multiple GPX files share a date). Contains 21 per-trackpoint columns covering
   timestamps (MST & UTC), coordinates, raw/smoothed elevation, 2D/3D step and
   cumulative distances, net elevation change, smoothed gain/loss, step speed,
   grade %, and moving status.
3. ``Waypoints`` *(auto-created only if at least one GPX contains ``<wpt>``)*:
   Consolidated table of embedded GPX waypoints with source file, name,
   coordinates, elevation, and description.

Pipeline Stages
---------------
1. **GPX Discovery & Parsing:**
   Loads every ``.gpx`` file in ``data/gpx/``, extracts all trackpoints (with
   segment numbers) and embedded waypoints, and sorts tracks chronologically.
2. **Geospatial Telemetry & Elevation Smoothing:**
   Computes 2D Haversine and 3D slope-adjusted step/cumulative distances,
   centered rolling-average elevation, hysteresis-deadband climb/descent,
   instantaneous step speed, noise-filtered grade %, and moving vs. rest flags.
3. **Excel Workbook Assembly:**
   Writes all tabs with ``openpyxl``, applies header styling, numeric formats,
   frozen header panes (``A2``), AutoFilters, and auto-fitted column widths, and
   saves to ``output/gpx_tracks.xlsx``.
4. **Google Drive Upload & Sheet Conversion:**
   Authenticates via OAuth 2.0 (``drive.file`` scope), optionally resolves or
   creates a destination Drive folder, and uploads the ``.xlsx`` with target
   MIME type ``application/vnd.google-apps.spreadsheet``—either updating an
   existing matching Google Sheet in place or creating a new one—then prints
   the clickable Google Sheets URL.

Dependencies
------------
Install in your PyCharm virtual environment::

    pip install gpxpy openpyxl google-api-python-client google-auth-httplib2 google-auth-oauthlib

(The ``google-*`` packages are only required when uploading; ``--local-only``
works with just ``gpxpy`` and ``openpyxl``.)

One-Time Google Cloud Setup (For Google Sheets Upload)
------------------------------------------------------
1. Open Google Cloud Console (https://console.cloud.google.com/) and create
   (or select) a personal project (e.g., ``cairn-log``).
2. Enable the **Google Drive API** under *APIs & Services -> Library*.
3. Configure the *OAuth consent screen* as **External** (Testing mode) and add
   your own Google email under *Test users*.
4. Go to *APIs & Services -> Credentials -> Create Credentials -> OAuth client
   ID*, choose **Desktop app**, and download the JSON file.
5. Save that JSON file as ``credentials/client_secret.json`` inside your
   ``cairn-log/`` project folder (and add ``credentials/`` to ``.gitignore``).
6. On the first upload run, a browser window opens once for you to approve
   access; the resulting token is cached in ``credentials/token.json`` and
   refreshed automatically on future runs.

Usage Examples
--------------
Build ``output/gpx_tracks.xlsx`` AND upload/convert to Google Sheets::

    python gpx_to_excel.py

Give the Google Sheet a custom title and place it in a Drive folder::

    python gpx_to_excel.py --sheet-title "Grand Canyon 2026 GPX Tracks" --drive-folder "cairn-log"

Build the local Excel file only (skip Google Drive upload)::

    python gpx_to_excel.py --local-only

Upload an existing ``output/gpx_tracks.xlsx`` without rebuilding from GPX::

    python gpx_to_excel.py --upload-only --sheet-title "Grand Canyon 2026 GPX Tracks"

Force creating a brand-new Google Sheet instead of updating in place::

    python gpx_to_excel.py --force-new
"""

from __future__ import annotations

import argparse
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import gpxpy
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet


# =============================================================================
# Configuration Constants
# =============================================================================

# Default local input/output paths (relative to the cairn-log project root)
GPX_DIR = Path("data/gpx")
OUTPUT_XLSX = Path("output/gpx_tracks.xlsx")

# Google Drive OAuth 2.0 credential/token paths (keep credentials/ out of git!)
CREDENTIALS_PATH = Path("credentials/client_secret.json")
TOKEN_PATH = Path("credentials/token.json")

# Least-privilege Drive scope: can create files/folders and update files this app created
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]

# Optional default Drive destination folder name (None = My Drive root)
DEFAULT_DRIVE_FOLDER: str | None = None

# MIME types used for Drive API v3 .xlsx -> Google Sheet conversion
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
GSHEET_MIME = "application/vnd.google-apps.spreadsheet"
FOLDER_MIME = "application/vnd.google-apps.folder"

# Arizona does not observe Daylight Saving Time (year-round MST = UTC-7).
AZ_TZ = timezone(timedelta(hours=-7))

# --- Elevation Smoothing & Grade Filtering (matches export_units.py) ---
ELE_SMOOTH_WINDOW = 5          # Centered rolling-average window (trackpoints)
ELE_DEADBAND_FT = 12.0         # Hysteresis deadband (ft) to reject GPS chatter
MIN_GRADE_STEP_FT = 15.0       # Skip grade % on steps shorter than this (ft)
MAX_ABS_GRADE_PCT = 100.0      # Clamp extreme outlier grades for readability

# --- Moving vs. Stopped Classification ---
MOVING_MIN_SPEED_MPH = 0.25    # Steps slower than this count as stationary rest
MAX_MOVING_GAP_SEC = 300.0     # Gaps > 5 min are treated as stopped/paused

# --- Excel Formatting Constants ---
EXCEL_MAX_SHEET_NAME = 31
INVALID_SHEET_CHARS_RE = re.compile(r"[\[\]:*?/\\]")

HEADER_FILL = PatternFill(start_color="1F3347", end_color="1F3347", fill_type="solid")
HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
BODY_FONT = Font(name="Calibri", size=11)
HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)


# =============================================================================
# Geospatial & Formatting Helpers
# =============================================================================

def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle 2D distance in meters between two WGS84 coordinates."""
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


def extract_date_str(name: str) -> str | None:
    """Extract a validated ``YYYY-MM-DD`` date string from a filename, if present."""
    m = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})", name)
    if not m:
        return None
    y, mo, d = m.groups()
    try:
        datetime(int(y), int(mo), int(d))
        return f"{y}-{mo}-{d}"
    except ValueError:
        return None


def pretty_route_title(gpx_filename: str) -> str:
    """Derive a readable route title from an OnX or generic GPX filename.

    Example:
        ``'onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx'``
        -> ``'Hermit Rest TH to Santa Maria Spring'``
    """
    stem = Path(gpx_filename).stem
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


def format_hhmmss(seconds: float) -> str:
    """Format a non-negative duration in seconds as ``HH:MM:SS``."""
    total_sec = int(round(max(0.0, seconds)))
    hours, rem = divmod(total_sec, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def escape_drive_query_value(value: str) -> str:
    """Escape backslashes and single quotes for Google Drive API ``q`` string literals."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def make_sheet_name(
    day_index: int,
    date_str: str | None,
    route_title: str,
    used_lower: set[str],
) -> str:
    """Build a clean, word-aligned, unique Excel worksheet name (<= 31 chars).

    Format example: ``D01_2026-11-22_Hermit_Rest_TH``. Strips illegal Excel
    sheet characters, appends whole words from ``route_title`` while staying
    within 31 characters, drops any dangling ``_to`` suffix, and appends
    ``_2``, ``_3``, etc. if a case-insensitive collision occurs.

    Args:
        day_index: 1-based ordinal index of the GPX file in chronological order.
        date_str: Local date ``YYYY-MM-DD`` (or ``None`` if undated).
        route_title: Human-readable route label derived from the filename.
        used_lower: Set of lowercased sheet names already assigned in the
            workbook (mutated in place to register the returned name).

    Returns:
        Unique Excel-safe worksheet name.
    """
    prefix = f"D{day_index:02d}_{date_str}" if date_str else f"D{day_index:02d}"
    clean_title = INVALID_SHEET_CHARS_RE.sub("", route_title)
    words = [w for w in re.split(r"\s+", clean_title.strip()) if w]

    # Add complete words until adding another would exceed Excel's 31-char limit
    parts = [prefix]
    cur_len = len(prefix)
    for w in words:
        needed = 1 + len(w)
        if cur_len + needed <= EXCEL_MAX_SHEET_NAME:
            parts.append(w)
            cur_len += needed
        else:
            break

    # Avoid ending on a dangling connector word such as "..._to"
    if len(parts) > 1 and parts[-1].lower() == "to":
        parts.pop()

    base = "_".join(parts)[:EXCEL_MAX_SHEET_NAME].strip("'").rstrip("_")

    # Guarantee case-insensitive uniqueness required by Excel
    final_name = base
    suffix_num = 2
    while final_name.lower() in used_lower or not final_name:
        suffix = f"_{suffix_num}"
        final_name = f"{base[: EXCEL_MAX_SHEET_NAME - len(suffix)].rstrip('_')}{suffix}"
        suffix_num += 1

    used_lower.add(final_name.lower())
    return final_name


# =============================================================================
# GPX Parsing & Per-Point Telemetry Computation
# =============================================================================

def parse_gpx_track(gpx_path: Path) -> dict:
    """Parse one GPX file and enrich every trackpoint with trail telemetry.

    Computes 2D and 3D step/cumulative distances, centered rolling-average
    elevation, hysteresis-deadband climb and descent, instantaneous step speed,
    noise-filtered grade percentage, and moving/rest classification.

    Args:
        gpx_path: Path to the ``.gpx`` file.

    Returns:
        Dictionary containing enriched ``points``, embedded ``waypoints``,
        route metadata, and rolled-up summary statistics for the track.
    """
    with gpx_path.open("r", encoding="utf-8", errors="replace") as f:
        gpx = gpxpy.parse(f)

    # 1. Extract embedded GPX waypoints (<wpt>), if any
    waypoints = []
    for wpt in gpx.waypoints:
        waypoints.append(
            {
                "source_file": gpx_path.name,
                "name": (wpt.name or "").strip(),
                "lat": wpt.latitude,
                "lon": wpt.longitude,
                "ele_m": wpt.elevation,
                "ele_ft": m_to_ft(wpt.elevation) if wpt.elevation is not None else None,
                "description": (wpt.description or wpt.comment or "").strip(),
            }
        )

    # 2. Extract trackpoints across all tracks and segments
    pts: list[dict] = []
    seg_counter = 0
    for track in gpx.tracks:
        for seg in track.segments:
            seg_counter += 1
            for pt in seg.points:
                dt_utc = None
                if pt.time is not None:
                    dt_utc = (
                        pt.time.astimezone(timezone.utc)
                        if pt.time.tzinfo
                        else pt.time.replace(tzinfo=timezone.utc)
                    )
                pts.append(
                    {
                        "segment": seg_counter,
                        "time_utc": dt_utc,
                        "time_mst": dt_utc.astimezone(AZ_TZ) if dt_utc else None,
                        "ts": dt_utc.timestamp() if dt_utc else None,
                        "lat": pt.latitude,
                        "lon": pt.longitude,
                        "ele_m": pt.elevation,
                        "ele_ft": m_to_ft(pt.elevation) if pt.elevation is not None else None,
                    }
                )

    # Sort chronologically if all points carry timestamps; otherwise keep file order
    if pts and all(p["ts"] is not None for p in pts):
        pts.sort(key=lambda p: p["ts"])

    # 3. Centered rolling average over raw elevation (ft) to damp canyon GPS bounce
    raw_eles = [p["ele_ft"] for p in pts]
    half = ELE_SMOOTH_WINDOW // 2
    for i, pt in enumerate(pts):
        lo = max(0, i - half)
        hi = min(len(pts), i + half + 1)
        window_vals = [e for e in raw_eles[lo:hi] if e is not None]
        pt["smooth_ele_ft"] = (sum(window_vals) / len(window_vals)) if window_vals else None

    # 4. Walk sequentially to integrate distance, climb/loss, speed, grade, and moving time
    start_ts = next((p["ts"] for p in pts if p["ts"] is not None), None)
    start_ele = next((p["ele_ft"] for p in pts if p["ele_ft"] is not None), None)
    anchor_ele = next((p["smooth_ele_ft"] for p in pts if p["smooth_ele_ft"] is not None), None)

    cum_2d_m = 0.0
    cum_3d_m = 0.0
    cum_gain_ft = 0.0
    cum_loss_ft = 0.0
    moving_sec = 0.0
    stopped_sec = 0.0

    for i, pt in enumerate(pts):
        pt["point_index"] = i + 1
        pt["elapsed_min"] = (
            (pt["ts"] - start_ts) / 60.0
            if (pt["ts"] is not None and start_ts is not None)
            else None
        )
        pt["net_ele_ft"] = (
            (pt["ele_ft"] - start_ele)
            if (pt["ele_ft"] is not None and start_ele is not None)
            else None
        )

        # Hysteresis deadband integration on smoothed elevation (parity with export_units.py)
        s_ele = pt["smooth_ele_ft"]
        if s_ele is not None and anchor_ele is not None:
            diff_anchor = s_ele - anchor_ele
            if diff_anchor >= ELE_DEADBAND_FT:
                cum_gain_ft += diff_anchor
                anchor_ele = s_ele
            elif diff_anchor <= -ELE_DEADBAND_FT:
                cum_loss_ft += -diff_anchor
                anchor_ele = s_ele

        if i == 0:
            pt["step_sec"] = 0.0 if pt["ts"] is not None else None
            pt["step_2d_ft"] = 0.0
            pt["step_3d_ft"] = 0.0
            pt["step_speed_mph"] = None
            pt["step_grade_pct"] = None
            pt["moving"] = False
        else:
            prev = pts[i - 1]
            step_2d_m = haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            step_2d_ft = m_to_ft(step_2d_m)

            # Use smoothed elevation delta for 3D distance & grade to avoid jitter inflation
            if pt["smooth_ele_ft"] is not None and prev["smooth_ele_ft"] is not None:
                dele_ft = pt["smooth_ele_ft"] - prev["smooth_ele_ft"]
                dele_m = dele_ft / 3.28084
            else:
                dele_ft = 0.0
                dele_m = 0.0

            step_3d_m = math.hypot(step_2d_m, dele_m)
            step_3d_ft = m_to_ft(step_3d_m)
            cum_2d_m += step_2d_m
            cum_3d_m += step_3d_m

            step_sec = (
                max(0.0, pt["ts"] - prev["ts"])
                if (pt["ts"] is not None and prev["ts"] is not None)
                else None
            )

            # Instantaneous horizontal speed (mph) and moving/rest classification
            if step_sec is not None and step_sec > 0.0:
                speed_mph = m_to_mi(step_2d_m) / (step_sec / 3600.0)
                is_moving = (speed_mph >= MOVING_MIN_SPEED_MPH) and (step_sec <= MAX_MOVING_GAP_SEC)
                if is_moving:
                    moving_sec += step_sec
                else:
                    stopped_sec += step_sec
            else:
                speed_mph = None
                is_moving = False

            # Suppress grade % on very short steps where GPS noise dominates
            if step_2d_ft >= MIN_GRADE_STEP_FT:
                raw_grade = (dele_ft / step_2d_ft) * 100.0
                grade_pct = max(-MAX_ABS_GRADE_PCT, min(MAX_ABS_GRADE_PCT, raw_grade))
            else:
                grade_pct = None

            pt["step_sec"] = step_sec
            pt["step_2d_ft"] = step_2d_ft
            pt["step_3d_ft"] = step_3d_ft
            pt["step_speed_mph"] = speed_mph
            pt["step_grade_pct"] = grade_pct
            pt["moving"] = is_moving

        pt["cum_2d_mi"] = m_to_mi(cum_2d_m)
        pt["cum_3d_mi"] = m_to_mi(cum_3d_m)
        pt["cum_gain_ft"] = cum_gain_ft
        pt["cum_loss_ft"] = cum_loss_ft

    # 5. Roll up track-level summary metrics
    first_dt = next((p["time_mst"] for p in pts if p["time_mst"] is not None), None)
    last_dt = next((p["time_mst"] for p in reversed(pts) if p["time_mst"] is not None), None)
    date_mst = first_dt.strftime("%Y-%m-%d") if first_dt else extract_date_str(gpx_path.name)

    total_sec = (
        (last_dt - first_dt).total_seconds()
        if (first_dt is not None and last_dt is not None)
        else None
    )
    total_2d_mi = m_to_mi(cum_2d_m)
    total_3d_mi = m_to_mi(cum_3d_m)

    all_eles = [p["ele_ft"] for p in pts if p["ele_ft"] is not None]
    end_ele = all_eles[-1] if all_eles else None
    net_ele = (end_ele - start_ele) if (start_ele is not None and end_ele is not None) else None

    overall_mph = (total_2d_mi / (total_sec / 3600.0)) if (total_sec and total_sec > 0) else None
    moving_mph = (total_2d_mi / (moving_sec / 3600.0)) if moving_sec > 0 else None
    rest_pct = (stopped_sec / total_sec) if (total_sec and total_sec > 0) else None

    return {
        "path": gpx_path,
        "filename": gpx_path.name,
        "route_title": pretty_route_title(gpx_path.name),
        "date_mst": date_mst,
        "sort_ts": start_ts if start_ts is not None else float("inf"),
        "segments": seg_counter,
        "points": pts,
        "waypoints": waypoints,
        "start_mst": first_dt,
        "end_mst": last_dt,
        "duration_sec": total_sec,
        "moving_sec": moving_sec if total_sec is not None else None,
        "stopped_sec": stopped_sec if total_sec is not None else None,
        "rest_pct": rest_pct,
        "total_2d_mi": total_2d_mi,
        "total_3d_mi": total_3d_mi,
        "start_ele_ft": start_ele,
        "end_ele_ft": end_ele,
        "min_ele_ft": min(all_eles) if all_eles else None,
        "max_ele_ft": max(all_eles) if all_eles else None,
        "net_ele_ft": net_ele,
        "cum_gain_ft": cum_gain_ft,
        "cum_loss_ft": cum_loss_ft,
        "overall_mph": overall_mph,
        "moving_mph": moving_mph,
    }


# =============================================================================
# Excel Worksheet Formatting & Population
# =============================================================================

def style_and_finalize_sheet(
    ws: Worksheet,
    col_formats: list[str | None],
    min_width: int = 10,
    max_width: int = 38,
) -> None:
    """Apply header styling, number formats, freeze panes, AutoFilter, and column widths.

    Args:
        ws: Target ``openpyxl`` worksheet (headers assumed in Row 1).
        col_formats: Number-format string per column (or ``None`` for general/text).
        min_width: Minimum column character width.
        max_width: Maximum column character width to prevent over-wide columns.
    """
    max_row = ws.max_row
    max_col = ws.max_column

    # Style Row 1 headers
    ws.row_dimensions[1].height = 24
    for col_idx in range(1, max_col + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = HEADER_ALIGN

    # Apply body font and explicit number formats across data rows
    for row_idx in range(2, max_row + 1):
        for col_idx, num_fmt in enumerate(col_formats, start=1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.font = BODY_FONT
            if num_fmt and cell.value is not None:
                cell.number_format = num_fmt

    # Auto-fit column widths based on header + sampled cell lengths
    for col_idx in range(1, max_col + 1):
        col_letter = get_column_letter(col_idx)
        longest = len(str(ws.cell(row=1, column=col_idx).value or ""))
        step = max(1, (max_row - 1) // 250)
        for row_idx in range(2, max_row + 1, step):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is None:
                continue
            text_len = len(f"{val:.4f}") if isinstance(val, float) else len(str(val))
            if text_len > longest:
                longest = text_len
        ws.column_dimensions[col_letter].width = max(min_width, min(max_width, longest + 3))

    # Freeze Row 1 and enable AutoFilter across the full data range
    ws.freeze_panes = "A2"
    if max_row >= 1 and max_col >= 1:
        ws.auto_filter.ref = f"A1:{get_column_letter(max_col)}{max_row}"


def populate_track_sheet(ws: Worksheet, track: dict) -> None:
    """Write all enriched trackpoints for one GPX file into a flat tabular sheet."""
    headers = [
        "Point_Index",
        "Segment",
        "Time_MST",
        "Time_UTC",
        "Elapsed_Min",
        "Step_Sec",
        "Latitude",
        "Longitude",
        "Elevation_m",
        "Elevation_ft",
        "Smooth_Ele_ft",
        "Step_Dist_2D_ft",
        "Step_Dist_3D_ft",
        "Cum_Dist_2D_mi",
        "Cum_Dist_3D_mi",
        "Net_Ele_Change_ft",
        "Cum_Gain_ft",
        "Cum_Loss_ft",
        "Step_Speed_mph",
        "Step_Grade_pct",
        "Moving",
    ]
    col_formats = [
        "0",                      # Point_Index
        "0",                      # Segment
        None,                     # Time_MST
        None,                     # Time_UTC
        "0.00",                   # Elapsed_Min
        "0.0",                    # Step_Sec
        "0.000000",               # Latitude
        "0.000000",               # Longitude
        "0.0",                    # Elevation_m
        "#,##0.0",                # Elevation_ft
        "#,##0.0",                # Smooth_Ele_ft
        "#,##0.0",                # Step_Dist_2D_ft
        "#,##0.0",                # Step_Dist_3D_ft
        "0.000",                  # Cum_Dist_2D_mi
        "0.000",                  # Cum_Dist_3D_mi
        "+#,##0.0;-#,##0.0;0.0",  # Net_Ele_Change_ft
        "#,##0.0",                # Cum_Gain_ft
        "#,##0.0",                # Cum_Loss_ft
        "0.00",                   # Step_Speed_mph
        "0.0",                    # Step_Grade_pct
        None,                     # Moving
    ]

    ws.append(headers)

    for pt in track["points"]:
        ws.append(
            [
                pt["point_index"],
                pt["segment"],
                pt["time_mst"].strftime("%Y-%m-%d %H:%M:%S") if pt["time_mst"] else None,
                pt["time_utc"].strftime("%Y-%m-%dT%H:%M:%SZ") if pt["time_utc"] else None,
                round(pt["elapsed_min"], 3) if pt["elapsed_min"] is not None else None,
                round(pt["step_sec"], 2) if pt["step_sec"] is not None else None,
                round(pt["lat"], 6),
                round(pt["lon"], 6),
                round(pt["ele_m"], 2) if pt["ele_m"] is not None else None,
                round(pt["ele_ft"], 1) if pt["ele_ft"] is not None else None,
                round(pt["smooth_ele_ft"], 1) if pt["smooth_ele_ft"] is not None else None,
                round(pt["step_2d_ft"], 1),
                round(pt["step_3d_ft"], 1),
                round(pt["cum_2d_mi"], 4),
                round(pt["cum_3d_mi"], 4),
                round(pt["net_ele_ft"], 1) if pt["net_ele_ft"] is not None else None,
                round(pt["cum_gain_ft"], 1),
                round(pt["cum_loss_ft"], 1),
                round(pt["step_speed_mph"], 2) if pt["step_speed_mph"] is not None else None,
                round(pt["step_grade_pct"], 1) if pt["step_grade_pct"] is not None else None,
                pt["moving"],
            ]
        )

    style_and_finalize_sheet(ws, col_formats)


def populate_summary_sheet(ws: Worksheet, tracks_with_names: list[tuple[str, dict]]) -> None:
    """Write a cross-day summary table with one row per GPX worksheet."""
    headers = [
        "Day",
        "Date_MST",
        "Sheet_Name",
        "Route_Title",
        "GPX_Filename",
        "Trackpoints",
        "Segments",
        "Start_MST",
        "End_MST",
        "Duration_HHMMSS",
        "Duration_Hrs",
        "Moving_Hrs",
        "Stopped_Hrs",
        "Rest_Pct",
        "Dist_2D_mi",
        "Dist_3D_mi",
        "Start_Ele_ft",
        "End_Ele_ft",
        "Min_Ele_ft",
        "Max_Ele_ft",
        "Net_Ele_ft",
        "Smoothed_Gain_ft",
        "Smoothed_Loss_ft",
        "Overall_Speed_mph",
        "Moving_Speed_mph",
        "Waypoints",
    ]
    col_formats = [
        "0",                  # Day
        None,                 # Date_MST
        None,                 # Sheet_Name
        None,                 # Route_Title
        None,                 # GPX_Filename
        "#,##0",              # Trackpoints
        "0",                  # Segments
        None,                 # Start_MST
        None,                 # End_MST
        None,                 # Duration_HHMMSS
        "0.00",               # Duration_Hrs
        "0.00",               # Moving_Hrs
        "0.00",               # Stopped_Hrs
        "0.0%",               # Rest_Pct
        "0.00",               # Dist_2D_mi
        "0.00",               # Dist_3D_mi
        "#,##0",              # Start_Ele_ft
        "#,##0",              # End_Ele_ft
        "#,##0",              # Min_Ele_ft
        "#,##0",              # Max_Ele_ft
        "+#,##0;-#,##0;0",    # Net_Ele_ft
        "#,##0",              # Smoothed_Gain_ft
        "#,##0",              # Smoothed_Loss_ft
        "0.00",               # Overall_Speed_mph
        "0.00",               # Moving_Speed_mph
        "0",                  # Waypoints
    ]

    ws.append(headers)

    for idx, (sheet_name, trk) in enumerate(tracks_with_names, start=1):
        dur_sec = trk["duration_sec"]
        ws.append(
            [
                idx,
                trk["date_mst"],
                sheet_name,
                trk["route_title"],
                trk["filename"],
                len(trk["points"]),
                trk["segments"],
                trk["start_mst"].strftime("%H:%M:%S") if trk["start_mst"] else None,
                trk["end_mst"].strftime("%H:%M:%S") if trk["end_mst"] else None,
                format_hhmmss(dur_sec) if dur_sec is not None else None,
                round(dur_sec / 3600.0, 2) if dur_sec is not None else None,
                round(trk["moving_sec"] / 3600.0, 2) if trk["moving_sec"] is not None else None,
                round(trk["stopped_sec"] / 3600.0, 2) if trk["stopped_sec"] is not None else None,
                round(trk["rest_pct"], 4) if trk["rest_pct"] is not None else None,
                round(trk["total_2d_mi"], 2),
                round(trk["total_3d_mi"], 2),
                round(trk["start_ele_ft"]) if trk["start_ele_ft"] is not None else None,
                round(trk["end_ele_ft"]) if trk["end_ele_ft"] is not None else None,
                round(trk["min_ele_ft"]) if trk["min_ele_ft"] is not None else None,
                round(trk["max_ele_ft"]) if trk["max_ele_ft"] is not None else None,
                round(trk["net_ele_ft"]) if trk["net_ele_ft"] is not None else None,
                round(trk["cum_gain_ft"]),
                round(trk["cum_loss_ft"]),
                round(trk["overall_mph"], 2) if trk["overall_mph"] is not None else None,
                round(trk["moving_mph"], 2) if trk["moving_mph"] is not None else None,
                len(trk["waypoints"]),
            ]
        )

    style_and_finalize_sheet(ws, col_formats, max_width=44)


def populate_waypoints_sheet(ws: Worksheet, waypoints: list[dict]) -> None:
    """Write all embedded GPX waypoints across the trip into a consolidated tab."""
    headers = [
        "Source_GPX",
        "Waypoint_Name",
        "Latitude",
        "Longitude",
        "Elevation_m",
        "Elevation_ft",
        "Description",
    ]
    col_formats = [
        None,        # Source_GPX
        None,        # Waypoint_Name
        "0.000000",  # Latitude
        "0.000000",  # Longitude
        "0.0",       # Elevation_m
        "#,##0.0",   # Elevation_ft
        None,        # Description
    ]

    ws.append(headers)
    for w in waypoints:
        ws.append(
            [
                w["source_file"],
                w["name"],
                round(w["lat"], 6),
                round(w["lon"], 6),
                round(w["ele_m"], 2) if w["ele_m"] is not None else None,
                round(w["ele_ft"], 1) if w["ele_ft"] is not None else None,
                w["description"] or None,
            ]
        )

    style_and_finalize_sheet(ws, col_formats, max_width=48)


def convert_gpx_dir_to_excel(
    gpx_dir: Path,
    output_xlsx: Path,
    include_summary: bool = True,
) -> Path:
    """Convert all ``.gpx`` files in ``gpx_dir`` into one multi-sheet Excel workbook.

    Args:
        gpx_dir: Directory containing ``.gpx`` track files.
        output_xlsx: Destination ``.xlsx`` workbook path.
        include_summary: If ``True``, places a ``Summary`` worksheet first.

    Returns:
        Path to the written Excel workbook.
    """
    if not gpx_dir.exists():
        raise FileNotFoundError(f"GPX directory not found: {gpx_dir.resolve()}")

    gpx_files = sorted(gpx_dir.glob("*.gpx"))
    if not gpx_files:
        raise FileNotFoundError(f"No .gpx files found in: {gpx_dir.resolve()}")

    # Parse every GPX file and sort tracks chronologically by first timestamp
    tracks = [parse_gpx_track(gf) for gf in gpx_files]
    tracks.sort(key=lambda t: (t["sort_ts"], t["filename"]))

    wb = Workbook()
    # Remove the default blank sheet so we create named tabs in exact order
    wb.remove(wb.active)

    used_sheet_names: set[str] = set()
    if include_summary:
        used_sheet_names.add("summary")

    all_waypoints = [w for trk in tracks for w in trk["waypoints"]]
    if all_waypoints:
        used_sheet_names.add("waypoints")

    # Assign Excel-safe, unique worksheet names up front
    tracks_with_names: list[tuple[str, dict]] = []
    for idx, trk in enumerate(tracks, start=1):
        sname = make_sheet_name(idx, trk["date_mst"], trk["route_title"], used_sheet_names)
        tracks_with_names.append((sname, trk))

    # 1. Leading Summary tab
    if include_summary:
        ws_sum = wb.create_sheet(title="Summary")
        populate_summary_sheet(ws_sum, tracks_with_names)

    # 2. One worksheet per GPX track
    for sname, trk in tracks_with_names:
        ws = wb.create_sheet(title=sname)
        populate_track_sheet(ws, trk)

    # 3. Consolidated Waypoints tab (only if any GPX contained <wpt> elements)
    if all_waypoints:
        ws_wpt = wb.create_sheet(title="Waypoints")
        populate_waypoints_sheet(ws_wpt, all_waypoints)

    output_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_xlsx)

    # Console report for Stage 1 (Excel build)
    print("=" * 96)
    print(f"CAIRN-LOG :: GPX-TO-EXCEL CONVERTER  ({len(tracks_with_names)} GPX file(s))")
    print("=" * 96)
    if include_summary:
        print("  [TAB] Summary")
    for sname, trk in tracks_with_names:
        dur_s = format_hhmmss(trk["duration_sec"]) if trk["duration_sec"] is not None else "n/a"
        print(
            f"  [TAB] {sname:<31} | {len(trk['points']):5,} pts | "
            f"{trk['total_2d_mi']:5.2f} mi (3D {trk['total_3d_mi']:5.2f}) | "
            f"+{trk['cum_gain_ft']:,.0f}/-{trk['cum_loss_ft']:,.0f} ft | {dur_s}"
        )
    if all_waypoints:
        print(f"  [TAB] Waypoints ({len(all_waypoints)} embedded GPX waypoint(s))")
    print(f"\nSaved Excel workbook -> {output_xlsx.resolve()}")
    return output_xlsx


# =============================================================================
# Google Drive API v3 Authentication & Google Sheets Upload/Conversion
# =============================================================================

def get_drive_service(
    credentials_path: Path = CREDENTIALS_PATH,
    token_path: Path = TOKEN_PATH,
) -> Any:
    """Authenticate via OAuth 2.0 (``drive.file`` scope) and return a Drive v3 client.

    Lazily imports ``google-auth`` and ``google-api-python-client`` so local-only
    runs (``--local-only``) work without Google API packages installed.

    On first run, launches a local loopback OAuth consent flow in your browser
    and caches the refreshable token to ``token_path``. Subsequent runs refresh
    silently without browser prompts.

    Args:
        credentials_path: Path to the downloaded OAuth Desktop App client JSON.
        token_path: Path where the authorized user token JSON is cached.

    Returns:
        Authorized ``googleapiclient`` Drive v3 service resource.
    """
    try:
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise ImportError(
            "Google Drive upload requires Google API libraries. Install them with:\n"
            "  pip install google-api-python-client google-auth-httplib2 google-auth-oauthlib"
        ) from exc

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), DRIVE_SCOPES)

    if not creds or not creds.valid:
        refreshed = False
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                refreshed = True
            except RefreshError:
                # Token was revoked or expired beyond refresh (e.g., 7-day Testing cap);
                # fall through to fresh browser sign-in below.
                creds = None

        if not refreshed:
            if not credentials_path.exists():
                raise FileNotFoundError(
                    f"Google OAuth credentials file not found: {credentials_path.resolve()}\n\n"
                    "One-time setup to enable Google Sheets upload:\n"
                    "  1. Open https://console.cloud.google.com/ and enable the Google Drive API.\n"
                    "  2. Configure OAuth consent screen (External / Testing) and add your Gmail as a Test user.\n"
                    "  3. Create Credentials -> OAuth client ID -> Application type: Desktop app.\n"
                    f"  4. Download the JSON and save it to: {credentials_path}\n"
                    "  (Tip: Run with --local-only anytime to skip uploading.)"
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), DRIVE_SCOPES)
            creds = flow.run_local_server(port=0)

        # Persist token for silent re-use on future runs
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("drive", "v3", credentials=creds)


def find_or_create_drive_folder(service: Any, folder_name: str) -> str:
    """Return the Drive folder ID for ``folder_name`` (creating it if absent).

    Note: Under the ``drive.file`` scope, only folders previously created by
    this script are visible to ``files().list()``. To upload into a folder you
    created manually in the Drive web UI, pass its folder ID via
    ``--drive-folder-id``.
    """
    escaped = escape_drive_query_value(folder_name)
    query = (
        f"name = '{escaped}' and mimeType = '{FOLDER_MIME}' "
        f"and 'root' in parents and trashed = false"
    )
    resp = (
        service.files()
        .list(q=query, spaces="drive", fields="files(id, name)", pageSize=5)
        .execute()
    )
    matches = resp.get("files", [])
    if matches:
        return matches[0]["id"]

    created = (
        service.files()
        .create(
            body={"name": folder_name, "mimeType": FOLDER_MIME},
            fields="id, name",
        )
        .execute()
    )
    print(f"  [DRIVE] Created folder '{created['name']}' (id={created['id']})")
    return created["id"]


def find_existing_google_sheet(
    service: Any,
    sheet_title: str,
    parent_folder_id: str | None = None,
) -> dict | None:
    """Locate the most recently modified non-trashed Google Sheet matching ``sheet_title``."""
    escaped = escape_drive_query_value(sheet_title)
    clauses = [
        f"name = '{escaped}'",
        f"mimeType = '{GSHEET_MIME}'",
        "trashed = false",
    ]
    if parent_folder_id:
        clauses.append(f"'{escape_drive_query_value(parent_folder_id)}' in parents")
    else:
        clauses.append("'root' in parents")

    resp = (
        service.files()
        .list(
            q=" and ".join(clauses),
            spaces="drive",
            orderBy="modifiedTime desc",
            fields="files(id, name, webViewLink)",
            pageSize=5,
        )
        .execute()
    )
    matches = resp.get("files", [])
    return matches[0] if matches else None


def upload_xlsx_to_google_sheet(
    xlsx_path: Path,
    sheet_title: str | None = None,
    drive_folder: str | None = DEFAULT_DRIVE_FOLDER,
    drive_folder_id: str | None = None,
    existing_sheet_id: str | None = None,
    force_new: bool = False,
    credentials_path: Path = CREDENTIALS_PATH,
    token_path: Path = TOKEN_PATH,
    service: Any = None,
) -> dict:
    """Upload a local ``.xlsx`` workbook to Google Drive and convert it to a Google Sheet.

    Uses Google Drive API v3's native server-side import conversion: passing
    source media MIME ``XLSX_MIME`` into a target file with MIME
    ``GSHEET_MIME`` converts every worksheet, frozen header row, AutoFilter,
    and number format directly into a native multi-tab Google Sheet.

    By default, if a Google Sheet with the same title already exists in the
    destination folder (or ``existing_sheet_id`` is provided), it is updated
    **in place** so its Google Sheets URL stays constant.

    Args:
        xlsx_path: Path to the local ``.xlsx`` file to upload.
        sheet_title: Title for the Google Sheet (defaults to ``xlsx_path.stem``).
        drive_folder: Optional Drive folder name to find or create under My Drive.
        drive_folder_id: Optional explicit Drive folder ID (overrides ``drive_folder``).
        existing_sheet_id: Optional explicit Google Sheet ID to overwrite in place.
        force_new: If ``True``, always creates a new Google Sheet even if one matches.
        credentials_path: Path to OAuth client secret JSON.
        token_path: Path to cached OAuth user token JSON.
        service: Optional pre-built Drive v3 service (useful for testing).

    Returns:
        Dict with keys ``id``, ``name``, ``webViewLink``, and ``action``
        (``"updated"`` or ``"created"``).
    """
    if not xlsx_path.exists():
        raise FileNotFoundError(f"Excel workbook not found for upload: {xlsx_path.resolve()}")

    title = (sheet_title or xlsx_path.stem).strip()
    if service is None:
        service = get_drive_service(credentials_path=credentials_path, token_path=token_path)

    from googleapiclient.http import MediaFileUpload

    # Resolve optional destination folder ID
    parent_id = drive_folder_id
    if not parent_id and drive_folder:
        parent_id = find_or_create_drive_folder(service, drive_folder)

    # Determine whether to update an existing Google Sheet in place or create a new one
    target_id = existing_sheet_id
    if not target_id and not force_new:
        existing = find_existing_google_sheet(service, title, parent_folder_id=parent_id)
        if existing:
            target_id = existing["id"]

    media = MediaFileUpload(str(xlsx_path), mimetype=XLSX_MIME, resumable=True)

    if target_id:
        # In-place update: Drive API v3 re-imports the .xlsx into the existing Google Sheet
        result = (
            service.files()
            .update(
                fileId=target_id,
                body={"name": title},
                media_body=media,
                fields="id, name, webViewLink",
            )
            .execute()
        )
        action = "updated"
    else:
        # New file creation with target mimeType triggers server-side .xlsx -> Google Sheet conversion
        metadata: dict[str, Any] = {"name": title, "mimeType": GSHEET_MIME}
        if parent_id:
            metadata["parents"] = [parent_id]
        result = (
            service.files()
            .create(
                body=metadata,
                media_body=media,
                fields="id, name, webViewLink",
            )
            .execute()
        )
        action = "created"

    url = result.get("webViewLink") or f"https://docs.google.com/spreadsheets/d/{result['id']}/edit"
    print("-" * 96)
    print(f"Google Sheet {action.upper()}: {result['name']}")
    print(f"  URL      : {url}")
    print(f"  Sheet ID : {result['id']}")
    return {"id": result["id"], "name": result["name"], "webViewLink": url, "action": action}


# =============================================================================
# CLI & Entry Point
# =============================================================================

def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for Excel generation and Google Sheets upload."""
    parser = argparse.ArgumentParser(
        description=(
            "Convert all GPX files in data/gpx/ into an Excel workbook under output/ "
            "and upload/convert it into a native Google Sheet."
        )
    )
    parser.add_argument(
        "--gpx-dir",
        type=Path,
        default=GPX_DIR,
        help=f"Directory containing .gpx files (default: {GPX_DIR}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_XLSX,
        help=f"Output Excel workbook path (default: {OUTPUT_XLSX}).",
    )
    parser.add_argument(
        "--no-summary",
        action="store_true",
        help="Omit the leading Summary tab and write only per-GPX sheets.",
    )

    # Upload mode controls
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--local-only",
        action="store_true",
        help="Build the local Excel workbook only; skip uploading to Google Drive.",
    )
    mode_group.add_argument(
        "--upload-only",
        action="store_true",
        help="Skip rebuilding from GPX and upload the existing --output .xlsx workbook.",
    )

    # Google Drive / Sheets destination options
    parser.add_argument(
        "--sheet-title",
        type=str,
        default=None,
        help="Title for the Google Sheet in Drive (default: filename stem of --output).",
    )
    parser.add_argument(
        "--drive-folder",
        type=str,
        default=DEFAULT_DRIVE_FOLDER,
        help="Google Drive folder name under My Drive (created if absent).",
    )
    parser.add_argument(
        "--drive-folder-id",
        type=str,
        default=None,
        help="Explicit Google Drive folder ID destination (overrides --drive-folder).",
    )
    parser.add_argument(
        "--sheet-id",
        type=str,
        default=None,
        help="Explicit existing Google Sheet ID to overwrite in place.",
    )
    parser.add_argument(
        "--force-new",
        action="store_true",
        help="Always create a brand-new Google Sheet instead of updating a matching one.",
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=CREDENTIALS_PATH,
        help=f"Path to OAuth Desktop client_secret.json (default: {CREDENTIALS_PATH}).",
    )
    parser.add_argument(
        "--token",
        type=Path,
        default=TOKEN_PATH,
        help=f"Path to cached OAuth token.json (default: {TOKEN_PATH}).",
    )
    return parser.parse_args()


def main() -> None:
    """Entry point: build the Excel workbook and upload/convert it to Google Sheets."""
    args = parse_args()

    xlsx_path = args.output
    if not args.upload_only:
        xlsx_path = convert_gpx_dir_to_excel(
            gpx_dir=args.gpx_dir,
            output_xlsx=args.output,
            include_summary=not args.no_summary,
        )

    if not args.local_only:
        upload_xlsx_to_google_sheet(
            xlsx_path=xlsx_path,
            sheet_title=args.sheet_title,
            drive_folder=args.drive_folder,
            drive_folder_id=args.drive_folder_id,
            existing_sheet_id=args.sheet_id,
            force_new=args.force_new,
            credentials_path=args.credentials,
            token_path=args.token,
        )


if __name__ == "__main__":
    main()