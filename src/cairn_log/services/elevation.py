"""
cairn-log :: 3-Tier Trackpoint Elevation Enrichment Client (`elevation.py`)
===========================================================================

Populates missing GPX trackpoint elevations across three explicit, config-free
service tiers without depending on ``cairn_log.config``:
  1. Cached chunked USGS 3DEP 10 m float32 DEM rasters (``services.dem``)
  2. HeiGIT OpenElevationService ``v0/line`` batch queries with SHA-1 disk caching
  3. Distance-weighted linear interpolation across anchor EXIF altitudes
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from cairn_log.domain.geo import (
    compute_framed_mercator_bounds,
    coords_in_us_3dep_bounds,
    haversine_m,
    m_to_mi,
)
from cairn_log.services.dem import bilinear_sample_dem_m, fetch_cached_dem_grid
from cairn_log.services.ors_routing import OrsRateLimiter, TrackPointRec, ors_post_json

ORS_ELEVATION_LINE_URL = "https://api.heigit.org/openelevationservice/v0/line"


def _enrich_elevations_3dep(pts: list[TrackPointRec], dem_cache_dir: Path, offline: bool) -> int:
    """Populate ``ele_m`` from cached chunked USGS 3DEP 10 m DEM rasters."""
    us_pts = [p for p in pts if coords_in_us_3dep_bounds([(p.lat, p.lon)])]
    if not us_pts:
        return 0
    chunks: list[list[TrackPointRec]] = []
    cur: list[TrackPointRec] = []
    min_lat = max_lat = min_lon = max_lon = 0.0
    for pt in us_pts:
        if not cur:
            cur = [pt]
            min_lat = max_lat = pt.lat
            min_lon = max_lon = pt.lon
            continue
        c_min_lat, c_max_lat = min(min_lat, pt.lat), max(max_lat, pt.lat)
        c_min_lon, c_max_lon = min(min_lon, pt.lon), max(max_lon, pt.lon)
        if m_to_mi(haversine_m(c_min_lat, c_min_lon, c_max_lat, c_max_lon)) > 12.0:
            chunks.append(cur)
            cur = [pt]
            min_lat = max_lat = pt.lat
            min_lon = max_lon = pt.lon
        else:
            cur.append(pt)
            min_lat, max_lat, min_lon, max_lon = c_min_lat, c_max_lat, c_min_lon, c_max_lon
    if cur:
        chunks.append(cur)

    filled = 0
    for chunk in chunks:
        bounds = compute_framed_mercator_bounds([(p.lon, p.lat) for p in chunk], 1.5, 0.12, 0.35)
        dem_ft = fetch_cached_dem_grid(bounds, 420, 280, dem_cache_dir, offline=offline, max_dim=420)
        if dem_ft is None:
            continue
        for pt in chunk:
            val_m = bilinear_sample_dem_m(dem_ft, bounds, pt.lat, pt.lon)
            if val_m is not None:
                pt.ele_m = val_m
                filled += 1
    return filled


def _enrich_elevations_ors(
    pts: list[TrackPointRec],
    ors_cache_dir: Path,
    api_key: str | None,
    offline: bool,
    *,
    rate_limiter: OrsRateLimiter | None = None,
) -> int:
    """Populate missing ``ele_m`` values via HeiGIT ``openelevationservice/v0/line``."""
    missing = [i for i, p in enumerate(pts) if p.ele_m is None]
    if not missing:
        return 0
    filled = 0
    cache_root = ors_cache_dir / "elevation"
    for start in range(0, len(missing), 200):
        batch_idx = missing[start : start + 200]
        coords = [[round(pts[i].lon, 6), round(pts[i].lat, 6)] for i in batch_idx]
        coords_req = [coords[0], coords[0]] if len(coords) == 1 else coords
        digest = hashlib.sha1(json.dumps(coords_req).encode("utf-8")).hexdigest()[:18]
        cpath = cache_root / f"{digest}.json"
        eles: list[float] | None = None
        if cpath.is_file():
            try:
                loaded = json.loads(cpath.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    eles = [float(v) for v in loaded]
            except (OSError, ValueError, TypeError):
                eles = None
        if eles is None and not offline and api_key:
            resp = ors_post_json(
                ORS_ELEVATION_LINE_URL,
                {"format_in": "polyline", "format_out": "polyline", "geometry": coords_req},
                api_key,
                rate_limiter=rate_limiter,
            )
            raw_geom = (resp or {}).get("geometry")
            if isinstance(raw_geom, list) and len(raw_geom) >= len(batch_idx):
                parsed = [float(c[2]) for c in raw_geom[: len(batch_idx)] if len(c) >= 3 and c[2] is not None]
                if len(parsed) == len(batch_idx):
                    eles = parsed
                    try:
                        cpath.parent.mkdir(parents=True, exist_ok=True)
                        cpath.write_text(json.dumps(eles), encoding="utf-8")
                    except OSError:
                        pass
        if eles and len(eles) == len(batch_idx):
            for i, ele_m in zip(batch_idx, eles):
                pts[i].ele_m = ele_m
                filled += 1
    return filled


def _fill_linear_missing_elevations(pts: list[TrackPointRec]) -> None:
    """Linearly interpolate remaining ``None`` elevations by cumulative distance."""
    valid = [i for i, p in enumerate(pts) if p.ele_m is not None]
    if not valid or len(valid) == len(pts):
        return
    for i in range(0, valid[0]):
        pts[i].ele_m = pts[valid[0]].ele_m
    for i in range(valid[-1] + 1, len(pts)):
        pts[i].ele_m = pts[valid[-1]].ele_m
    for a_pos in range(len(valid) - 1):
        i0, i1 = valid[a_pos], valid[a_pos + 1]
        if i1 - i0 <= 1:
            continue
        e0, e1 = pts[i0].ele_m, pts[i1].ele_m
        if e0 is None or e1 is None:
            continue
        cum = [0.0]
        for k in range(i0, i1):
            cum.append(cum[-1] + haversine_m(pts[k].lat, pts[k].lon, pts[k + 1].lat, pts[k + 1].lon))
        total_d = cum[-1]
        for k in range(i0 + 1, i1):
            frac = (cum[k - i0] / total_d) if total_d > 0.0 else ((k - i0) / (i1 - i0))
            pts[k].ele_m = e0 + frac * (e1 - e0)


def enrich_track_elevations(
    pts: list[TrackPointRec],
    *,
    api_key: str | None = None,
    offline: bool = False,
    elevation_source: str = "auto",
    dem_cache_dir: Path = Path(".cache/tiles"),
    ors_cache_dir: Path = Path(".cache/ors"),
    routed_mode: bool = False,
    rate_limiter: OrsRateLimiter | None = None,
) -> str:
    """Apply 3-tier elevation enrichment (``auto``, ``3dep``, ``ors``, ``exif``, ``none``)."""
    mode = elevation_source or "auto"
    if mode == "none":
        for p in pts:
            p.ele_m = None
        return "none"
    if mode == "exif":
        _fill_linear_missing_elevations(pts)
        return "exif"
    if mode == "3dep":
        n_3dep = _enrich_elevations_3dep(pts, dem_cache_dir, offline)
        _fill_linear_missing_elevations(pts)
        return "3dep" if n_3dep > 0 else "exif"
    if mode == "ors":
        already = sum(1 for p in pts if p.ele_m is not None)
        n_ors = _enrich_elevations_ors(pts, ors_cache_dir, api_key, offline, rate_limiter=rate_limiter)
        _fill_linear_missing_elevations(pts)
        return "ors" if (already > 0 or n_ors > 0) else "exif"

    preexisting = [p.ele_m for p in pts]
    n_3dep = _enrich_elevations_3dep(pts, dem_cache_dir, offline)
    if n_3dep >= max(1, int(len(pts) * 0.6)):
        _fill_linear_missing_elevations(pts)
        return "3dep"
    for p, prev_e in zip(pts, preexisting):
        if p.ele_m is None and prev_e is not None:
            p.ele_m = prev_e
    n_ors = _enrich_elevations_ors(pts, ors_cache_dir, api_key, offline, rate_limiter=rate_limiter)
    _fill_linear_missing_elevations(pts)
    if n_3dep > 0:
        return "3dep+ors" if n_ors > 0 else "3dep+exif"
    if n_ors > 0 or any(e is not None for e in preexisting):
        return "ors" if (routed_mode or n_ors > 0) else "exif"
    return "none"


__all__ = ["ORS_ELEVATION_LINE_URL", "TrackPointRec", "enrich_track_elevations"]
