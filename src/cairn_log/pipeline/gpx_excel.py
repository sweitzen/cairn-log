"""
cairn-log :: GPX-to-Excel & Google Sheets Pipeline Stage (`cairn excel`)
========================================================================

Converts resolved daily GPX tracks into a flat, Row-1-header Microsoft Excel
workbook (``output/gpx_tracks.xlsx``) and optionally uploads/updates it in place
as a native Google Sheet via Google Drive API v3 (OAuth 2.0 ``drive.file``):
  - ``Summary`` tab with trip-wide distance, elevation, pace, and provenance rows.
  - Per-day ``DXX_<date>_<route>`` tabs with smoothed elevation, 2D/3D mileage,
    grade %, moving vs. stopped classification, and cumulative climb/descent.
  - Optional ``Waypoints``, ``Weather_Summary`` / ``Weather_Hourly``,
    ``Biometrics_Summary`` / ``Biometrics_Hourly`` (including CGM metrics), and
    ``Energy_Summary`` / ``Energy_Hourly`` (Looney LCDA + pack weight) tabs.

Runnable via ``cairn excel`` or ``python -m cairn_log.pipeline.gpx_excel``.
"""

from __future__ import annotations

import argparse
import math
import re
from datetime import timezone
from pathlib import Path
from typing import Any

import sys
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from dataclasses import replace

from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.geo import FT_PER_M, extract_date_str, format_hhmmss, haversine_m, m_to_ft, m_to_mi
from cairn_log.core.gpx_io import format_gpx_provenance, load_gpx_dir_resolved, pretty_route_title
from cairn_log.core.biometrics import TripBiometricsReport, analyze_trip_biometrics
from cairn_log.core.energy import TripEnergyReport, analyze_trip_energy
from cairn_log.core.weather import TripWeatherReport, analyze_trip_weather


# =============================================================================
# Protocol & Excel Format Constants (Standards — Not Trip Knobs)
# =============================================================================

# Least-privilege Drive scope: can create files/folders and update files this app created
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]

# MIME types used for Drive API v3 .xlsx -> Google Sheet conversion
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
GSHEET_MIME = "application/vnd.google-apps.spreadsheet"
FOLDER_MIME = "application/vnd.google-apps.folder"

# Excel worksheet naming & styling constants
EXCEL_MAX_SHEET_NAME = 31
INVALID_SHEET_CHARS_RE = re.compile(r"[\[\]:*?/\\]")

HEADER_FILL = PatternFill(start_color="1F3347", end_color="1F3347", fill_type="solid")
HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
BODY_FONT = Font(name="Calibri", size=11)
HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)


# =============================================================================
# Excel Sheet & Google Drive Query Helpers
# =============================================================================


def escape_drive_query_value(value: str) -> str:
    """Escape backslashes and single quotes for Google Drive API ``q`` string literals."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _header_tz_suffix(tz_label: str) -> str:
    """Sanitize a timezone label for clean Excel column headers (e.g., ``MST``, ``Local``)."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", tz_label.strip()).strip("_")
    return cleaned or "Local"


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

def parse_gpx_track(gpx_path: Path, cfg: CairnConfig | None = None) -> dict:
    """Parse one GPX file and enrich every trackpoint with trail telemetry.

    Computes 2D and 3D step/cumulative distances, centered rolling-average
    elevation, hysteresis-deadband climb and descent, instantaneous step speed,
    noise-filtered grade percentage, and moving/rest classification using the
    shared ``telemetry`` settings from ``config.yml``.

    Args:
        gpx_path: Path to the ``.gpx`` file.
        cfg: Optional ``CairnConfig`` (defaults to ``load_config()``).

    Returns:
        Dictionary containing enriched ``points``, embedded ``waypoints``,
        route metadata, and rolled-up summary statistics for the track.
    """
    import gpxpy

    cfg = cfg or load_config()
    local_tz = cfg.trip.tz
    tel = cfg.telemetry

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
                        "time_local": dt_utc.astimezone(local_tz) if dt_utc else None,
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
    half = tel.ele_smooth_window // 2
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

        # Hysteresis deadband integration on smoothed elevation
        s_ele = pt["smooth_ele_ft"]
        if s_ele is not None and anchor_ele is not None:
            diff_anchor = s_ele - anchor_ele
            if diff_anchor >= tel.ele_deadband_ft:
                cum_gain_ft += diff_anchor
                anchor_ele = s_ele
            elif diff_anchor <= -tel.ele_deadband_ft:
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
                dele_m = dele_ft / FT_PER_M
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
                is_moving = (speed_mph >= tel.moving_min_speed_mph) and (step_sec <= tel.max_moving_gap_sec)
                if is_moving:
                    moving_sec += step_sec
                else:
                    stopped_sec += step_sec
            else:
                speed_mph = None
                is_moving = False

            # Suppress grade % on very short steps where GPS noise dominates
            if step_2d_ft >= tel.min_grade_step_ft:
                raw_grade = (dele_ft / step_2d_ft) * 100.0
                grade_pct = max(-tel.max_abs_grade_pct, min(tel.max_abs_grade_pct, raw_grade))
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
    first_dt = next((p["time_local"] for p in pts if p["time_local"] is not None), None)
    last_dt = next((p["time_local"] for p in reversed(pts) if p["time_local"] is not None), None)
    date_local = first_dt.strftime("%Y-%m-%d") if first_dt else extract_date_str(gpx_path.name)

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
        "date_local": date_local,
        "sort_ts": start_ts if start_ts is not None else float("inf"),
        "segments": seg_counter,
        "points": pts,
        "waypoints": waypoints,
        "start_local": first_dt,
        "end_local": last_dt,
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


