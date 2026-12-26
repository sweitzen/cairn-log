"""
cairn-log :: USGS GNIS Geographic Feature Name Client
=====================================================

Queries and caches prominent summits, springs, falls, rapids, canyons, ridges,
and historic camps from the USGS Geographic Names Information System (GNIS)
ArcGIS REST endpoint for collision-avoiding map card annotations.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from cairn_log.domain.constants import GNIS_CACHE_SUBDIR, USER_AGENT
from cairn_log.domain.geo import coords_in_us_3dep_bounds, mercator_to_lonlat

GNIS_QUERY_URL = (
    "https://carto.nationalmap.gov/arcgis/rest/services/geonames/MapServer/0/query"
)

CLASS_CATEGORY_PRIORITY: dict[str, tuple[str, int]] = {
    "Summit": ("peak", 1),
    "Pillar": ("peak", 1),
    "Arch": ("peak", 1),
    "Gap": ("peak", 2),
    "Cliff": ("landform", 2),
    "Spring": ("water", 1),
    "Falls": ("water", 1),
    "Rapids": ("water", 2),
    "Lake": ("water", 2),
    "Stream": ("stream", 3),
    "Valley": ("landform", 3),
    "Basin": ("landform", 3),
    "Ridge": ("landform", 3),
    "Locale": ("cultural", 4),
}


def fetch_gnis_features(
    bounds: tuple[float, float, float, float],
    cache_dir: Path,
    *,
    offline: bool = False,
) -> list[dict[str, Any]]:
    """Fetch prioritized USGS GNIS landform features inside EPSG:3857 ``bounds``."""
    xmin, xmax, ymin, ymax = bounds
    lon0, lat0 = mercator_to_lonlat(xmin, ymin)
    lon1, lat1 = mercator_to_lonlat(xmax, ymax)
    if not coords_in_us_3dep_bounds([(lat0, lon0), (lat1, lon1)]):
        return []

    key = f"gnis_v1|{lon0:.4f},{lat0:.4f},{lon1:.4f},{lat1:.4f}"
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
    req = urllib.request.Request(f"{GNIS_QUERY_URL}?{params}", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return []

    features: list[dict[str, Any]] = []
    for item in (payload.get("features") if isinstance(payload, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes") or {}
        geom = item.get("geometry") or {}
        name = str(attrs.get("gaz_name") or "").strip()
        fclass = str(attrs.get("gaz_featureclass") or "").strip()
        if not name or fclass not in CLASS_CATEGORY_PRIORITY:
            continue
        lon = geom.get("x")
        lat = geom.get("y")
        if not isinstance(lon, (int, float)) or not isinstance(lat, (int, float)):
            continue
        cat, prio = CLASS_CATEGORY_PRIORITY[fclass]
        features.append(
            {
                "name": name,
                "lat": float(lat),
                "lon": float(lon),
                "category": cat,
                "priority": prio,
            }
        )

    features.sort(key=lambda f: (f["priority"], f["name"].lower()))
    try:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text(json.dumps(features), encoding="utf-8")
    except OSError:
        pass
    return features
