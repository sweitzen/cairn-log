"""
cairn-log :: USGS GNIS Geographic Feature Name Client
=====================================================

Queries and caches prominent summits, springs, falls, rapids, canyons, ridges,
and historic camps from the USGS Geographic Names Information System (GNIS)
ArcGIS REST feature sublayers for collision-avoiding map card annotations.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from cairn_log.domain.constants import GNIS_CACHE_SUBDIR, USER_AGENT
from cairn_log.domain.geo import coords_in_us_3dep_bounds, mercator_to_lonlat

GNIS_MAPSERVER_URL = "https://carto.nationalmap.gov/arcgis/rest/services/geonames/MapServer"
# USGS geonames Feature Layer IDs (Layer 0 'Places' & Layer 4 'Physical Points' are non-queryable group layers):
#   5 = Landforms (Summit, Pillar, Arch, Gap, Cliff, Valley, Basin, Ridge, Bench, Bar, Flat)
#   7 = Other Hydrographic Features (Spring, Falls, Rapids, Lake)
#   6 = Streams (Mouth) (Stream, Arroyo)
#   3 = Populated Places, 10 = Crossings, 12 = Historical Cultural-Political Points (Locale)
GNIS_FEATURE_LAYER_IDS: tuple[int, ...] = (5, 7, 6, 3, 10, 12)

CLASS_CATEGORY_PRIORITY: dict[str, tuple[str, int]] = {
    "Summit": ("peak", 1),
    "Pillar": ("peak", 1),
    "Arch": ("peak", 1),
    "Spring": ("water", 1),
    "Falls": ("water", 1),
    "Gap": ("peak", 2),
    "Cliff": ("landform", 2),
    "Rapids": ("water", 2),
    "Lake": ("water", 2),
    "Bench": ("landform", 3),
    "Bar": ("landform", 3),
    "Flat": ("landform", 3),
    "Stream": ("stream", 3),
    "Arroyo": ("stream", 3),
    "Valley": ("landform", 3),
    "Basin": ("landform", 3),
    "Ridge": ("landform", 3),
    "Crossing": ("cultural", 3),
    "Populated Place": ("cultural", 3),
    "Locale": ("cultural", 4),
    "Mine": ("cultural", 4),
}


def _extract_gnis_lonlat(geom: Any) -> tuple[float, float] | None:
    """Extract finite ``(lon, lat)`` from an ArcGIS ``esriGeometryPoint`` or ``esriGeometryMultipoint`` dict."""
    if not isinstance(geom, dict):
        return None
    raw_lon = geom.get("x")
    raw_lat = geom.get("y")
    if raw_lon is None or raw_lat is None:
        pts = geom.get("points")
        if isinstance(pts, list) and pts and isinstance(pts[0], (list, tuple)) and len(pts[0]) >= 2:
            raw_lon, raw_lat = pts[0][0], pts[0][1]
    if (
        isinstance(raw_lon, (int, float))
        and not isinstance(raw_lon, bool)
        and isinstance(raw_lat, (int, float))
        and not isinstance(raw_lat, bool)
    ):
        lon_f, lat_f = float(raw_lon), float(raw_lat)
        if math.isfinite(lon_f) and math.isfinite(lat_f):
            return lon_f, lat_f
    return None


def fetch_gnis_features(
    bounds: tuple[float, float, float, float],
    cache_dir: Path,
    *,
    offline: bool = False,
) -> list[dict[str, Any]]:
    """Fetch prioritized USGS GNIS landform and hydrographic features inside EPSG:3857 ``bounds``."""
    xmin, xmax, ymin, ymax = bounds
    lon0, lat0 = mercator_to_lonlat(xmin, ymin)
    lon1, lat1 = mercator_to_lonlat(xmax, ymax)
    if not coords_in_us_3dep_bounds([(lat0, lon0), (lat1, lon1)]):
        return []

    key = f"gnis_v2|{lon0:.4f},{lat0:.4f},{lon1:.4f},{lat1:.4f}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:18]
    cpath = cache_dir / GNIS_CACHE_SUBDIR / f"{digest}.json"

    if cpath.is_file():
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(cached, list):
                return cached
        except (OSError, ValueError):
            pass

    if offline:
        return []

    params = urllib.parse.urlencode(
        {
            "geometry": f"{lon0:.5f},{lat0:.5f},{lon1:.5f},{lat1:.5f}",
            "geometryType": "esriGeometryEnvelope",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "gaz_name,gaz_featureclass",
            "returnGeometry": "true",
            "outSR": "4326",
            "f": "json",
        }
    )

    features: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, float, float]] = set()
    all_layers_ok = True

    for layer_id in GNIS_FEATURE_LAYER_IDS:
        url = f"{GNIS_MAPSERVER_URL}/{layer_id}/query?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            all_layers_ok = False
            continue

        if not isinstance(payload, dict) or "error" in payload:
            all_layers_ok = False
            continue

        for item in payload.get("features") or []:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes") or {}
            name = str(attrs.get("gaz_name") or "").strip()
            fclass = str(attrs.get("gaz_featureclass") or "").strip()
            if not name or fclass not in CLASS_CATEGORY_PRIORITY:
                continue
            coords = _extract_gnis_lonlat(item.get("geometry"))
            if coords is None:
                continue
            lon_f, lat_f = coords
            dedup_key = (name.lower(), round(lat_f, 4), round(lon_f, 4))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            cat, prio = CLASS_CATEGORY_PRIORITY[fclass]
            features.append(
                {
                    "name": name,
                    "lat": lat_f,
                    "lon": lon_f,
                    "category": cat,
                    "priority": prio,
                }
            )

    features.sort(key=lambda f: (f["priority"], f["name"].lower()))
    if all_layers_ok:
        try:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            cpath.write_text(json.dumps(features), encoding="utf-8")
        except OSError:
            pass
    return features
