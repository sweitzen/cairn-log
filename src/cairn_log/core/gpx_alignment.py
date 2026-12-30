"""
cairn-log :: Named Waypoint CSV Loader & Photo-to-GPX Alignment Engine
======================================================================

Loads optional user-authored ``waypoints.csv`` landmark tables and evaluates
photo-to-GPX spatial interpolation error, spatial outliers, and median-error-
minimizing camera clock-skew hints for ``cairn check`` and story-unit planning.
"""

from __future__ import annotations

import csv
import math
from pathlib import Path
import statistics
from typing import Any

from cairn_log.core.gpx_io import interpolate_gpx
from cairn_log.domain.geo import haversine_ft
from cairn_log.domain.yaml_io import coerce_opt_finite_float

WAYPOINT_NAME_COLS: tuple[str, ...] = ("name", "waypoint_name", "waypoint", "wpt_name", "wpt", "title", "label", "feature", "landmark")
WAYPOINT_LAT_COLS: tuple[str, ...] = ("lat", "latitude", "y")
WAYPOINT_LON_COLS: tuple[str, ...] = ("lon", "lng", "long", "longitude", "x")
WAYPOINT_ELE_COLS: tuple[str, ...] = ("ele_ft", "elevation_ft", "elev_ft", "altitude_ft")


def _first_present(norm: dict[str, str], keys: tuple[str, ...]) -> str:
    """Return the first non-empty value in ``norm`` matching ``keys``."""
    for key in keys:
        if norm.get(key):
            return norm[key]
    return ""