def populate_track_sheet(ws: Worksheet, track: dict, tz_label: str = "MST") -> None:
    """Write all enriched trackpoints for one GPX file into a flat tabular sheet."""
    tz_suf = _header_tz_suffix(tz_label)
    headers = [
        "Point_Index",
        "Segment",
        f"Time_{tz_suf}",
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
        None,                     # Time_<tz>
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
                pt["time_local"].strftime("%Y-%m-%d %H:%M:%S") if pt["time_local"] else None,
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


def populate_summary_sheet(
    ws: Worksheet,
    tracks_with_names: list[tuple[str, dict]],
    tz_label: str = "MST",
) -> None:
    """Write a cross-day summary table with one row per GPX worksheet."""
    tz_suf = _header_tz_suffix(tz_label)
    headers = [
        "Day",
        f"Date_{tz_suf}",
        "Sheet_Name",
        "Route_Title",
        "GPX_Filename",
        "Trackpoints",
        "Segments",
        f"Start_{tz_suf}",
        f"End_{tz_suf}",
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
        None,                 # Date_<tz>
        None,                 # Sheet_Name
        None,                 # Route_Title
        None,                 # GPX_Filename
        "#,##0",              # Trackpoints
        "0",                  # Segments
        None,                 # Start_<tz>
        None,                 # End_<tz>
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
                trk["date_local"],
                sheet_name,
                trk["route_title"],
                trk["filename"],
                len(trk["points"]),
                trk["segments"],
                trk["start_local"].strftime("%H:%M:%S") if trk["start_local"] else None,
                trk["end_local"].strftime("%H:%M:%S") if trk["end_local"] else None,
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


def populate_weather_summary_sheet(
    ws: Worksheet,
    report: TripWeatherReport,
    tz_label: str = "MST",
) -> None:
    """Write a flat Row-1-header ``Weather_Summary`` tab (one row per day/night)."""
    tz_suf = _header_tz_suffix(tz_label)
    headers = [
        "Day",
        f"Date_{tz_suf}",
        "Route_Title",
        "Night_Camp",
        "Camp_Ele_ft",
        "Shelter",
        "Trail_Max_A_F",
        f"Trail_Max_A_Time_{tz_suf}",
        "Trail_Max_B_F",
        f"Trail_Max_B_Time_{tz_suf}",
        "Solar_Spike_Flag",
        "Overnight_Out_Low_F",
        f"Out_Low_Time_{tz_suf}",
        "Overnight_In_Low_F",
        f"In_Low_Time_{tz_suf}",
        "Overnight_Out_Peak_RH",
        "Overnight_In_Peak_RH",
        "In_Peak_DP_F",
        "In_Min_Spread_F",
        "Post_Dawn_Shift",
        "DeepSleep_dT_Cal_F",
        "DeepSleep_dRH_Cal_pct",
        "DeepSleep_dAH_Cal_g_m3",
        "Placement_Classification",
    ]
    col_formats = [
        "0",                  # Day
        None,                 # Date
        None,                 # Route_Title
        None,                 # Night_Camp
        "#,##0",              # Camp_Ele_ft
        None,                 # Shelter
        "0.0",                # Trail_Max_A_F
        None,                 # Trail_Max_A_Time
        "0.0",                # Trail_Max_B_F
        None,                 # Trail_Max_B_Time
        None,                 # Solar_Spike_Flag
        "0.0",                # Overnight_Out_Low_F
        None,                 # Out_Low_Time
        "0.0",                # Overnight_In_Low_F
        None,                 # In_Low_Time
        "0.0",                # Overnight_Out_Peak_RH
        "0.0",                # Overnight_In_Peak_RH
        "0.0",                # In_Peak_DP_F
        "0.0",                # In_Min_Spread_F
        None,                 # Post_Dawn_Shift
        "+0.00;-0.00;0.00",   # DeepSleep_dT_Cal_F
        "+0.0;-0.0;0.0",      # DeepSleep_dRH_Cal_pct
        "+0.00;-0.00;0.00",   # DeepSleep_dAH_Cal_g_m3
        None,                 # Placement_Classification
    ]
    ws.append(headers)

    a_id = report.sources[0].config.id if len(report.sources) >= 1 else "a"
    b_id = report.sources[1].config.id if len(report.sources) >= 2 else "b"

    for d in report.days:
        n = report.night_by_evening_date(d.date_str)
        sa = d.sensor_stats.get(a_id)
        sb = d.sensor_stats.get(b_id)

        out_ov = (
            (n.overnight_stats.get(n.outside_sensor_id) or n.full_stay_stats.get(n.outside_sensor_id))
            if n is not None
            else None
        )
        in_ov = (
            (n.overnight_stats.get(n.inside_sensor_id) or n.full_stay_stats.get(n.inside_sensor_id))
            if (n is not None and n.inside_sensor_id)
            else None
        )

        ws.append(
            [
                d.day_num,
                d.date_str,
                d.route_title,
                n.camp_label if n is not None else None,
                round(n.camp_ele_ft) if (n is not None and n.camp_ele_ft is not None) else None,
                n.shelter if n is not None else None,
                round(sa.temp_max_f, 1) if sa is not None else None,
                sa.temp_max_ts.strftime("%H:%M") if sa is not None else None,
                round(sb.temp_max_f, 1) if sb is not None else None,
                sb.temp_max_ts.strftime("%H:%M") if sb is not None else None,
                bool(d.solar_spike_flagged),
                round(out_ov.temp_min_f, 1) if out_ov is not None else None,
                out_ov.temp_min_ts.strftime("%H:%M") if out_ov is not None else None,
                round(in_ov.temp_min_f, 1) if in_ov is not None else None,
                in_ov.temp_min_ts.strftime("%H:%M") if in_ov is not None else None,
                round(out_ov.rh_max_pct, 1) if out_ov is not None else None,
                round(in_ov.rh_max_pct, 1) if in_ov is not None else None,
                round(in_ov.rh_max_dp_f, 1) if in_ov is not None else (round(out_ov.rh_max_dp_f, 1) if out_ov is not None else None),
                round(in_ov.min_spread_f, 1) if in_ov is not None else (round(out_ov.min_spread_f, 1) if out_ov is not None else None),
                bool(n.has_post_dawn_shift) if n is not None else False,
                round(n.deep_sleep_dt_cal_f, 2) if (n is not None and n.deep_sleep_dt_cal_f is not None) else None,
                round(n.deep_sleep_drh_cal_pct, 1) if (n is not None and n.deep_sleep_drh_cal_pct is not None) else None,
                round(n.deep_sleep_dah_cal_g_m3, 2) if (n is not None and n.deep_sleep_dah_cal_g_m3 is not None) else None,
                n.role_label if n is not None else None,
            ]
        )

    style_and_finalize_sheet(ws, col_formats, max_width=42)


def populate_weather_hourly_sheet(
    ws: Worksheet,
    report: TripWeatherReport,
    tz_label: str = "MST",
) -> None:
    """Write an optional flat ``Weather_Hourly`` tab covering all trail and camp hours."""
    tz_suf = _header_tz_suffix(tz_label)
    headers = [
        f"Hour_{tz_suf}",
        "Phase",
        "Temp_A_F",
        "RH_A_pct",
        "DewPoint_A_F",
        "Temp_B_F",
        "RH_B_pct",
        "DewPoint_B_F",
        "dT_Cal_F",
        "dAH_Cal_g_m3",
    ]
    col_formats = [
        None,                 # Hour
        None,                 # Phase
        "0.0",                # Temp_A_F
        "0.0",                # RH_A_pct
        "0.0",                # DewPoint_A_F
        "0.0",                # Temp_B_F
        "0.0",                # RH_B_pct
        "0.0",                # DewPoint_B_F
        "+0.00;-0.00;0.00",   # dT_Cal_F
        "+0.00;-0.00;0.00",   # dAH_Cal_g_m3
    ]
    ws.append(headers)
    for row in report.hourly_rows:
        ws.append(
            [
                row.hour_local.strftime("%Y-%m-%d %H:%M"),
                row.phase,
                round(row.t_a_f, 1) if row.t_a_f is not None else None,
                round(row.rh_a_pct, 1) if row.rh_a_pct is not None else None,
                round(row.dp_a_f, 1) if row.dp_a_f is not None else None,
                round(row.t_b_f, 1) if row.t_b_f is not None else None,
                round(row.rh_b_pct, 1) if row.rh_b_pct is not None else None,
                round(row.dp_b_f, 1) if row.dp_b_f is not None else None,
                round(row.dt_cal_f, 2) if row.dt_cal_f is not None else None,
                round(row.dah_cal_g_m3, 2) if row.dah_cal_g_m3 is not None else None,
            ]
        )
    style_and_finalize_sheet(ws, col_formats, max_width=24)


def populate_biometrics_summary_sheet(
    ws: Worksheet,
    report: TripBiometricsReport,
    tz_label: str = "MST",
) -> None:
    """Write a flat Row-1-header ``Biometrics_Summary`` tab (one row per trip day)."""
    tz_suf = _header_tz_suffix(tz_label)
    has_cgm = any(d.glucose_sample_count > 0 for d in report.days)
    headers = [
        "Day", "Date", "Route", "Primary_Source", f"Start_{tz_suf}", f"End_{tz_suf}",
        "Day_Total_Steps", "Trail_Steps", "Off_Trail_Steps", "GPX_Duration_min",
        "Step_Active_min", "Step_Rest_min", "Step_Rest_pct", "Avg_Cadence_spm",
        "Peak_Cadence_spm", "Eff_Stride_ft", "Eff_Stride_m", "Vehicle_Flag_min",
        "HR_Avg_bpm", "HR_Max_bpm", "Sleep_Hours",
    ]
    col_formats: list[str | None] = [
        None, None, None, None, None, None,
        "#,##0", "#,##0", "#,##0", "0.0",
        "0.0", "0.0", "0.0%", "0.0",
        "0.0", "0.00", "0.000", "0.0",
        "0.0", "0.0", "0.00",
    ]
    if has_cgm:
        headers.extend([
            "CGM_Avg_mg_dL", "CGM_Trail_Avg_mg_dL", "CGM_Min_mg_dL",
            "CGM_Max_mg_dL", "CGM_TIR_pct", "CGM_Over_350_pts",
        ])
        col_formats.extend(["0.0", "0.0", "0", "0", "0.0%", "#,##0"])
    ws.append(headers)
    for d in report.days:
        row_vals = [
            f"Day{d.day_num:02d}", d.date_str, d.route_title, d.primary_source or "",
            d.start_local.strftime("%Y-%m-%d %H:%M"), d.end_local.strftime("%Y-%m-%d %H:%M"),
            d.day_total_steps, d.trail_steps, d.off_trail_steps,
            round(d.gpx_duration_min, 1), round(d.step_active_min, 1), round(d.step_rest_min, 1),
            round(d.step_rest_pct, 4) if d.step_rest_pct is not None else None,
            round(d.avg_active_cadence_spm, 1) if d.avg_active_cadence_spm is not None else None,
            round(d.peak_cadence_spm, 1) if d.peak_cadence_spm is not None else None,
            round(d.effective_stride_ft, 2) if d.effective_stride_ft is not None else None,
            round(d.effective_stride_m, 3) if d.effective_stride_m is not None else None,
            round(d.vehicle_flagged_min, 1),
            round(d.hr_avg_bpm, 1) if d.hr_avg_bpm is not None else None,
            round(d.hr_max_bpm, 1) if d.hr_max_bpm is not None else None,
            round(d.sleep_total_min / 60.0, 2) if d.sleep_total_min is not None else None,
        ]
        if has_cgm:
            row_vals.extend([
                round(d.glucose_avg_mg_dl, 1) if d.glucose_avg_mg_dl is not None else None,
                round(d.glucose_trail_avg_mg_dl, 1) if d.glucose_trail_avg_mg_dl is not None else None,
                round(d.glucose_min_mg_dl, 0) if d.glucose_min_mg_dl is not None else None,
                round(d.glucose_max_mg_dl, 0) if d.glucose_max_mg_dl is not None else None,
                round(d.glucose_tir_pct, 4) if d.glucose_tir_pct is not None else None,
                d.glucose_over_350_count if d.glucose_sample_count > 0 else None,
            ])
        ws.append(row_vals)
    style_and_finalize_sheet(ws, col_formats, max_width=32)


def populate_biometrics_hourly_sheet(
    ws: Worksheet,
    report: TripBiometricsReport,
    tz_label: str = "MST",
) -> None:
    """Write an optional flat ``Biometrics_Hourly`` tab covering all trail and camp hours."""
    tz_suf = _header_tz_suffix(tz_label)
    has_cgm = any(row.glucose_avg_mg_dl is not None for row in report.hourly_rows)
    headers = [f"Hour_{tz_suf}", "Phase", "Steps", "Avg_Cadence_spm", "HR_Avg_bpm", "HR_Max_bpm"]
    col_formats: list[str | None] = [None, None, "#,##0", "0.0", "0.0", "0.0"]
    if has_cgm:
        headers.extend(["CGM_Avg_mg_dL", "CGM_Min_mg_dL", "CGM_Max_mg_dL"])
        col_formats.extend(["0.0", "0", "0"])
    headers.append("Source")
    col_formats.append(None)
    ws.append(headers)
    for row in report.hourly_rows:
        vals = [
            row.hour_local.strftime("%Y-%m-%d %H:%M"), row.phase, row.steps,
            round(row.cadence_spm, 1),
            round(row.hr_avg_bpm, 1) if row.hr_avg_bpm is not None else None,
            round(row.hr_max_bpm, 1) if row.hr_max_bpm is not None else None,
        ]
        if has_cgm:
            vals.extend([
                round(row.glucose_avg_mg_dl, 1) if row.glucose_avg_mg_dl is not None else None,
                round(row.glucose_min_mg_dl, 0) if row.glucose_min_mg_dl is not None else None,
                round(row.glucose_max_mg_dl, 0) if row.glucose_max_mg_dl is not None else None,
            ])
        vals.append(row.source or "")
        ws.append(vals)
    style_and_finalize_sheet(ws, col_formats, max_width=28)


def populate_energy_summary_sheet(
    ws: Worksheet,
    report: TripEnergyReport,
) -> None:
    """Write a flat Row-1-header ``Energy_Summary`` tab (one row per trip day)."""
    headers = [
        "Day", "Date", "Route", "Terrain_Eta", "Distance_mi", "Gain_ft", "Loss_ft",
        "Pack_Start_lb", "Pack_End_lb", "Pack_Max_lb", "Water_Max_L", "Food_End_lb", "Trash_End_lb",
        "Trail_Moving_kcal", "Trail_Active_kcal", "Trail_Rest_kcal", "Camp_Active_kcal",
        "Camp_Rest_kcal", "Sleep_kcal", "TEF_kcal", "Total_TDEE_kcal",
        "Intake_kcal", "Carried_Intake_kcal", "Off_Pack_Intake_kcal",
        "Net_Balance_kcal", "Cumulative_Balance_kcal",
        "Carbs_g", "Fat_g", "Protein_g", "Sodium_mg", "Caffeine_mg", "Trail_Carbs_g_hr",
    ]
    col_formats: list[str | None] = [
        "0", None, None, "0.00", "0.00", "#,##0", "#,##0",
        "0.0", "0.0", "0.0", "0.0", "0.00", "0.00",
        "#,##0", "#,##0", "#,##0", "#,##0",
        "#,##0", "#,##0", "#,##0", "#,##0",
        "#,##0", "#,##0", "#,##0",
        "+#,##0;-#,##0;0", "+#,##0;-#,##0;0",
        "#,##0", "#,##0", "#,##0", "#,##0", "#,##0", "0.0",
    ]
    if report.has_cgm:
        headers.extend(["CGM_Trail_Avg_mg_dL", "CGM_Trail_Min_mg_dL", "CGM_Day_Avg_mg_dL"])
        col_formats.extend(["0.0", "0", "0.0"])
    if report.has_hr:
        headers.append("HR_Keytel_Trail_kcal")
        col_formats.append("#,##0")
    if report.has_garmin:
        headers.append("Garmin_FIT_Active_kcal")
        col_formats.append("#,##0")
    ws.append(headers)

    for d in report.days:
        row: list[Any] = [
            d.day_num, d.date_str, d.route_title, round(d.terrain_factor, 2),
            round(d.distance_mi, 2), round(d.ascent_ft, 0), round(d.descent_ft, 0),
            round(d.pack_start_lb, 1), round(d.pack_end_lb, 1), round(d.pack_max_lb, 1),
            round(d.water_max_l, 2), round(d.food_end_lb, 2), round(d.trash_end_lb, 2),
            round(d.trail_moving_kcal, 0), round(d.trail_active_kcal, 0), round(d.trail_rest_kcal, 0),
            round(d.camp_active_kcal, 0), round(d.camp_rest_kcal, 0), round(d.sleep_kcal, 0),
            round(d.tef_kcal, 0), round(d.total_tdee_kcal, 0),
            round(d.intake_kcal, 0), round(d.carried_intake_kcal, 0), round(d.off_pack_intake_kcal, 0),
            round(d.net_balance_kcal, 0), round(d.cumulative_balance_kcal, 0),
            round(d.carbs_g, 1), round(d.fat_g, 1), round(d.protein_g, 1),
            round(d.sodium_mg, 0), round(d.caffeine_mg, 0),
            round(d.trail_carbs_g_per_hr, 1) if d.trail_carbs_g_per_hr is not None else None,
        ]
        if report.has_cgm:
            row.extend([
                round(d.cgm_trail_mean_mg_dl, 1) if d.cgm_trail_mean_mg_dl is not None else None,
                round(d.cgm_trail_min_mg_dl, 0) if d.cgm_trail_min_mg_dl is not None else None,
                round(d.cgm_day_mean_mg_dl, 1) if d.cgm_day_mean_mg_dl is not None else None,
            ])
        if report.has_hr:
            row.append(round(d.hr_est_trail_kcal, 0) if d.hr_est_trail_kcal is not None else None)
        if report.has_garmin:
            row.append(round(d.garmin_active_kcal, 0) if d.garmin_active_kcal is not None else None)
        ws.append(row)

    style_and_finalize_sheet(ws, col_formats, max_width=28)


def populate_energy_hourly_sheet(
    ws: Worksheet,
    report: TripEnergyReport,
    tz_label: str = "MST",
) -> None:
    """Write an optional flat ``Energy_Hourly`` tab covering all trail, camp, and sleep hours."""
    tz_suf = _header_tz_suffix(tz_label)
    headers = [
        f"Hour_{tz_suf}", "Phase", "Pack_Weight_lb", "Water_L", "Food_Rem_lb", "Trash_lb",
        "Trail_LCDA_kcal", "Trail_Rest_kcal", "Camp_Active_kcal", "Camp_Rest_kcal",
        "Sleep_kcal", "TEF_kcal", "Total_Burn_kcal", "Intake_kcal", "Carbs_g",
        "Net_kcal", "Cumulative_Net_kcal",
    ]
    col_formats: list[str | None] = [
        None, None, "0.0", "0.00", "0.00", "0.00",
        "0.0", "0.0", "0.0", "0.0",
        "0.0", "0.0", "0.0", "0.0", "0.0",
        "+0.0;-0.0;0.0", "+#,##0;-#,##0;0",
    ]
    if report.has_cgm:
        headers.append("CGM_Avg_mg_dL")
        col_formats.append("0.0")
    if report.has_hr:
        headers.append("HR_Avg_bpm")
        col_formats.append("0.0")
    ws.append(headers)

    for hr in report.hourly_rows:
        vals: list[Any] = [
            hr.hour_local.strftime("%Y-%m-%d %H:%M"), hr.phase,
            round(hr.pack_weight_lb, 2), round(hr.water_l, 2),
            round(hr.food_rem_lb, 2), round(hr.trash_lb, 2),
            round(hr.trail_lcda_kcal, 1), round(hr.trail_rest_kcal, 1),
            round(hr.camp_active_kcal, 1), round(hr.camp_rest_kcal, 1),
            round(hr.sleep_kcal, 1), round(hr.tef_kcal, 1),
            round(hr.total_burn_kcal, 1), round(hr.intake_kcal, 1), round(hr.carbs_g, 1),
            round(hr.net_kcal, 1), round(hr.cumulative_net_kcal, 0),
        ]
        if report.has_cgm:
            vals.append(round(hr.cgm_avg_mg_dl, 1) if hr.cgm_avg_mg_dl is not None else None)
        if report.has_hr:
            vals.append(round(hr.hr_avg_bpm, 1) if hr.hr_avg_bpm is not None else None)
        ws.append(vals)

    style_and_finalize_sheet(ws, col_formats, max_width=26)


def _enrich_resolved_gpx_for_excel(resolved: dict, cfg: CairnConfig) -> dict:
    """Enrich a multi-source spliced GPX track from ``load_gpx_dir_resolved`` for Excel export."""
    local_tz = cfg.trip.tz
    tel = cfg.telemetry
    raw_pts = resolved.get("points") or []
    pts: list[dict] = []
    for p in raw_pts:
        dt_utc = p["time_utc"]
        ele_ft = p.get("ele_ft")
        ele_m = (ele_ft / FT_PER_M) if ele_ft is not None else None
        pts.append(
            {
                "segment": 1,
                "time_utc": dt_utc,
                "time_local": dt_utc.astimezone(local_tz),
                "ts": p["ts"],
                "lat": p["lat"],
                "lon": p["lon"],
                "ele_m": ele_m,
                "ele_ft": ele_ft,
                "smooth_ele_ft": p.get("smooth_ele_ft"),
            }
        )

    start_ts = pts[0]["ts"] if pts else None
    start_ele = next((p["ele_ft"] for p in pts if p["ele_ft"] is not None), None)
    cum_2d_m = 0.0
    cum_3d_m = 0.0
    cum_gain_ft = 0.0
    cum_loss_ft = 0.0
    anchor = next((p["smooth_ele_ft"] for p in pts if p["smooth_ele_ft"] is not None), None)
    moving_sec = 0.0
    stopped_sec = 0.0

    for i, pt in enumerate(pts):
        pt["point_index"] = i + 1
        pt["elapsed_min"] = (pt["ts"] - start_ts) / 60.0 if start_ts is not None else None
        if i == 0:
            pt["step_sec"] = 0.0
            pt["step_2d_ft"] = 0.0
            pt["step_3d_ft"] = 0.0
            pt["step_speed_mph"] = 0.0
            pt["step_grade_pct"] = 0.0
            pt["moving"] = False
        else:
            prev = pts[i - 1]
            step_sec = max(0.0, pt["ts"] - prev["ts"])
            d2_m = haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            dz_m = (
                (pt["ele_m"] - prev["ele_m"])
                if (pt["ele_m"] is not None and prev["ele_m"] is not None)
                else 0.0
            )
            d3_m = math.hypot(d2_m, dz_m)
            cum_2d_m += d2_m
            cum_3d_m += d3_m
            d2_ft = m_to_ft(d2_m)
            d3_ft = m_to_ft(d3_m)
            spd_mph = (m_to_mi(d2_m) / (step_sec / 3600.0)) if step_sec > 0 else 0.0
            is_moving = (step_sec <= tel.max_moving_gap_sec) and (spd_mph >= tel.moving_min_speed_mph)
            if is_moving:
                moving_sec += step_sec
            else:
                stopped_sec += step_sec
            if d2_ft >= tel.min_grade_step_ft and pt["smooth_ele_ft"] is not None and prev["smooth_ele_ft"] is not None:
                raw_g = ((pt["smooth_ele_ft"] - prev["smooth_ele_ft"]) / d2_ft) * 100.0
                grade_pct = max(-tel.max_abs_grade_pct, min(tel.max_abs_grade_pct, raw_g))
            else:
                grade_pct = None
            pt["step_sec"] = step_sec
            pt["step_2d_ft"] = d2_ft
            pt["step_3d_ft"] = d3_ft
            pt["step_speed_mph"] = spd_mph
            pt["step_grade_pct"] = grade_pct
            pt["moving"] = is_moving

        s_ele = pt["smooth_ele_ft"]
        if s_ele is not None and anchor is not None:
            diff = s_ele - anchor
            if diff >= tel.ele_deadband_ft:
                cum_gain_ft += diff
                anchor = s_ele
            elif diff <= -tel.ele_deadband_ft:
                cum_loss_ft += -diff
                anchor = s_ele
        pt["cum_2d_mi"] = m_to_mi(cum_2d_m)
        pt["cum_3d_mi"] = m_to_mi(cum_3d_m)
        pt["net_ele_ft"] = (pt["ele_ft"] - start_ele) if (pt["ele_ft"] is not None and start_ele is not None) else None
        pt["cum_gain_ft"] = cum_gain_ft
        pt["cum_loss_ft"] = cum_loss_ft

    first_dt = pts[0]["time_local"] if pts else None
    last_dt = pts[-1]["time_local"] if pts else None
    total_sec = (pts[-1]["ts"] - pts[0]["ts"]) if len(pts) >= 2 else None
    total_2d_mi = m_to_mi(cum_2d_m)
    total_3d_mi = m_to_mi(cum_3d_m)
    all_eles = [p["ele_ft"] for p in pts if p["ele_ft"] is not None]
    end_ele = all_eles[-1] if all_eles else None
    net_ele = (end_ele - start_ele) if (start_ele is not None and end_ele is not None) else None
    overall_mph = (total_2d_mi / (total_sec / 3600.0)) if (total_sec and total_sec > 0) else None
    moving_mph = (total_2d_mi / (moving_sec / 3600.0)) if moving_sec > 0 else None
    rest_pct = (stopped_sec / total_sec) if (total_sec and total_sec > 0) else None

    wpts = [
        {
            "source_file": resolved["name"],
            "name": w["name"],
            "lat": w["lat"],
            "lon": w["lon"],
            "ele_m": (w["ele_ft"] / FT_PER_M) if w.get("ele_ft") is not None else None,
            "ele_ft": w.get("ele_ft"),
            "description": "",
        }
        for w in (resolved.get("waypoints") or [])
    ]

    return {
        "path": resolved["path"],
        "filename": resolved["name"],
        "route_title": resolved["route_title"],
        "date_local": resolved["date_local"],
        "sort_ts": start_ts if start_ts is not None else float("inf"),
        "segments": 1,
        "points": pts,
        "waypoints": wpts,
        "start_local": first_dt,
        "end_local": last_dt,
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
        "source_provenance_str": format_gpx_provenance(resolved),
    }


def convert_gpx_dir_to_excel(
    gpx_dir: Path,
    output_xlsx: Path,
    include_summary: bool = True,
    include_weather: bool = True,
    include_weather_hourly: bool | None = None,
    include_biometrics: bool = True,
    include_biometrics_hourly: bool | None = None,
    include_energy: bool = True,
    include_energy_hourly: bool | None = None,
    cfg: CairnConfig | None = None,
) -> Path:
    """Convert all ``.gpx`` files in ``gpx_dir`` into one multi-sheet Excel workbook.

    Args:
        gpx_dir: Directory containing ``.gpx`` track files.
        output_xlsx: Destination ``.xlsx`` workbook path.
        include_summary: If ``True``, places a ``Summary`` worksheet first.
        include_weather: If ``True``, adds ``Weather_Summary`` when weather telemetry exists.
        include_weather_hourly: Explicit override for adding ``Weather_Hourly``.
        include_biometrics: If ``True``, adds ``Biometrics_Summary`` when biometrics exist.
        include_biometrics_hourly: Explicit override for adding ``Biometrics_Hourly``.
        include_energy: If ``True``, adds ``Energy_Summary`` when ``fuel_log.yml`` exists.
        include_energy_hourly: Explicit override for adding ``Energy_Hourly``.
        cfg: Optional ``CairnConfig`` (defaults to ``load_config()``).

    Returns:
        Path to the written Excel workbook.
    """
    cfg = cfg or load_config()
    if not gpx_dir.exists():
        raise FileNotFoundError(f"GPX directory not found: {gpx_dir.resolve()}")

    gpx_files = sorted(gpx_dir.glob("*.gpx"))
    if not gpx_files:
        raise FileNotFoundError(f"No .gpx files found in: {gpx_dir.resolve()}")

    # Resolve competing same-day GPX files via gpx.source_priority & optional gap splicing
    resolved_gpx = load_gpx_dir_resolved(gpx_dir, cfg)
    tracks: list[dict] = []
    if resolved_gpx:
        for rg in resolved_gpx:
            if rg.get("spliced_sources"):
                tracks.append(_enrich_resolved_gpx_for_excel(rg, cfg))
            else:
                tracks.append(parse_gpx_track(rg["path"], cfg))
    else:
        tracks = [parse_gpx_track(gf, cfg) for gf in gpx_files]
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

    weather_report: TripWeatherReport | None = None
    do_w_summary = include_weather and cfg.weather.enabled and cfg.weather.excel_summary
    do_w_hourly = include_weather and cfg.weather.enabled and (
        cfg.weather.excel_hourly if include_weather_hourly is None else include_weather_hourly
    )
    if do_w_summary or do_w_hourly:
        weather_report = analyze_trip_weather(cfg, gpx_tracks=tracks)
        if weather_report is not None:
            if do_w_summary:
                used_sheet_names.add("weather_summary")
            if do_w_hourly:
                used_sheet_names.add("weather_hourly")

    bio_report: TripBiometricsReport | None = None
    do_b_summary = include_biometrics and cfg.biometrics.enabled and cfg.biometrics.excel_summary
    do_b_hourly = include_biometrics and cfg.biometrics.enabled and (
        cfg.biometrics.excel_hourly if include_biometrics_hourly is None else include_biometrics_hourly
    )
    if do_b_summary or do_b_hourly:
        bio_report = analyze_trip_biometrics(cfg, gpx_tracks=tracks)
        if bio_report is not None:
            if do_b_summary:
                used_sheet_names.add("biometrics_summary")
            if do_b_hourly:
                used_sheet_names.add("biometrics_hourly")

    energy_report: TripEnergyReport | None = None
    do_e_summary = include_energy and cfg.energy.enabled and cfg.energy.excel_summary
    do_e_hourly = include_energy and cfg.energy.enabled and (
        cfg.energy.excel_hourly if include_energy_hourly is None else include_energy_hourly
    )
    if do_e_summary or do_e_hourly:
        energy_report = analyze_trip_energy(
            cfg, gpx_tracks=tracks, bio_report=bio_report
        )
        if energy_report is not None:
            if do_e_summary:
                used_sheet_names.add("energy_summary")
            if do_e_hourly:
                used_sheet_names.add("energy_hourly")

    # Assign Excel-safe, unique worksheet names up front
    tracks_with_names: list[tuple[str, dict]] = []
    for idx, trk in enumerate(tracks, start=1):
        sname = make_sheet_name(idx, trk["date_local"], trk["route_title"], used_sheet_names)
        tracks_with_names.append((sname, trk))

    tz_lbl = cfg.trip.tz_label

    # 1. Leading Summary tab
    if include_summary:
        ws_sum = wb.create_sheet(title="Summary")
        populate_summary_sheet(ws_sum, tracks_with_names, tz_label=tz_lbl)

    # 2. One worksheet per GPX track
    for sname, trk in tracks_with_names:
        ws = wb.create_sheet(title=sname)
        populate_track_sheet(ws, trk, tz_label=tz_lbl)

    # 3. Consolidated Waypoints tab (only if any GPX contained <wpt> elements)
    if all_waypoints:
        ws_wpt = wb.create_sheet(title="Waypoints")
        populate_waypoints_sheet(ws_wpt, all_waypoints)

    # 4. Optional Weather_Summary & Weather_Hourly tabs (only when weather CSVs exist)
    if weather_report is not None and do_w_summary:
        ws_ws = wb.create_sheet(title="Weather_Summary")
        populate_weather_summary_sheet(ws_ws, weather_report, tz_label=tz_lbl)
    if weather_report is not None and do_w_hourly:
        ws_wh = wb.create_sheet(title="Weather_Hourly")
        populate_weather_hourly_sheet(ws_wh, weather_report, tz_label=tz_lbl)

    # 5. Optional Biometrics_Summary & Biometrics_Hourly tabs
    if bio_report is not None and do_b_summary:
        ws_bs = wb.create_sheet(title="Biometrics_Summary")
        populate_biometrics_summary_sheet(ws_bs, bio_report, tz_label=tz_lbl)
    if bio_report is not None and do_b_hourly:
        ws_bh = wb.create_sheet(title="Biometrics_Hourly")
        populate_biometrics_hourly_sheet(ws_bh, bio_report, tz_label=tz_lbl)

    # 6. Optional Energy_Summary & Energy_Hourly tabs
    if energy_report is not None and do_e_summary:
        ws_es = wb.create_sheet(title="Energy_Summary")
        populate_energy_summary_sheet(ws_es, energy_report)
    if energy_report is not None and do_e_hourly:
        ws_eh = wb.create_sheet(title="Energy_Hourly")
        populate_energy_hourly_sheet(ws_eh, energy_report, tz_label=tz_lbl)

    output_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_xlsx)

    # Console report for Stage 1 (Excel build)
    print("=" * 96)
    print(f"CAIRN-LOG :: GPX-TO-EXCEL CONVERTER  ({len(tracks_with_names)} GPX file(s), TZ={tz_lbl})")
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
    if weather_report is not None and do_w_summary:
        print(f"  [TAB] Weather_Summary ({len(weather_report.days)} day(s), {len(weather_report.nights)} night(s))")
    if weather_report is not None and do_w_hourly:
        print(f"  [TAB] Weather_Hourly ({len(weather_report.hourly_rows)} hourly row(s))")
    if bio_report is not None and do_b_summary:
        print(f"  [TAB] Biometrics_Summary ({len(bio_report.days)} day(s), {bio_report.total_trip_steps:,} steps)")
    if bio_report is not None and do_b_hourly:
        print(f"  [TAB] Biometrics_Hourly ({len(bio_report.hourly_rows)} hourly row(s))")
    if energy_report is not None and do_e_summary:
        print(f"  [TAB] Energy_Summary ({len(energy_report.days)} day(s), TDEE {energy_report.total_tdee_kcal:,.0f} kcal)")
    if energy_report is not None and do_e_hourly:
        print(f"  [TAB] Energy_Hourly ({len(energy_report.hourly_rows)} hourly row(s))")
    print(f"\nSaved Excel workbook -> {output_xlsx.resolve()}")
    return output_xlsx


# =============================================================================
# Google Drive API v3 Authentication & Google Sheets Upload/Conversion
# =============================================================================

def get_drive_service(
    credentials_path: Path,
    token_path: Path,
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
    drive_folder: str | None = None,
    drive_folder_id: str | None = None,
    existing_sheet_id: str | None = None,
    force_new: bool = False,
    credentials_path: Path | None = None,
    token_path: Path | None = None,
    service: Any = None,
    cfg: CairnConfig | None = None,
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
        sheet_title: Title for the Google Sheet (defaults to ``google_drive.default_sheet_title``
            or ``xlsx_path.stem``).
        drive_folder: Optional Drive folder name to find or create under My Drive.
        drive_folder_id: Optional explicit Drive folder ID (overrides ``drive_folder``).
        existing_sheet_id: Optional explicit Google Sheet ID to overwrite in place.
        force_new: If ``True``, always creates a new Google Sheet even if one matches.
        credentials_path: Path to OAuth client secret JSON.
        token_path: Path to cached OAuth user token JSON.
        service: Optional pre-built Drive v3 service (useful for testing).
        cfg: Optional ``CairnConfig`` (defaults to ``load_config()``).

    Returns:
        Dict with keys ``id``, ``name``, ``webViewLink``, and ``action``
        (``"updated"`` or ``"created"``).
    """
    cfg = cfg or load_config()
    if not xlsx_path.exists():
        raise FileNotFoundError(f"Excel workbook not found for upload: {xlsx_path.resolve()}")

    cred_p = credentials_path or cfg.paths.credentials_path
    tok_p = token_path or cfg.paths.token_path
    eff_folder = drive_folder if drive_folder is not None else cfg.google_drive.default_drive_folder
    eff_title = sheet_title if sheet_title is not None else cfg.google_drive.default_sheet_title
    title = (eff_title or xlsx_path.stem).strip()

    if service is None:
        service = get_drive_service(credentials_path=cred_p, token_path=tok_p)

    from googleapiclient.http import MediaFileUpload

    # Resolve optional destination folder ID
    parent_id = drive_folder_id
    if not parent_id and eff_folder:
        parent_id = find_or_create_drive_folder(service, eff_folder)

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

def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``excel`` subcommand arguments onto ``parser``."""
    parser.add_argument("--gpx-dir", type=Path, default=None, help="Override paths.gpx_dir.")
    parser.add_argument("--output", type=Path, default=None, help="Override paths.output_xlsx.")
    parser.add_argument("--no-summary", action="store_true", help="Omit the leading Summary tab.")
    parser.add_argument("--no-weather", action="store_true", help="Omit Weather_Summary / Weather_Hourly tabs.")
    parser.add_argument("--weather-hourly", action="store_true", help="Also add a Weather_Hourly tab (~1 row/hr across the trip).")
    parser.add_argument("--no-biometrics", action="store_true", help="Omit Biometrics_Summary / Biometrics_Hourly tabs.")
    parser.add_argument("--biometrics-hourly", action="store_true", help="Also add a Biometrics_Hourly tab (~1 row/hr across the trip).")
    parser.add_argument("--no-energy", action="store_true", help="Omit Energy_Summary / Energy_Hourly tabs.")
    parser.add_argument("--energy-hourly", action="store_true", help="Also add an Energy_Hourly tab (~1 row/hr across the trip).")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--local-only", action="store_true", help="Build local Excel workbook only (skip Google Drive upload).")
    mode_group.add_argument("--upload-only", action="store_true", help="Skip rebuilding from GPX and upload existing .xlsx.")
    parser.add_argument("--sheet-title", type=str, default=None, help="Override google_drive.default_sheet_title.")
    parser.add_argument("--drive-folder", type=str, default=None, help="Override google_drive.default_drive_folder.")
    parser.add_argument("--drive-folder-id", type=str, default=None, help="Explicit Google Drive folder ID destination.")
    parser.add_argument("--sheet-id", type=str, default=None, help="Explicit existing Google Sheet ID to overwrite in place.")
    parser.add_argument("--force-new", action="store_true", help="Always create a brand-new Google Sheet.")
    parser.add_argument("--credentials", type=Path, default=None, help="Override paths.credentials_path.")
    parser.add_argument("--token", type=Path, default=None, help="Override paths.token_path.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI arguments for Excel / Google Sheets export."""
    parser = argparse.ArgumentParser(
        description="Convert GPX tracks into an Excel workbook and optional Google Sheet."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Execute Excel workbook generation and optional Google Sheets upload."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))

    gpx_dir = args.gpx_dir or cfg.paths.gpx_dir
    xlsx_path = args.output or cfg.paths.output_xlsx

    if not args.upload_only:
        if getattr(args, "no_weather", False):
            cfg = replace(cfg, weather=replace(cfg.weather, excel_summary=False, excel_hourly=False))
        elif getattr(args, "weather_hourly", False):
            cfg = replace(cfg, weather=replace(cfg.weather, excel_hourly=True))
        if getattr(args, "no_biometrics", False):
            cfg = replace(cfg, biometrics=replace(cfg.biometrics, excel_summary=False, excel_hourly=False))
        elif getattr(args, "biometrics_hourly", False):
            cfg = replace(cfg, biometrics=replace(cfg.biometrics, excel_hourly=True))
        if getattr(args, "no_energy", False):
            cfg = replace(cfg, energy=replace(cfg.energy, excel_summary=False, excel_hourly=False))
        elif getattr(args, "energy_hourly", False):
            cfg = replace(cfg, energy=replace(cfg.energy, excel_hourly=True))
        xlsx_path = convert_gpx_dir_to_excel(
            gpx_dir=gpx_dir,
            output_xlsx=xlsx_path,
            include_summary=not args.no_summary,
            include_weather=not getattr(args, "no_weather", False),
            include_weather_hourly=True if getattr(args, "weather_hourly", False) else None,
            include_biometrics=not getattr(args, "no_biometrics", False),
            include_biometrics_hourly=True if getattr(args, "biometrics_hourly", False) else None,
            include_energy=not getattr(args, "no_energy", False),
            include_energy_hourly=True if getattr(args, "energy_hourly", False) else None,
            cfg=cfg,
        )
        snap = save_resolved_config(cfg, command_name="excel")
        print(f"Saved config snap    -> {snap}")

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
            cfg=cfg,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.gpx_excel``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
