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


def load_optional_waypoints(waypoints_csv: Path | None) -> list[dict[str, Any]]:
    """Load named landmarks from an optional ``waypoints.csv`` file (``name,lat,lon[,ele_ft]``)."""
    if waypoints_csv is None or not waypoints_csv.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        with waypoints_csv.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                norm = {
                    str(k).strip().lower(): str(v).strip()
                    for k, v in row.items()
                    if k is not None and v is not None
                }
                name = norm.get("name") or norm.get("title") or norm.get("label") or ""
                lat_s = norm.get("lat") or norm.get("latitude") or ""
                lon_s = norm.get("lon") or norm.get("lng") or norm.get("longitude") or ""
                if not (name and lat_s and lon_s):
                    continue
                lat_v = coerce_opt_finite_float(lat_s)
                lon_v = coerce_opt_finite_float(lon_s)
                if lat_v is None or lon_v is None or not (-90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0):
                    continue
                ele_s = norm.get("ele_ft") or norm.get("elevation_ft") or ""
                if ele_s:
                    ele_ft = coerce_opt_finite_float(ele_s)
                    if ele_ft is None or not math.isfinite(ele_ft):
                        continue
                else:
                    ele_ft = None
                out.append({
                    "name": name,
                    "lat": lat_v,
                    "lon": lon_v,
                    "ele_ft": ele_ft,
                    "source": waypoints_csv.name,
                })
    except OSError:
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
                "date_str": d_str,
                "gpx_filename": None,
                "media_count": len(day_items),
                "geotagged_count": len(geo_items),
                "median_err_ft": None,
                "max_err_ft": None,
                "outlier_count": None,
                "best_offset_sec": 0,
                "best_median_ft": 0.0,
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
                    "date_str": d_str,
                    "filename": str(it["filename"]),
                    "time_local": it["time_local"],
                    "error_ft": err,
                    "phase": str(interp["phase"]),
                    "nearest_gap_sec": float(interp["nearest_gap_sec"]),
                })

        best_off, best_med = estimate_best_clock_offset_sec(geo_items, gpx)
        day_rows.append({
            "date_str": d_str,
            "gpx_filename": str(gpx["filename"]),
            "media_count": len(day_items),
            "geotagged_count": len(geo_items),
            "median_err_ft": statistics.median(errs) if errs else None,
            "max_err_ft": max(errs) if errs else None,
            "outlier_count": day_outliers,
            "best_offset_sec": best_off,
            "best_median_ft": best_med,
        })

    return day_rows, outliers


__all__ = [
    "estimate_best_clock_offset_sec",
    "evaluate_photo_gpx_alignment",
    "load_optional_waypoints",
]