def load_optional_waypoints(
    waypoints_csv: Path | None,
    *,
    warnings_out: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Load named landmarks from an optional ``waypoints.csv`` file."""
    if waypoints_csv is None or not waypoints_csv.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        raw_lines = waypoints_csv.read_text(encoding="utf-8-sig").splitlines(keepends=True)
        active = [(ln_no, ln) for ln_no, ln in enumerate(raw_lines, start=1) if ln.strip() and not ln.lstrip().startswith("#")]
        if not active:
            return []
        reader = csv.DictReader(line for _, line in active)
        headers = {str(h).strip().lower() for h in (reader.fieldnames or []) if h is not None}
        if not (headers & set(WAYPOINT_NAME_COLS) and headers & set(WAYPOINT_LAT_COLS) and headers & set(WAYPOINT_LON_COLS)):
            if warnings_out is not None:
                warnings_out.append(
                    f"{waypoints_csv.name}: unrecognized CSV header {list(reader.fieldnames or [])}; "
                    "expected name/Waypoint_Name, lat/Latitude, and lon/Longitude columns."
                )
            return []
        data_line_nums = [ln_no for ln_no, _ in active[1:]]
        for idx, row in enumerate(reader):
            row_idx = data_line_nums[idx] if idx < len(data_line_nums) else (idx + 2)
            norm = {str(k).strip().lower(): str(v).strip() for k, v in row.items() if k is not None and v is not None}
            if not any(norm.values()):
                continue
            name = _first_present(norm, WAYPOINT_NAME_COLS)
            lat_s = _first_present(norm, WAYPOINT_LAT_COLS)
            lon_s = _first_present(norm, WAYPOINT_LON_COLS)
            lat_v = coerce_opt_finite_float(lat_s) if lat_s else None
            lon_v = coerce_opt_finite_float(lon_s) if lon_s else None
            if not name or lat_v is None or lon_v is None or not (-90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0):
                if warnings_out is not None:
                    warnings_out.append(f"{waypoints_csv.name} row {row_idx}: skipped incomplete or out-of-bounds waypoint.")
                continue
            ele_s = _first_present(norm, WAYPOINT_ELE_COLS)
            ele_ft: float | None = None
            if ele_s:
                ele_ft = coerce_opt_finite_float(ele_s)
                if ele_ft is None or not math.isfinite(ele_ft):
                    if warnings_out is not None:
                        warnings_out.append(f"{waypoints_csv.name} row {row_idx}: skipped non-finite elevation {ele_s!r}.")
                    continue
            rec: dict[str, Any] = {"name": name, "lat": lat_v, "lon": lon_v, "ele_ft": ele_ft, "source": waypoints_csv.name}
            if norm.get("category") or norm.get("type"):
                rec["category"] = norm.get("category") or norm.get("type")
            if norm.get("description") or norm.get("notes") or norm.get("note"):
                rec["description"] = norm.get("description") or norm.get("notes") or norm.get("note")
            out.append(rec)
    except OSError as exc:
        if warnings_out is not None:
            warnings_out.append(f"{waypoints_csv.name}: failed to read CSV ({exc}).")
        return []
    return out


def estimate_best_clock_offset_sec(
    geotagged_items: list[dict[str, Any]],
    gpx: dict[str, Any],
) -> tuple[int, float]:
    """Grid-search camera clock offsets in ``[-600, +600]`` seconds minimizing median spatial error."""
    if not geotagged_items:
        return 0, 0.0

    def _median_err_ft(offset_s: int) -> float:
        """Compute median photo-to-GPX spatial error (ft) at ``offset_s`` seconds."""
        return statistics.median(
            haversine_ft(float(it["exif_lat"]), float(it["exif_lon"]), pos["gpx_lat"], pos["gpx_lon"])
            for it in geotagged_items
            for pos in (interpolate_gpx(gpx, float(it["ts"]) + offset_s),)
        )

    best_offset = 0
    best_med = _median_err_ft(0)
    for cand in range(-600, 601, 15):
        if cand == 0:
            continue
        med = _median_err_ft(cand)
        if med + 1e-6 < best_med or (abs(med - best_med) <= 1e-6 and abs(cand) < abs(best_offset)):
            best_med = med
            best_offset = cand
    return best_offset, best_med


def evaluate_photo_gpx_alignment(
    target_dates: list[str],
    gpx_by_date: dict[str, dict[str, Any]],
    items_by_date: dict[str, list[dict[str, Any]]],
    *,
    outlier_ft: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute per-day photo-to-GPX spatial error summaries, clock-skew hints, and outlier records."""
    day_rows: list[dict[str, Any]] = []
    outliers: list[dict[str, Any]] = []

    for d_str in target_dates:
        gpx = gpx_by_date.get(d_str)
        day_items = items_by_date.get(d_str, [])
        geo_items = [it for it in day_items if it.get("exif_lat") is not None and it.get("exif_lon") is not None]
        if gpx is None:
            day_rows.append({
                "date_str": d_str, "gpx_filename": None, "media_count": len(day_items),
                "geotagged_count": len(geo_items), "median_err_ft": None, "max_err_ft": None,
                "outlier_count": None, "best_offset_sec": 0, "best_median_ft": 0.0,
            })
            continue

        errs: list[float] = []
        day_outliers = 0
        for it in geo_items:
            interp = interpolate_gpx(gpx, float(it["ts"]))
            err = haversine_ft(float(it["exif_lat"]), float(it["exif_lon"]), interp["gpx_lat"], interp["gpx_lon"])
            errs.append(err)
            if err > outlier_ft:
                day_outliers += 1
                outliers.append({
                    "date_str": d_str, "filename": str(it["filename"]), "time_local": it["time_local"],
                    "error_ft": err, "phase": str(interp["phase"]), "nearest_gap_sec": float(interp["nearest_gap_sec"]),
                })

        best_off, best_med = estimate_best_clock_offset_sec(geo_items, gpx)
        day_rows.append({
            "date_str": d_str, "gpx_filename": str(gpx["filename"]), "media_count": len(day_items),
            "geotagged_count": len(geo_items), "median_err_ft": statistics.median(errs) if errs else None,
            "max_err_ft": max(errs) if errs else None, "outlier_count": day_outliers,
            "best_offset_sec": best_off, "best_median_ft": best_med,
        })

    return day_rows, outliers


__all__ = [
    "estimate_best_clock_offset_sec",
    "evaluate_photo_gpx_alignment",
    "load_optional_waypoints",
]
