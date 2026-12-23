"""
cairn-log :: USGS GNIS Vector Geographic Feature Query & Caching
================================================================

Queries the USGS Geographic Names Information System (GNIS) ArcGIS REST service
for named landforms, canyons, peaks, springs, streams, and historic sites
within a map bounding box, caches results locally under ``.cache/``, and ranks
features by prominence for collision-avoiding label placement in ``cairn maps``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from cairn_log.terrain.tiles import download_bytes

USGS_GNIS_QUERY_BASE = "https://carto.nationalmap.gov/arcgis/rest/services/geonames/MapServer"
USGS_GNIS_QUERY_LAYERS: tuple[tuple[int, str], ...] = (
    (5, "landforms"),
    (7, "hydro"),
    (6, "streams"),
    (12, "historical"),
)

GNIS_CLASS_PRIORITY: dict[str, tuple[int, str]] = {
    "summit": (1, "peak"),
    "pillar": (1, "peak"),
    "arch": (1, "peak"),
    "cape": (1, "peak"),
    "cliff": (1, "peak"),
    "gap": (1, "peak"),
    "crater": (1, "peak"),
    "spring": (2, "water"),
    "rapids": (2, "water"),
    "falls": (2, "water"),
    "lake": (2, "water"),
    "reservoir": (2, "water"),
    "bend": (2, "water"),
    "bar": (3, "water"),
    "stream": (3, "stream"),
    "ridge": (2, "landform"),
    "bench": (2, "landform"),
    "basin": (2, "landform"),
    "valley": (3, "landform"),
    "range": (3, "landform"),
    "flat": (3, "landform"),
    "slope": (3, "landform"),
    "area": (3, "landform"),
    "trail": (2, "cultural"),
    "locale": (3, "cultural"),
    "park": (3, "cultural"),
    "mine": (4, "cultural"),
    "building": (4, "cultural"),
    "populated place": (4, "cultural"),
}

GNIS_IGNORED_CLASSES: frozenset[str] = frozenset({
    "cemetery", "church", "school", "post office", "hospital", "tower", "well", "oilfield", "civil",
})


def _clean_gnis_feature_name(raw_name: str) -> str:
    """Shorten verbose GNIS suffixes like ``'(historical)'`` for compact map labels."""
    return re.sub(r"\s*\(historical\)\s*$", " (Hist.)", raw_name.strip(), flags=re.IGNORECASE)


def _query_cached_gnis_layer(
    layer_id: int,
    layer_tag: str,
    bounds: tuple[float, float, float, float],
    cache_dir: Path,
    offline: bool = False,
) -> list[dict]:
    """Query one USGS GNIS MapServer layer inside ``bounds`` (cached as JSON on disk)."""
    xmin, xmax, ymin, ymax = bounds
    q_box = (
        math.floor(xmin / 50.0) * 50.0,
        math.floor(ymin / 50.0) * 50.0,
        math.ceil(xmax / 50.0) * 50.0,
        math.ceil(ymax / 50.0) * 50.0,
    )
    key_str = f"gnis_{layer_id}|{q_box[0]:.0f},{q_box[1]:.0f},{q_box[2]:.0f},{q_box[3]:.0f}"
    digest = hashlib.sha1(key_str.encode("utf-8")).hexdigest()[:16]
    cache_path = cache_dir / "gnis" / f"L{layer_id}_{layer_tag}" / f"{digest}.json"

    data: dict[str, Any] | None = None
    if cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            data = None

    if data is None:
        if offline:
            return []
        params = urllib.parse.urlencode(
            {
                "where": "1=1",
                "geometry": f"{q_box[0]:.1f},{q_box[1]:.1f},{q_box[2]:.1f},{q_box[3]:.1f}",
                "geometryType": "esriGeometryEnvelope",
                "inSR": "3857",
                "spatialRel": "esriSpatialRelIntersects",
                "outFields": "gaz_name,gaz_featureclass",
                "returnGeometry": "true",
                "outSR": "4326",
                "resultRecordCount": "100",
                "f": "json",
            }
        )
        raw = download_bytes(f"{USGS_GNIS_QUERY_BASE}/{layer_id}/query?{params}", timeout_sec=12.0, retries=1)
        if not raw:
            return []
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(data, dict) and "features" in data:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(data), encoding="utf-8")
            else:
                return []
        except (OSError, ValueError, json.JSONDecodeError):
            return []

    out: list[dict] = []
    for feat in data.get("features") or []:
        attrs = feat.get("attributes") or {}
        geom = feat.get("geometry") or {}
        raw_name = str(attrs.get("gaz_name") or "").strip()
        fclass = str(attrs.get("gaz_featureclass") or "").strip().lower()
        lon = geom.get("x")
        lat = geom.get("y")
        if not raw_name or lon is None or lat is None or fclass in GNIS_IGNORED_CLASSES:
            continue
        prio, category = GNIS_CLASS_PRIORITY.get(fclass, (3, "landform"))
        if layer_id == 12:
            prio = max(prio, 3)
            category = "cultural"
        out.append(
            {
                "name": _clean_gnis_feature_name(raw_name),
                "lat": float(lat),
                "lon": float(lon),
                "feature_class": fclass,
                "category": category,
                "priority": prio,
                "source": "gnis",
            }
        )
    return out


def fetch_gnis_features(
    bounds: tuple[float, float, float, float],
    cache_dir: Path,
    offline: bool = False,
) -> list[dict]:
    """Fetch and deduplicate prominent USGS GNIS geographic features within ``bounds``."""
    all_feats: list[dict] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(_query_cached_gnis_layer, lid, ltag, bounds, cache_dir, offline)
            for lid, ltag in USGS_GNIS_QUERY_LAYERS
        ]
        for fut in as_completed(futs):
            try:
                all_feats.extend(fut.result())
            except (OSError, ValueError):
                continue

    best_by_name: dict[str, dict] = {}
    for f in all_feats:
        key = f["name"].lower()
        prev = best_by_name.get(key)
        if prev is None or f["priority"] < prev["priority"]:
            best_by_name[key] = f

    return sorted(best_by_name.values(), key=lambda x: (x["priority"], x["name"].lower()))
