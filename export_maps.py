"""
cairn-log :: Annotated Topo Map Cards & onX Backcountry GPX Exporter
====================================================================

Purpose
-------
Generates publication-ready 2D annotated topographic/satellite-hybrid map cards
and optional onX Backcountry-ready annotated GPX files from your ``cairn-log``
trip data:

1. **Full-Day Overview Map (``DayXX_overview_map.jpg``):**
   Frames the entire day's GPX route with distinct alternating colors for each
   story unit, clean numbered Start/Stop annotations (``01``, ``02``, ...),
   optional named route waypoints, scale bar, North arrow, and a paired
   full-day smoothed elevation profile with shaded unit bands.
2. **Zoomed Story-Unit Maps (``DayXX_YY_map.jpg``):**
   Zooms tightly onto each story unit (with a configurable minimum map span so
   basemap tiles stay sharp), overlaying the muted full-day track, bold active
   unit segment, screen-space clustered numbered photo/video pins (matching
   ``manifest.md`` ``#01``..``#NN`` 1-to-1 while excluding ``*_GPS Status.jpg``
   telemetry screenshots), translucent camera-facing FOV wedges resolved via a
   3-tier bearing lookup, and a paired full-day elevation profile highlighting
   the active unit.
3. **Annotated GPX Exports for onX Backcountry (``DayXX_YYYY-MM-DD_annotated.gpx``):**
   Opt-in via ``--gpx`` / ``--gpx-only`` (or ``annotated_gpx.enabled: true`` in
   ``config.yml``). Exports valid GPX 1.1 containing the unaltered full-day
   context ``<trk>``, one sliced selectable ``<trk>`` per active trail story
   unit (so you can recolor a single unit's segment in onX), and Start/End
   ``<wpt>`` pins (merging stationary camp units into a single pin). Pass
   ``--combine-gpx`` to also build one master ``output/trip_annotated.gpx``.

This module is strictly non-destructive: original files in ``data/`` are never
modified, and all generated maps, archived copies of each day's source ``.gpx``
track (enabled by default via ``maps.archive_source_gpx``; override with
``--no-archive-gpx``), and optional annotated GPX files are written into a
dedicated ``output/<YYYY-MM-DD>/_maps/`` folder—keeping them isolated from both
``export_units.py``'s ``_review/`` rebuilds and ``media_metadata_tagger.py``'s
strict 1-to-1 ``DayXX_YY/`` file count checks.

Basemap Note (USGS 2026 Retirement Handled Automatically)
---------------------------------------------------------
USGS retired its pre-flattened ``USGSImageryTopo`` service on November 16, 2026.
``cairn-log``'s default ``USGS.Hybrid`` preset (also aliased as
``USGS.USImageryTopo``) reconstructs the exact USGS Satellite + Topo Hybrid
client-side using USGS's active National Map services:
  - Base tiles: ``USGSImageryOnly`` (cached Web Mercator XYZ tiles, z <= 16)
  - Overlay 1 : ``carto.nationalmap.gov`` 3DEP ``contours`` (transparent PNG32)
  - Overlay 2 : ``carto.nationalmap.gov`` GNIS ``geonames`` (transparent PNG32)

All downloaded tiles and overlays are cached locally in ``.cache/map_tiles/``
so tweaking styling or regenerating maps takes only a few seconds.

3-Tier Camera Bearing Lookup
----------------------------
1. **Tier 1 — Native EXIF:** Reads ``EXIF:GPSImgDirection`` (and ref ``T``/``M``).
2. **Tier 2 — Description Captions:** When EXIF bearing is absent and a matching
   ``DayXX_YY_descriptions.md`` exists, parses explicit viewing-verb phrases
   (e.g., *"looking NNW"*, *"facing east-southeast"*, *"panning from WNW to NNE"*)
   while ignoring proper nouns like *"South Rim"* or *"North Rim"*.
3. **Tier 3 — Pin Only:** Plots a clean numbered pin with no directional wedge
   when neither source provides a bearing (never guesses from travel heading).

Dependencies
------------
- Standard ``cairn-log`` core packages (``gpxpy``, ``Pillow``, ``PyYAML``)
- ``matplotlib>=3.8.0`` (only required when rendering map cards; ``--gpx-only``
  and ``--dry-run`` work without ``matplotlib`` installed)

Usage Examples
--------------
Render Day 1 overview + zoomed story-unit map cards (uses ``config.yml`` defaults)::

    python export_maps.py --day 1

Render map cards AND export annotated GPX files for Days 1–4::

    python export_maps.py --day 1 2 3 4 --gpx

Render all days + per-day GPX + one combined master GPX for onX Backcountry::

    python export_maps.py --all --gpx --combine-gpx

Export annotated GPX files only (no tile downloads or matplotlib required)::

    python export_maps.py --all --gpx-only --combine-gpx

Spot-render specific story units with a different basemap preset::

    python export_maps.py --unit Day01_01 Day01_03 --basemap USGS.USTopo

Preview planned outputs without downloading tiles or writing files::

    python export_maps.py --all --gpx --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import gpxpy.gpx
from PIL import ExifTags, Image, ImageFilter

from config import CairnConfig, DEFAULT_CONFIG_PATH, load_config
from export_units import (
    build_trip_plan,
    compute_unit_summary,
    effective_coords,
    extract_media_item,
    format_duration,
    gap_metrics,
    haversine_m,
    interpolate_gpx,
    load_optional_waypoints,
    m_to_ft,
    m_to_mi,
    select_target_days,
)
from media_metadata_tagger import (
    StoryUnitDescription,
    discover_description_files,
    parse_description_file,
)


# =============================================================================
# Basemap Presets & Cartographic Palette
# =============================================================================

EARTH_MERCATOR_RADIUS_M = 6_378_137.0
INITIAL_RES_M_PER_PX = 2.0 * math.pi * EARTH_MERCATOR_RADIUS_M / 256.0  # 156543.0339...
USER_AGENT = "cairn-log/1.0 (+https://github.com/cairn-log; local hiking map tool)"
# Leaf layer IDs on USGS 3DEP contours/MapServer for Index Contours + Index Labels only
# (omits dense intermediate/supplemental lines that obscure steep canyon walls at wide zoom)
USGS_CONTOUR_INDEX_LAYERS = "show:1,2,3,4,5,6,7,8,10,11,15,16,21,25,29,33"


@dataclass(frozen=True)
class BasemapPreset:
    """Tile and dynamic-overlay definition for a 2D map basemap."""

    name: str
    slug: str
    base_url: str
    max_zoom: int
    attribution: str
    overlay_xyz_urls: tuple[tuple[str, str], ...] = ()
    overlay_export_urls: tuple[tuple[str, str], ...] = ()


# USGS GNIS ArcGIS REST query endpoint for prominent vector feature names
USGS_GNIS_QUERY_BASE = "https://carto.nationalmap.gov/arcgis/rest/services/geonames/MapServer"
# USGS 3DEP Elevation ImageServer endpoint for 32-bit float GeoTIFF DEM grids (zero GDAL)
USGS_3DEP_DEM_EXPORT_URL = "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer/exportImage"
# GNIS layers: 5=Landforms, 7=Other Hydrographic (Springs/Rapids/Falls), 6=Streams (Mouth), 12=Historical Cultural
USGS_GNIS_QUERY_LAYERS: tuple[tuple[int, str], ...] = (
    (5, "landforms"),
    (7, "hydro"),
    (6, "streams"),
    (12, "historical"),
)

BASEMAP_PRESETS: dict[str, BasemapPreset] = {
    "Esri.TopoHybrid": BasemapPreset(
        name="Esri.TopoHybrid",
        slug="esri_world_imagery",
        base_url="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        max_zoom=18,
        attribution="Basemap: Esri World Imagery + USGS 3DEP Contours & GNIS",
        overlay_xyz_urls=(
            (
                "esri_ref_labels",
                "https://services.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
            ),
        ),
        overlay_export_urls=(
            ("usgs_contours", "https://carto.nationalmap.gov/arcgis/rest/services/contours/MapServer/export"),
        ),
    ),
    "USGS.Hybrid": BasemapPreset(
        name="USGS.Hybrid",
        slug="usgs_imagery_only",
        base_url="https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
        max_zoom=16,
        attribution="Basemap: USGS National Map (Imagery + 3DEP Contours & GNIS)",
        overlay_export_urls=(
            ("usgs_contours", "https://carto.nationalmap.gov/arcgis/rest/services/contours/MapServer/export"),
        ),
    ),
    "USGS.USTopo": BasemapPreset(
        name="USGS.USTopo",
        slug="usgs_topo",
        base_url="https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{z}/{y}/{x}",
        max_zoom=16,
        attribution="Basemap: USGS The National Map (US Topo)",
    ),
    "USGS.USImagery": BasemapPreset(
        name="USGS.USImagery",
        slug="usgs_imagery_only",
        base_url="https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
        max_zoom=16,
        attribution="Basemap: USGS The National Map (Orthoimagery)",
    ),
    "Esri.Hybrid": BasemapPreset(
        name="Esri.Hybrid",
        slug="esri_world_imagery",
        base_url="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        max_zoom=18,
        attribution="Basemap: Esri World Imagery & Boundaries/Places",
        overlay_xyz_urls=(
            (
                "esri_ref_labels",
                "https://services.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
            ),
        ),
    ),
    "OpenTopoMap": BasemapPreset(
        name="OpenTopoMap",
        slug="opentopomap",
        base_url="https://tile.opentopomap.org/{z}/{x}/{y}.png",
        max_zoom=17,
        attribution="Basemap: OpenTopoMap (CC-BY-SA) / OpenStreetMap contributors",
    ),
}

# Friendly aliases (including retired USGS.USImageryTopo -> live USGS.Hybrid)
BASEMAP_ALIASES: dict[str, str] = {
    "esri.topohybrid": "Esri.TopoHybrid",
    "esri.topo": "Esri.TopoHybrid",
    "usgs.usimagerytopo": "USGS.Hybrid",
    "usgs.imagerytopo": "USGS.Hybrid",
    "usgs.hybrid": "USGS.Hybrid",
    "usgs.ustopo": "USGS.USTopo",
    "usgs.topo": "USGS.USTopo",
    "usgs.usimagery": "USGS.USImagery",
    "usgs.imagery": "USGS.USImagery",
    "esri.hybrid": "Esri.Hybrid",
    "opentopomap": "OpenTopoMap",
}

# High-contrast alternating unit colors for Day Overview maps
OVERVIEW_UNIT_PALETTE: list[str] = [
    "#FF6B2B",  # Coral orange
    "#22D3EE",  # Cyan
    "#FACC15",  # Gold
    "#34D399",  # Emerald
    "#F472B6",  # Rose/magenta
    "#60A5FA",  # Sky blue
    "#FB923C",  # Amber
    "#A3E635",  # Lime
    "#C084FC",  # Violet
    "#2DD4BF",  # Teal
]

# Dark card theme colors (matches export_units.py visual style)
CARD_BG_HEX = "#11151C"
PANEL_BG_HEX = "#1A202C"
BORDER_HEX = "#334155"
TEXT_PRIMARY_HEX = "#F8FAFC"
TEXT_MUTED_HEX = "#CBD5E1"
START_PIN_HEX = "#22C55E"
END_PIN_HEX = "#EF4444"
CAMP_PIN_HEX = "#F59E0B"


def resolve_basemap_preset(name: str) -> BasemapPreset:
    """Resolve a basemap preset name or alias into a ``BasemapPreset``."""
    raw = name.strip()
    if raw in BASEMAP_PRESETS:
        return BASEMAP_PRESETS[raw]
    low = raw.lower()
    if low in BASEMAP_ALIASES:
        canonical = BASEMAP_ALIASES[low]
        if low in {"usgs.usimagerytopo", "usgs.imagerytopo"}:
            print(
                "[MAP NOTE] USGS retired USGSImageryTopo on Nov 16, 2026; "
                "using live composite preset 'USGS.Hybrid' (USGSImageryOnly + Contours + Geonames)."
            )
        return BASEMAP_PRESETS[canonical]
    valid = ", ".join(BASEMAP_PRESETS.keys())
    raise ValueError(f"Unknown basemap preset '{name}'. Available presets: {valid}")


# =============================================================================
# Web Mercator (EPSG:3857) Projection & Tile Stitcher
# =============================================================================

def lonlat_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    """Project WGS84 ``(lon, lat)`` in degrees to Web Mercator ``(x, y)`` meters."""
    clamped_lat = max(-85.05112878, min(85.05112878, lat))
    x = math.radians(lon) * EARTH_MERCATOR_RADIUS_M
    y = math.log(math.tan(math.pi / 4.0 + math.radians(clamped_lat) / 2.0)) * EARTH_MERCATOR_RADIUS_M
    return x, y


def mercator_to_lonlat(x: float, y: float) -> tuple[float, float]:
    """Convert Web Mercator ``(x, y)`` meters back to WGS84 ``(lon, lat)`` degrees."""
    lon = math.degrees(x / EARTH_MERCATOR_RADIUS_M)
    lat = math.degrees(2.0 * math.atan(math.exp(y / EARTH_MERCATOR_RADIUS_M)) - math.pi / 2.0)
    return lon, lat


def _lonlat_to_tile_xy(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    """Convert WGS84 ``(lon, lat)`` to integer XYZ tile indices at ``zoom``."""
    clamped_lat = max(-85.05112878, min(85.05112878, lat))
    n = 1 << zoom
    x = int(math.floor((lon + 180.0) / 360.0 * n))
    lat_rad = math.radians(clamped_lat)
    y = int(math.floor((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n))
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def _tile_xy_to_mercator_bounds(tx: int, ty: int, zoom: int) -> tuple[float, float, float, float]:
    """Return ``(xmin, ymin, xmax, ymax)`` in Web Mercator meters for tile ``(tx, ty, zoom)``."""
    n = float(1 << zoom)
    world_span = 2.0 * math.pi * EARTH_MERCATOR_RADIUS_M
    tile_span = world_span / n
    xmin = -world_span / 2.0 + tx * tile_span
    xmax = xmin + tile_span
    ymax = world_span / 2.0 - ty * tile_span
    ymin = ymax - tile_span
    return xmin, ymin, xmax, ymax


def compute_framed_mercator_bounds(
    points_lonlat: list[tuple[float, float]],
    aspect_w_over_h: float,
    pad_frac: float = 0.18,
    min_span_mi: float = 0.35,
) -> tuple[float, float, float, float]:
    """Compute padded Web Mercator bounds ``(xmin, xmax, ymin, ymax)`` matching ``aspect_w_over_h``.

    Enforces a minimum ground span (corrected for Mercator latitude scale
    ``1 / cos(lat)``) so zoomed-in unit maps never over-zoom past crisp tile
    resolution.
    """
    if not points_lonlat:
        raise ValueError("Cannot compute map bounds from an empty coordinate list.")

    xs, ys = zip(*(lonlat_to_mercator(lon, lat) for lon, lat in points_lonlat))
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)

    cx = 0.5 * (xmin + xmax)
    cy = 0.5 * (ymin + ymax)
    _, mid_lat = mercator_to_lonlat(cx, cy)
    merc_scale = 1.0 / max(0.2, math.cos(math.radians(mid_lat)))

    min_span_m = min_span_mi * 1609.344 * merc_scale
    span_x = max((xmax - xmin) * (1.0 + 2.0 * pad_frac), min_span_m)
    span_y = max((ymax - ymin) * (1.0 + 2.0 * pad_frac), min_span_m / max(0.5, aspect_w_over_h))

    # Expand the tighter axis so final bounds match the panel's exact aspect ratio
    if span_x / span_y < aspect_w_over_h:
        span_x = span_y * aspect_w_over_h
    else:
        span_y = span_x / aspect_w_over_h

    return (
        cx - span_x / 2.0,
        cx + span_x / 2.0,
        cy - span_y / 2.0,
        cy + span_y / 2.0,
    )


def choose_tile_zoom(
    bounds: tuple[float, float, float, float],
    target_width_px: int,
    max_zoom: int,
    max_tiles: int = 80,
) -> int:
    """Choose the sharpest XYZ zoom level within ``max_zoom`` and ``max_tiles``."""
    xmin, xmax, ymin, ymax = bounds
    desired_mpp = max(1e-6, (xmax - xmin) / max(1, target_width_px))
    z = int(math.ceil(math.log2(INITIAL_RES_M_PER_PX / desired_mpp)))
    z = max(1, min(max_zoom, z))

    lon_min, lat_min = mercator_to_lonlat(xmin, ymin)
    lon_max, lat_max = mercator_to_lonlat(xmax, ymax)

    # Step down if the tile grid would exceed max_tiles (keeps downloads polite & fast)
    while z > 1:
        tx0, ty0 = _lonlat_to_tile_xy(lon_min, lat_max, z)
        tx1, ty1 = _lonlat_to_tile_xy(lon_max, lat_min, z)
        if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) <= max_tiles:
            break
        z -= 1
    return z


def _download_bytes(url: str, timeout_sec: float = 15.0, retries: int = 2) -> bytes | None:
    """Fetch raw bytes over HTTPS with a polite User-Agent and retry backoff."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                if getattr(resp, "status", 200) == 200:
                    return resp.read()
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
            if attempt < retries:
                time.sleep(0.35 * (attempt + 1))
    return None


def _fetch_cached_xyz_tile(
    url_template: str,
    layer_slug: str,
    z: int,
    x: int,
    y: int,
    cache_dir: Path,
    offline: bool = False,
) -> Image.Image | None:
    """Load one 256x256 XYZ tile from disk cache, downloading on miss unless ``offline``."""
    cache_path = cache_dir / layer_slug / str(z) / str(x) / f"{y}.png"
    if cache_path.is_file():
        try:
            with Image.open(cache_path) as im:
                return im.convert("RGBA")
        except Exception:
            pass

    if offline:
        return None

    url = url_template.format(z=z, x=x, y=y)
    raw = _download_bytes(url)
    if not raw:
        return None

    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgba = im.convert("RGBA")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        rgba.save(cache_path, format="PNG")
        return rgba
    except Exception:
        return None


def _stitch_xyz_layer(
    url_template: str,
    layer_slug: str,
    bounds: tuple[float, float, float, float],
    zoom: int,
    cache_dir: Path,
    offline: bool = False,
    transparent_bg: bool = False,
) -> tuple[Image.Image, tuple[float, float, float, float], int]:
    """Download/cache and stitch all XYZ tiles covering ``bounds`` at ``zoom``.

    Returns:
        Tuple ``(stitched_rgba, stitched_mercator_bounds, tiles_loaded)``.
    """
    xmin, xmax, ymin, ymax = bounds
    lon_min, lat_min = mercator_to_lonlat(xmin, ymin)
    lon_max, lat_max = mercator_to_lonlat(xmax, ymax)

    tx0, ty0 = _lonlat_to_tile_xy(lon_min, lat_max, zoom)
    tx1, ty1 = _lonlat_to_tile_xy(lon_max, lat_min, zoom)
    cols = tx1 - tx0 + 1
    rows = ty1 - ty0 + 1

    bg_color = (0, 0, 0, 0) if transparent_bg else (30, 36, 46, 255)
    mosaic = Image.new("RGBA", (cols * 256, rows * 256), bg_color)

    coords = [(tx, ty) for ty in range(ty0, ty1 + 1) for tx in range(tx0, tx1 + 1)]
    loaded = 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        future_map = {
            pool.submit(
                _fetch_cached_xyz_tile,
                url_template,
                layer_slug,
                zoom,
                tx,
                ty,
                cache_dir,
                offline,
            ): (tx, ty)
            for tx, ty in coords
        }
        for fut in as_completed(future_map):
            tx, ty = future_map[fut]
            tile_im = fut.result()
            if tile_im is not None:
                loaded += 1
                px = (tx - tx0) * 256
                py = (ty - ty0) * 256
                mosaic.paste(tile_im, (px, py))

    # Exact Web Mercator extent covered by the outer tile edges
    left_x, _, _, top_y = _tile_xy_to_mercator_bounds(tx0, ty0, zoom)
    _, bot_y, right_x, _ = _tile_xy_to_mercator_bounds(tx1, ty1, zoom)
    return mosaic, (left_x, right_x, bot_y, top_y), loaded


def _measure_overlay_density(rgba_img: Image.Image, alpha_threshold: int = 24) -> float:
    """Return the fraction [0.0, 1.0] of pixels in ``rgba_img`` above ``alpha_threshold``."""
    alpha_hist = rgba_img.getchannel("A").histogram()
    total = sum(alpha_hist)
    if total <= 0:
        return 0.0
    ink = sum(alpha_hist[alpha_threshold + 1 :])
    return ink / total


def _scale_rgba_alpha(rgba_img: Image.Image, opacity: float) -> Image.Image:
    """Return a copy of ``rgba_img`` with its alpha channel scaled by ``opacity`` (0.0–1.0)."""
    if opacity >= 0.999:
        return rgba_img
    factor = max(0.0, min(1.0, opacity))
    out = rgba_img.copy()
    alpha = out.getchannel("A").point(lambda a: int(round(a * factor)))
    out.putalpha(alpha)
    return out


def _parse_hex_rgb(hex_color: str) -> tuple[int, int, int]:
    """Parse a 3- or 6-digit hex color string into an ``(R, G, B)`` tuple."""
    s = hex_color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        raise ValueError(f"Invalid hex color: '{hex_color}'")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def _compute_density_aware_contour_opacity(base_opacity: float, density: float) -> float:
    """Adjust contour opacity smoothly from actual ink density.

    Boosts sparse gentle-terrain zooms (e.g., flat benches with few lines) so
    contours never fade into bright rock, while gently easing back over dense
    steep canyon walls so satellite textures remain readable.
    """
    base = max(0.0, min(1.0, base_opacity))
    if base <= 0.0:
        return 0.0

    sparse_hi = min(0.94, base * 1.15)
    dense_lo = max(0.30, base * 0.75)

    if density <= 0.04:
        return sparse_hi
    if density <= 0.10:
        frac = (density - 0.04) / 0.06
        return sparse_hi + frac * (base - sparse_hi)
    if density < 0.22:
        frac = (density - 0.10) / 0.12
        return base + frac * (dense_lo - base)
    return dense_lo


def _style_contour_overlay(
    rgba_img: Image.Image,
    contour_color: str = "#BAE6FD",
    opacity: float = 0.78,
    casing: bool = True,
    casing_opacity: float = 0.45,
    casing_color: str = "#0F172A",
) -> Image.Image:
    """Recolor USGS brown contour ink, convert white label halos to dark charcoal,
    optionally add a 1-px exterior dark casing, and apply target opacity.

    Passing ``contour_color="original"`` keeps native USGS brown colors intact.
    """
    import numpy as np

    arr = np.asarray(rgba_img.convert("RGBA"), dtype=np.float32)
    r, g, b, a = arr[..., 0], arr[..., 1], arr[..., 2], arr[..., 3]

    # Identify bright USGS white elevation-label halos via min(R, G, B)
    # (USGS warm brown ink has low B <= ~125; white label halos have min >= ~235).
    min_rgb = np.minimum(np.minimum(r, g), b)
    halo_w = np.clip((min_rgb - 165.0) / 70.0, 0.0, 1.0)

    recolor = bool(contour_color and contour_color.strip().lower() not in {"original", "none"})
    if recolor:
        tr, tg, tb = _parse_hex_rgb(contour_color)
        hr, hg, hb = _parse_hex_rgb(casing_color)
        new_r = tr * (1.0 - halo_w) + hr * halo_w
        new_g = tg * (1.0 - halo_w) + hg * halo_w
        new_b = tb * (1.0 - halo_w) + hb * halo_w
    else:
        new_r, new_g, new_b = r, g, b

    eff_op = max(0.0, min(1.0, opacity))
    halo_op = min(0.88, max(eff_op, 0.74)) if recolor else eff_op
    px_op = eff_op * (1.0 - halo_w) + halo_op * halo_w
    new_a = np.clip(a * px_op, 0.0, 255.0)

    styled = Image.fromarray(
        np.stack([new_r, new_g, new_b, new_a], axis=-1).astype(np.uint8),
        mode="RGBA",
    )

    if not casing or casing_opacity <= 0.0:
        return styled

    # Build a crisp 1-px exterior dark casing strictly outside the contour ink so
    # light contour lines stay pure and bright while popping over sunlit rock & shadow.
    ink_alpha = np.clip(a * (1.0 - halo_w), 0.0, 255.0)
    dilated = np.asarray(
        Image.fromarray(ink_alpha.astype(np.uint8), mode="L").filter(ImageFilter.MaxFilter(3)),
        dtype=np.float32,
    )
    ring_alpha = np.maximum(0.0, dilated - ink_alpha)
    c_op = max(0.0, min(1.0, casing_opacity)) * min(1.0, eff_op / 0.75)
    ring_u8 = np.clip(ring_alpha * c_op, 0.0, 255.0).astype(np.uint8)

    cr, cg, cb = _parse_hex_rgb(casing_color)
    casing_img = Image.new("RGBA", rgba_img.size, (cr, cg, cb, 255))
    casing_img.putalpha(Image.fromarray(ring_u8, mode="L"))
    return Image.alpha_composite(casing_img, styled)


def _fetch_cached_arcgis_export_overlay(
    export_url: str,
    layer_slug: str,
    bounds: tuple[float, float, float, float],
    width_px: int,
    height_px: int,
    cache_dir: Path,
    offline: bool = False,
    layers_param: str | None = None,
) -> Image.Image | None:
    """Fetch a single pixel-aligned transparent PNG32 overlay from an ArcGIS MapServer."""
    xmin, xmax, ymin, ymax = bounds
    req_w = max(256, min(2048, int(width_px)))
    req_h = max(256, min(2048, int(height_px)))

    layer_key = layers_param or "default"
    key_str = f"{layer_slug}|{layer_key}|{xmin:.1f},{ymin:.1f},{xmax:.1f},{ymax:.1f}|{req_w}x{req_h}"
    digest = hashlib.sha1(key_str.encode("utf-8")).hexdigest()[:16]
    cache_path = cache_dir / "overlays" / layer_slug / f"{digest}.png"

    if cache_path.is_file():
        try:
            with Image.open(cache_path) as im:
                return im.convert("RGBA")
        except Exception:
            pass

    if offline:
        return None

    param_dict: dict[str, str] = {
        "bbox": f"{xmin:.2f},{ymin:.2f},{xmax:.2f},{ymax:.2f}",
        "bboxSR": "3857",
        "imageSR": "3857",
        "size": f"{req_w},{req_h}",
        "format": "png32",
        "transparent": "true",
        "dpi": "110",
        "f": "image",
    }
    if layers_param:
        param_dict["layers"] = layers_param

    params = urllib.parse.urlencode(param_dict)
    raw = _download_bytes(f"{export_url}?{params}", timeout_sec=20.0, retries=2)
    if not raw:
        return None

    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgba = im.convert("RGBA")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        rgba.save(cache_path, format="PNG")
        return rgba
    except Exception:
        return None


def fetch_basemap_image(
    preset: BasemapPreset,
    bounds: tuple[float, float, float, float],
    target_w_px: int,
    target_h_px: int,
    cache_dir: Path,
    offline: bool = False,
    is_overview: bool = False,
    contour_mode: str = "auto",
    contour_color: str = "#BAE6FD",
    contour_casing: bool = True,
    contour_casing_opacity: float = 0.45,
    contour_opacity: float = 0.78,
    contour_max_density: float = 0.12,
    skip_raster_contours: bool = False,
) -> tuple[Image.Image, bool]:
    """Fetch, composite, and crop a basemap image exactly aligned to ``bounds``.

    For USGS contour overlays, honors ``contour_mode`` (``auto``, ``index``,
    ``full``, ``off``), client-side ``contour_color`` recoloring, 1-px dark
    casing, and density-aware ``contour_opacity`` so contours stay legible over
    both sunlit desert benches and steep canyon walls.

    Returns:
        Tuple ``(rgb_image, had_tiles)`` where ``rgb_image`` is cropped and
        resized to ``(target_w_px, target_h_px)`` matching ``bounds``.
    """
    zoom = choose_tile_zoom(bounds, target_w_px, preset.max_zoom)
    base_mosaic, tile_bounds, loaded = _stitch_xyz_layer(
        preset.base_url,
        preset.slug,
        bounds,
        zoom,
        cache_dir,
        offline=offline,
        transparent_bg=False,
    )

    for ov_slug, ov_url in preset.overlay_xyz_urls:
        ov_mosaic, _, ov_loaded = _stitch_xyz_layer(
            ov_url,
            ov_slug,
            bounds,
            zoom,
            cache_dir,
            offline=offline,
            transparent_bg=True,
        )
        if ov_loaded > 0 and ov_mosaic.size == base_mosaic.size:
            base_mosaic = Image.alpha_composite(base_mosaic, ov_mosaic)

    xmin, xmax, ymin, ymax = bounds
    tx0, tx1, ty0, ty1 = tile_bounds
    mw, mh = base_mosaic.size
    crop_left = (xmin - tx0) / (tx1 - tx0) * mw
    crop_right = (xmax - tx0) / (tx1 - tx0) * mw
    crop_top = (ty1 - ymax) / (ty1 - ty0) * mh
    crop_bottom = (ty1 - ymin) / (ty1 - ty0) * mh

    cropped = base_mosaic.crop(
        (
            max(0, int(round(crop_left))),
            max(0, int(round(crop_top))),
            min(mw, int(round(crop_right))),
            min(mh, int(round(crop_bottom))),
        )
    ).resize((target_w_px, target_h_px), Image.Resampling.LANCZOS)

    _, mid_lat = mercator_to_lonlat(0.5 * (xmin + xmax), 0.5 * (ymin + ymax))
    ground_width_mi = ((xmax - xmin) * max(0.2, math.cos(math.radians(mid_lat)))) / 1609.344

    if loaded > 0:
        for ov_slug, ov_url in preset.overlay_export_urls:
            ov_img: Image.Image | None = None
            eff_opacity = 1.0

            if ov_slug == "usgs_contours":
                if skip_raster_contours or contour_mode == "off" or contour_opacity <= 0.0:
                    continue

                use_index_only = (
                    contour_mode == "index"
                    or (contour_mode == "auto" and (is_overview or ground_width_mi >= 1.25))
                )
                fell_back_offline = False
                if use_index_only:
                    ov_img = _fetch_cached_arcgis_export_overlay(
                        ov_url,
                        "usgs_contours_index",
                        bounds,
                        target_w_px,
                        target_h_px,
                        cache_dir,
                        offline=offline,
                        layers_param=USGS_CONTOUR_INDEX_LAYERS,
                    )
                else:
                    ov_img = _fetch_cached_arcgis_export_overlay(
                        ov_url,
                        "usgs_contours_full",
                        bounds,
                        target_w_px,
                        target_h_px,
                        cache_dir,
                        offline=offline,
                    )
                    if (
                        contour_mode == "auto"
                        and ov_img is not None
                        and _measure_overlay_density(ov_img) > contour_max_density
                    ):
                        idx_img = _fetch_cached_arcgis_export_overlay(
                            ov_url,
                            "usgs_contours_index",
                            bounds,
                            target_w_px,
                            target_h_px,
                            cache_dir,
                            offline=offline,
                            layers_param=USGS_CONTOUR_INDEX_LAYERS,
                        )
                        if idx_img is not None:
                            ov_img = idx_img
                        else:
                            fell_back_offline = True

                if ov_img is not None:
                    if ov_img.size != cropped.size:
                        ov_img = ov_img.resize(cropped.size, Image.Resampling.LANCZOS)
                    density = _measure_overlay_density(ov_img)
                    eff_opacity = _compute_density_aware_contour_opacity(contour_opacity, density)
                    if fell_back_offline:
                        eff_opacity = min(eff_opacity, 0.45)
                    ov_img = _style_contour_overlay(
                        ov_img,
                        contour_color=contour_color,
                        opacity=eff_opacity,
                        casing=contour_casing,
                        casing_opacity=contour_casing_opacity,
                    )
                    cropped = Image.alpha_composite(cropped, ov_img)
            else:
                ov_img = _fetch_cached_arcgis_export_overlay(
                    ov_url,
                    ov_slug,
                    bounds,
                    target_w_px,
                    target_h_px,
                    cache_dir,
                    offline=offline,
                )
                if ov_img is not None:
                    if ov_img.size != cropped.size:
                        ov_img = ov_img.resize(cropped.size, Image.Resampling.LANCZOS)
                    if eff_opacity < 0.999:
                        ov_img = _scale_rgba_alpha(ov_img, eff_opacity)
                    cropped = Image.alpha_composite(cropped, ov_img)

    return cropped.convert("RGB"), (loaded > 0)






# =============================================================================
# 3DEP Vector Contours & Dynamic Collision-Free Contour Labeling
# =============================================================================

def _preset_supports_usgs_contours(preset: BasemapPreset) -> bool:
    """Return ``True`` if ``preset`` uses USGS contour overlays."""
    return any(slug == "usgs_contours" for slug, _ in preset.overlay_export_urls)


def _smooth_dem_grid(grid: Any, passes: int = 2) -> Any:
    """Apply a gentle separable 5-tap Gaussian filter to suppress 10m DEM stair-stepping."""
    import numpy as np

    z = np.asarray(grid, dtype=np.float32)
    if z.shape[0] < 5 or z.shape[1] < 5:
        return z
    if np.isnan(z).any():
        valid = z[np.isfinite(z)]
        if valid.size == 0:
            return z
        z = np.where(np.isfinite(z), z, float(np.median(valid)))

    weights = np.array([1.0, 4.0, 6.0, 4.0, 1.0], dtype=np.float32) / 16.0
    out = z.copy()
    for _ in range(max(0, passes)):
        pad_x = np.pad(out, ((0, 0), (2, 2)), mode="edge")
        out = (
            weights[0] * pad_x[:, :-4]
            + weights[1] * pad_x[:, 1:-3]
            + weights[2] * pad_x[:, 2:-2]
            + weights[3] * pad_x[:, 3:-1]
            + weights[4] * pad_x[:, 4:]
        )
        pad_y = np.pad(out, ((2, 2), (0, 0)), mode="edge")
        out = (
            weights[0] * pad_y[:-4, :]
            + weights[1] * pad_y[1:-3, :]
            + weights[2] * pad_y[2:-2, :]
            + weights[3] * pad_y[3:-1, :]
            + weights[4] * pad_y[4:, :]
        )
    return out


def _fetch_cached_dem_grid(
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    cache_dir: Path,
    offline: bool = False,
    max_dim: int = 420,
) -> Any | None:
    """Fetch a cached 32-bit float USGS 3DEP DEM grid (in feet) covering ``bounds``.

    Uses pure Pillow + NumPy (zero GDAL). Returns ``None`` if unavailable or
    outside USGS 3DEP coverage so callers can fall back cleanly to raster contours.
    """
    import numpy as np

    xmin, xmax, ymin, ymax = bounds
    scale = min(1.0, float(max_dim) / max(1, panel_w_px, panel_h_px))
    dem_w = max(96, int(round(panel_w_px * scale)))
    dem_h = max(64, int(round(panel_h_px * scale)))

    key_str = f"3dep_f32|{xmin:.1f},{ymin:.1f},{xmax:.1f},{ymax:.1f}|{dem_w}x{dem_h}"
    digest = hashlib.sha1(key_str.encode("utf-8")).hexdigest()[:16]
    cache_path = cache_dir / "dem" / f"{digest}.tif"

    raw_bytes: bytes | None = None
    if cache_path.is_file():
        try:
            raw_bytes = cache_path.read_bytes()
        except Exception:
            raw_bytes = None

    if raw_bytes is None:
        if offline:
            return None
        params = urllib.parse.urlencode(
            {
                "bbox": f"{xmin:.2f},{ymin:.2f},{xmax:.2f},{ymax:.2f}",
                "bboxSR": "3857",
                "imageSR": "3857",
                "size": f"{dem_w},{dem_h}",
                "format": "tiff",
                "pixelType": "F32",
                "noDataInterpretation": "esriNoDataMatchAny",
                "interpolation": "RSP_BilinearInterpolation",
                "f": "image",
            }
        )
        raw_bytes = _download_bytes(f"{USGS_3DEP_DEM_EXPORT_URL}?{params}", timeout_sec=20.0, retries=2)
        if not raw_bytes:
            return None
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(raw_bytes)
        except Exception:
            pass

    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            z_m = np.asarray(im, dtype=np.float32)
        if z_m.ndim != 2 or z_m.size < 100:
            return None
        invalid = (~np.isfinite(z_m)) | (z_m < -500.0) | (z_m > 9000.0)
        if float(np.mean(invalid)) > 0.25:
            return None
        z_clean = np.where(invalid, np.nan, z_m)
        z_ft = z_clean * np.float32(3.28084)
        relief = float(np.nanmax(z_ft) - np.nanmin(z_ft))
        if not math.isfinite(relief) or relief < 5.0:
            return None
        return _smooth_dem_grid(z_ft, passes=2)
    except Exception:
        return None


def _extract_contour_polylines(cs: Any) -> list[tuple[float, Any]]:
    """Extract ``(level_ft, np.ndarray[N, 2])`` polylines across Matplotlib 3.6–3.10+."""
    import numpy as np

    out: list[tuple[float, Any]] = []
    if hasattr(cs, "get_paths"):
        for lvl, path in zip(cs.levels, cs.get_paths()):
            verts = path.vertices
            if len(verts) < 2:
                continue
            codes = path.codes
            if codes is None:
                out.append((float(lvl), np.asarray(verts, dtype=np.float64)))
            else:
                starts = np.where(codes == 1)[0]
                for i, s in enumerate(starts):
                    e = int(starts[i + 1]) if i + 1 < len(starts) else len(verts)
                    if e - int(s) >= 2:
                        out.append((float(lvl), np.asarray(verts[int(s) : e], dtype=np.float64)))
        return out

    if hasattr(cs, "allsegs"):
        for lvl, seg_list in zip(cs.levels, cs.allsegs):
            for seg in seg_list:
                arr = np.asarray(seg, dtype=np.float64)
                if len(arr) >= 2:
                    out.append((float(lvl), arr))
        return out

    for lvl, coll in zip(cs.levels, getattr(cs, "collections", [])):
        for path in coll.get_paths():
            verts = np.asarray(path.vertices, dtype=np.float64)
            if len(verts) >= 2:
                out.append((float(lvl), verts))
    return out


def _apply_contour_path_effects(cs: Any, effects: list[Any]) -> None:
    """Attach Matplotlib ``patheffects`` to a ``QuadContourSet`` across versions."""
    if hasattr(cs, "get_paths") and hasattr(cs, "set_path_effects"):
        cs.set_path_effects(effects)
    else:
        for coll in getattr(cs, "collections", []):
            coll.set_path_effects(effects)


def _choose_dem_contour_intervals(
    relief_ft: float,
    ground_width_mi: float,
    is_overview: bool,
    contour_mode: str,
) -> tuple[float | None, float]:
    """Select ``(minor_interval_ft, index_interval_ft)`` adapted to terrain relief and framing."""
    if contour_mode == "index" or (contour_mode == "auto" and (is_overview or ground_width_mi >= 1.25)):
        if relief_ft <= 400.0:
            return None, 100.0
        if relief_ft <= 2600.0:
            return None, 200.0
        if relief_ft <= 5200.0:
            return None, 400.0
        return None, 500.0

    # Zoomed full/auto maps: pick crisp USGS-standard 5:1 minor/index pairs
    if relief_ft <= 320.0:
        return 20.0, 100.0
    if relief_ft <= 2400.0:
        return 40.0, 200.0
    return 80.0, 400.0


def _estimate_contour_ink_density(
    polylines: list[tuple[float, Any]],
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    stroke_px: float = 1.6,
) -> float:
    """Estimate fraction of map pixels covered by vector contour polylines."""
    import numpy as np

    xmin, xmax, ymin, ymax = bounds
    sx = panel_w_px / max(1e-6, xmax - xmin)
    sy = panel_h_px / max(1e-6, ymax - ymin)
    total_len_px = 0.0
    for _, xy in polylines:
        dx = np.diff(xy[:, 0]) * sx
        dy = np.diff(xy[:, 1]) * sy
        total_len_px += float(np.sum(np.hypot(dx, dy)))
    area = max(1.0, float(panel_w_px * panel_h_px))
    return (total_len_px * stroke_px) / area


def _draw_dem_contours(
    ax: Any,
    dem_ft: Any,
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    cfg: CairnConfig,
    is_overview: bool = False,
) -> list[tuple[float, bool, Any]]:
    """Render crisp vector contours from a 3DEP DEM grid and return polylines for labeling.

    Returns:
        List of ``(level_ft, is_index, xy_mercator)`` tuples.
    """
    import matplotlib.patheffects as pe
    import numpy as np

    mp = cfg.maps
    if mp.contour_mode == "off" or mp.contour_opacity <= 0.0:
        return []

    xmin, xmax, ymin, ymax = bounds
    _, mid_lat = mercator_to_lonlat(0.5 * (xmin + xmax), 0.5 * (ymin + ymax))
    ground_width_mi = ((xmax - xmin) * max(0.2, math.cos(math.radians(mid_lat)))) / 1609.344

    z_min = float(np.nanmin(dem_ft))
    z_max = float(np.nanmax(dem_ft))
    relief_ft = max(1.0, z_max - z_min)

    minor_step, index_step = _choose_dem_contour_intervals(
        relief_ft, ground_width_mi, is_overview=is_overview, contour_mode=mp.contour_mode
    )

    h, w = dem_ft.shape
    xs = np.linspace(xmin, xmax, w)
    ys = np.linspace(ymax, ymin, h)  # Row 0 is ymax (top), row h-1 is ymin (bottom)

    def _levels_for_step(step: float) -> list[float]:
        lo = math.ceil(z_min / step) * step
        hi = math.floor(z_max / step) * step
        if hi < lo:
            return []
        vals = np.arange(lo, hi + step * 0.5, step)
        return [float(round(v, 2)) for v in vals]

    index_levels = _levels_for_step(index_step)
    index_set = {int(round(v)) for v in index_levels}
    minor_levels = (
        [v for v in _levels_for_step(minor_step) if int(round(v)) not in index_set]
        if minor_step is not None
        else []
    )

    line_color = mp.contour_color
    if not line_color or line_color.strip().lower() in {"original", "none"}:
        line_color = "#C88A52"

    rendered_polylines: list[tuple[float, bool, Any]] = []

    cs_minor = None
    minor_polys: list[tuple[float, Any]] = []
    if minor_levels:
        cs_minor = ax.contour(
            xs, ys, dem_ft,
            levels=minor_levels,
            colors=[line_color],
            linewidths=0.72,
            alpha=0.0,
            zorder=2.0,
        )
        minor_polys = _extract_contour_polylines(cs_minor)

    cs_index = None
    index_polys: list[tuple[float, Any]] = []
    if index_levels:
        cs_index = ax.contour(
            xs, ys, dem_ft,
            levels=index_levels,
            colors=[line_color],
            linewidths=1.35,
            alpha=0.0,
            zorder=2.5,
        )
        index_polys = _extract_contour_polylines(cs_index)

    combined_density = _estimate_contour_ink_density(
        minor_polys + index_polys, bounds, panel_w_px, panel_h_px, stroke_px=1.6
    )
    if mp.contour_mode == "auto" and cs_minor is not None and combined_density > mp.contour_max_density and index_polys:
        if hasattr(cs_minor, "remove"):
            cs_minor.remove()
        else:
            for coll in getattr(cs_minor, "collections", []):
                coll.remove()
        cs_minor = None
        minor_polys = []
        active_density = _estimate_contour_ink_density(
            index_polys, bounds, panel_w_px, panel_h_px, stroke_px=2.0
        )
    else:
        active_density = combined_density

    eff_index_alpha = _compute_density_aware_contour_opacity(mp.contour_opacity, active_density)
    eff_minor_alpha = max(0.28, eff_index_alpha * 0.72)
    casing_alpha = mp.contour_casing_opacity * min(1.0, eff_index_alpha / 0.75) if mp.contour_casing else 0.0

    def _style_cs(cs_obj: Any, alpha_val: float, casing_lw: float) -> None:
        if cs_obj is None:
            return
        if hasattr(cs_obj, "get_paths") and hasattr(cs_obj, "set_alpha"):
            cs_obj.set_alpha(alpha_val)
        else:
            for coll in getattr(cs_obj, "collections", []):
                coll.set_alpha(alpha_val)
        if mp.contour_casing and casing_alpha > 0.0:
            _apply_contour_path_effects(
                cs_obj,
                [
                    pe.withStroke(linewidth=casing_lw, foreground="#0F172A", alpha=min(0.85, casing_alpha * 1.15)),
                    pe.Normal(),
                ],
            )

    _style_cs(cs_minor, eff_minor_alpha, 1.85)
    _style_cs(cs_index, eff_index_alpha, 2.75)

    for lvl, xy in index_polys:
        rendered_polylines.append((lvl, True, xy))
    for lvl, xy in minor_polys:
        rendered_polylines.append((lvl, False, xy))

    return rendered_polylines


def _draw_dynamic_contour_labels(
    ax: Any,
    contour_polylines: list[tuple[float, bool, Any]],
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    avoid_boxes_px: list[tuple[float, float, float, float]],
    track_pts_px: list[tuple[float, float]],
    cfg: CairnConfig,
    is_overview: bool = False,
) -> int:
    """Dynamically place tangent-aligned, crowding-free elevation labels along vector contours.

    Pass 1 labels all **index contours** (with automatic repeat labels every
    ~310 px along long contours spanning wide maps). Pass 2 fills in
    **intermediate contours** wherever open space clears ``contour_label_spacing_px``
    without colliding with photo badges, Start/Stop dots, GNIS/waypoint names,
    the active trail track, or HUD corners.
    """
    import matplotlib.patheffects as pe
    import numpy as np

    mp = cfg.maps
    max_labels = min(mp.contour_max_labels, 26) if is_overview else mp.contour_max_labels
    if not contour_polylines or max_labels <= 0:
        return 0

    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)

    occupied_boxes: list[tuple[float, float, float, float]] = [
        (0.0, panel_h_px - 92.0, min(panel_w_px * 0.30, 350.0), float(panel_h_px)),
        (panel_w_px - 102.0, 0.0, float(panel_w_px), 112.0),
        (panel_w_px - 440.0, panel_h_px - 36.0, float(panel_w_px), float(panel_h_px)),
    ]
    occupied_boxes.extend(avoid_boxes_px)

    if len(track_pts_px) > 120:
        step = max(1, len(track_pts_px) // 120)
        sampled_track = track_pts_px[::step]
    else:
        sampled_track = track_pts_px

    prepared: list[tuple[bool, float, float, Any, Any]] = []
    for lvl, is_idx, xy_merc in contour_polylines:
        px = (xy_merc[:, 0] - xmin) / span_x * panel_w_px
        py = (ymax - xy_merc[:, 1]) / span_y * panel_h_px
        pts = np.column_stack([px, py])
        seg_lens = np.hypot(np.diff(px), np.diff(py))
        cum_s = np.concatenate([[0.0], np.cumsum(seg_lens)])
        total_s = float(cum_s[-1])
        if total_s < 46.0:
            continue
        prepared.append((is_idx, total_s, lvl, pts, cum_s))

    prepared.sort(key=lambda item: (0 if item[0] else 1, -item[1]))

    min_sep = float(mp.contour_label_spacing_px)
    repeat_arc_px = 310.0 if not is_overview else 350.0
    repeat_euclid_px = 215.0 if not is_overview else 250.0
    margin_x = 24.0
    margin_y = 18.0

    if not mp.contour_color or mp.contour_color.strip().lower() in {"original", "none"}:
        idx_lbl_color = "#F5D0A9"
        min_lbl_color = "#E2B486"
    elif mp.contour_color.strip().upper() == "#BAE6FD":
        idx_lbl_color = "#E0F2FE"
        min_lbl_color = "#BAE6FD"
    else:
        idx_lbl_color = mp.contour_color
        min_lbl_color = mp.contour_color

    placed_centers: list[tuple[float, float]] = []
    placed_count = 0

    for is_idx, total_s, lvl, pts, cum_s in prepared:
        if placed_count >= max_labels:
            break

        text_str = f"{int(round(lvl))}"
        font_sz = 7.4 if is_idx else 6.6
        txt_w_px = max(22.0, len(text_str) * (font_sz * 0.78) + 5.0)
        txt_h_px = font_sz * 1.45 + 2.0

        end_pad = min(26.0, total_s * 0.22)
        if total_s - 2.0 * end_pad < 8.0:
            sample_s = [total_s * 0.5]
        else:
            n_cand = max(2, int((total_s - 2.0 * end_pad) / 16.0) + 1)
            sample_s = np.linspace(end_pad, total_s - end_pad, n_cand).tolist()

        poly_cands: list[dict[str, Any]] = []
        for s_val in sample_s:
            idx_pt = max(0, min(len(pts) - 1, int(np.searchsorted(cum_s, s_val))))
            cx, cy = float(pts[idx_pt, 0]), float(pts[idx_pt, 1])

            if not (margin_x <= cx <= panel_w_px - margin_x and margin_y <= cy <= panel_h_px - margin_y):
                continue

            lo_s = max(0.0, s_val - 18.0)
            hi_s = min(total_s, s_val + 18.0)
            lo_i = max(0, min(len(pts) - 1, int(np.searchsorted(cum_s, lo_s))))
            hi_i = max(0, min(len(pts) - 1, int(np.searchsorted(cum_s, hi_s))))
            if hi_i == lo_i:
                lo_i = max(0, idx_pt - 1)
                hi_i = min(len(pts) - 1, idx_pt + 1)
            dx = float(pts[hi_i, 0] - pts[lo_i, 0])
            dy = float(pts[hi_i, 1] - pts[lo_i, 1])
            chord = math.hypot(dx, dy)
            arc = max(1e-6, float(cum_s[hi_i] - cum_s[lo_i]))
            if chord < 6.0:
                continue
            straightness = min(1.0, chord / arc)
            if straightness < 0.88:
                continue

            angle_deg = math.degrees(math.atan2(-dy, dx))
            if angle_deg > 90.0:
                angle_deg -= 180.0
            elif angle_deg < -90.0:
                angle_deg += 180.0

            rad = math.radians(angle_deg)
            hw = 0.5 * (txt_w_px * abs(math.cos(rad)) + txt_h_px * abs(math.sin(rad))) + 3.0
            hh = 0.5 * (txt_w_px * abs(math.sin(rad)) + txt_h_px * abs(math.cos(rad))) + 2.5
            box = (cx - hw, cy - hh, cx + hw, cy + hh)

            if (
                box[0] < margin_x - 4.0
                or box[2] > panel_w_px - margin_x + 4.0
                or box[1] < margin_y - 4.0
                or box[3] > panel_h_px - margin_y + 4.0
            ):
                continue

            if sampled_track:
                if min(_point_to_box_dist_px(tx0, ty0, box) for tx0, ty0 in sampled_track) < 13.0:
                    continue

            poly_cands.append(
                {
                    "s": s_val,
                    "cx": cx,
                    "cy": cy,
                    "angle": angle_deg,
                    "straight": straightness,
                    "box": box,
                }
            )

        if not poly_cands:
            continue

        max_on_this_poly = (
            min(3, max(1, int(total_s // repeat_arc_px) + 1))
            if is_idx
            else min(2, max(1, int(total_s // (repeat_arc_px * 1.25)) + 1))
        )
        placed_on_poly: list[tuple[float, float, float]] = []

        for _ in range(max_on_this_poly):
            if placed_count >= max_labels:
                break

            best_cand = None
            best_score = -1e9

            for cand in poly_cands:
                cx, cy, s_val, box = cand["cx"], cand["cy"], cand["s"], cand["box"]

                if any(
                    abs(s_val - ps) < repeat_arc_px or math.hypot(cx - pcx, cy - pcy) < repeat_euclid_px
                    for ps, pcx, pcy in placed_on_poly
                ):
                    continue

                if placed_centers:
                    min_other_d = min(math.hypot(cx - ox, cy - oy) for ox, oy in placed_centers)
                    req_sep = min_sep * (0.86 if is_idx else 1.0)
                    if min_other_d < req_sep:
                        continue
                else:
                    min_other_d = 240.0

                if any(_boxes_overlap(box, ob, pad=3.0) for ob in occupied_boxes):
                    continue

                edge_dist = min(cx, panel_w_px - cx, cy, panel_h_px - cy)
                score = (
                    min(min_other_d, 220.0) * 1.35
                    + cand["straight"] * 90.0
                    + min(edge_dist, 90.0) * 0.45
                    - abs(cand["angle"]) * 0.25
                )
                if score > best_score:
                    best_score = score
                    best_cand = cand

            if best_cand is None:
                break

            cx, cy = best_cand["cx"], best_cand["cy"]
            mx = xmin + (cx / panel_w_px) * span_x
            my = ymax - (cy / panel_h_px) * span_y

            ax.text(
                mx,
                my,
                text_str,
                color=idx_lbl_color if is_idx else min_lbl_color,
                fontsize=font_sz,
                fontweight="bold" if is_idx else "normal",
                alpha=0.95 if is_idx else 0.88,
                rotation=best_cand["angle"],
                rotation_mode="anchor",
                ha="center",
                va="center",
                bbox={
                    "boxstyle": "round,pad=0.08",
                    "facecolor": "#0F172A",
                    "edgecolor": "none",
                    "alpha": 0.58 if is_idx else 0.48,
                },
                path_effects=[pe.withStroke(linewidth=2.2 if is_idx else 1.8, foreground="#0F172A")],
                zorder=9.0 if is_idx else 8.8,
            )

            occupied_boxes.append(best_cand["box"])
            placed_centers.append((cx, cy))
            placed_on_poly.append((best_cand["s"], cx, cy))
            placed_count += 1

    return placed_count


# =============================================================================
# Prominent Geographic Feature Labels (USGS GNIS Vector Query + Caching)
# =============================================================================

# Prominence rank (lower = higher priority) and visual category by GNIS feature class
GNIS_CLASS_PRIORITY: dict[str, tuple[int, str]] = {
    # Peaks, buttes, temples, points, cliffs, arches, saddles
    "summit": (1, "peak"),
    "pillar": (1, "peak"),
    "arch": (1, "peak"),
    "cape": (1, "peak"),
    "cliff": (1, "peak"),
    "gap": (1, "peak"),
    "crater": (1, "peak"),
    # Springs, rapids, falls, water landmarks
    "spring": (2, "water"),
    "rapids": (2, "water"),
    "falls": (2, "water"),
    "lake": (2, "water"),
    "reservoir": (2, "water"),
    "bend": (2, "water"),
    "bar": (3, "water"),
    "stream": (3, "stream"),
    # Valleys, canyons, basins, ridges, benches
    "ridge": (2, "landform"),
    "bench": (2, "landform"),
    "basin": (2, "landform"),
    "valley": (3, "landform"),
    "range": (3, "landform"),
    "flat": (3, "landform"),
    "slope": (3, "landform"),
    "area": (3, "landform"),
    # Trails, camps, historic cultural sites
    "trail": (2, "cultural"),
    "locale": (3, "cultural"),
    "park": (3, "cultural"),
    "mine": (4, "cultural"),
    "building": (4, "cultural"),
    "populated place": (4, "cultural"),
}

# Skip noisy non-backcountry GNIS classes (e.g., cemeteries, churches, gauges)
GNIS_IGNORED_CLASSES: frozenset[str] = frozenset({
    "cemetery", "church", "school", "post office", "hospital", "tower", "well", "oilfield", "civil",
})


def _clean_gnis_feature_name(raw_name: str) -> str:
    """Shorten verbose GNIS suffixes like ``'(historical)'`` for compact map labels."""
    name = raw_name.strip()
    name = re.sub(r"\s*\(historical\)\s*$", " (Hist.)", name, flags=re.IGNORECASE)
    return name


def _query_cached_gnis_layer(
    layer_id: int,
    layer_tag: str,
    bounds: tuple[float, float, float, float],
    cache_dir: Path,
    offline: bool = False,
) -> list[dict]:
    """Query one USGS GNIS MapServer layer inside ``bounds`` (cached as JSON on disk)."""
    xmin, xmax, ymin, ymax = bounds
    # Quantize bounds to 50 m so slight layout tweaks reuse the same JSON cache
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
        raw = _download_bytes(f"{USGS_GNIS_QUERY_BASE}/{layer_id}/query?{params}", timeout_sec=12.0, retries=1)
        if not raw:
            return []
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(data, dict) and "features" in data:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(data), encoding="utf-8")
            else:
                return []
        except Exception:
            return []

    out: list[dict] = []
    for feat in data.get("features") or []:
        attrs = feat.get("attributes") or {}
        geom = feat.get("geometry") or {}
        raw_name = str(attrs.get("gaz_name") or "").strip()
        fclass = str(attrs.get("gaz_featureclass") or "").strip().lower()
        lon = geom.get("x")
        lat = geom.get("y")
        if not raw_name or lon is None or lat is None:
            continue
        if fclass in GNIS_IGNORED_CLASSES:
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
            except Exception:
                continue

    # Deduplicate by lowercased feature name, keeping highest priority (lowest rank)
    best_by_name: dict[str, dict] = {}
    for f in all_feats:
        key = f["name"].lower()
        prev = best_by_name.get(key)
        if prev is None or f["priority"] < prev["priority"]:
            best_by_name[key] = f

    return sorted(best_by_name.values(), key=lambda x: (x["priority"], x["name"].lower()))


# =============================================================================
# 3-Tier Camera Direction Lookup (EXIF -> Caption Regex -> None)
# =============================================================================

COMPASS_16_DEG: dict[str, float] = {
    "n": 0.0,
    "north": 0.0,
    "nne": 22.5,
    "north-northeast": 22.5,
    "north northeast": 22.5,
    "northnortheast": 22.5,
    "ne": 45.0,
    "northeast": 45.0,
    "north-east": 45.0,
    "ene": 67.5,
    "east-northeast": 67.5,
    "east northeast": 67.5,
    "eastnortheast": 67.5,
    "e": 90.0,
    "east": 90.0,
    "ese": 112.5,
    "east-southeast": 112.5,
    "east southeast": 112.5,
    "eastsoutheast": 112.5,
    "se": 135.0,
    "southeast": 135.0,
    "south-east": 135.0,
    "sse": 157.5,
    "south-southeast": 157.5,
    "south southeast": 157.5,
    "southsoutheast": 157.5,
    "s": 180.0,
    "south": 180.0,
    "ssw": 202.5,
    "south-southwest": 202.5,
    "south southwest": 202.5,
    "southsouthwest": 202.5,
    "sw": 225.0,
    "southwest": 225.0,
    "south-west": 225.0,
    "wsw": 247.5,
    "west-southwest": 247.5,
    "west southwest": 247.5,
    "westsouthwest": 247.5,
    "w": 270.0,
    "west": 270.0,
    "wnw": 292.5,
    "west-northwest": 292.5,
    "west northwest": 292.5,
    "westnorthwest": 292.5,
    "nw": 315.0,
    "northwest": 315.0,
    "north-west": 315.0,
    "nnw": 337.5,
    "north-northwest": 337.5,
    "north northwest": 337.5,
    "northnorthwest": 337.5,
}

# Order longest tokens first so "north-northwest" matches before "north"
_LONG_DIRS = (
    r"north[-\s]?northeast|east[-\s]?northeast|east[-\s]?southeast|south[-\s]?southeast|"
    r"south[-\s]?southwest|west[-\s]?southwest|west[-\s]?northwest|north[-\s]?northwest|"
    r"north[-\s]?east|south[-\s]?east|south[-\s]?west|north[-\s]?west|"
    r"north(?:ward|erly)?|south(?:ward|erly)?|east(?:ward|erly)?|west(?:ward|erly)?"
)
_ABBR_DIRS = r"NNE|ENE|ESE|SSE|SSW|WSW|WNW|NNW|NE|SE|SW|NW|N|E|S|W"
_DIR_TOKEN = rf"(?:(?:{_LONG_DIRS})|(?-i:{_ABBR_DIRS}))"

# Capitalized proper-noun suffixes that indicate a place name (e.g. "South Rim"), not a view bearing
_PROPER_NOUN_FOLLOW = (
    r"(?!\s+(?-i:Rim|Canyon|Fork|Trail|Camp|Spring|Creek|Point|Butte|Temple|Basin|"
    r"Gorge|Wall|Walls|Bench|Plateau|Kaibab|Bass|River|Rapid|Rapids|Ridge|Pass|Peak|"
    r"Mountain|Mesa|Side|Slope|Face|End|Entrance|Gate|Shore|Bank|Branch|Arm|Park))"
)

_VIEW_VERBS = (
    r"(?:looking|look|looks|facing|face|faces|viewing|view|views|gazing|gaze|"
    r"peering|peer|panning|pan|pans|sweeping|sweep|aimed|pointed|oriented|"
    r"glancing|angled|turned|turning|shot)"
)
_BRIDGE = (
    r"(?:\s+(?:back|down|up|out|across|over|toward|towards|to|into|along|slightly|"
    r"due|roughly|generally|directly|straight|steeply|almost|nearly|just|off|from|the|a|wide|panoramic)){0,4}"
)

# Pan/sweep range: e.g. "panning from WNW to NNE", "looking from southwest to northwest"
CAPTION_SWEEP_RE = re.compile(
    rf"\b{_VIEW_VERBS}{_BRIDGE}\s+from\s+(?P<d1>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}"
    rf"\s+(?:to|through|toward|towards|around\s+to)\s+(?P<d2>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}\b",
    re.IGNORECASE,
)

# Single viewing direction: e.g. "looking NNW", "facing east-southeast", "view southwest"
CAPTION_SINGLE_DIR_RE = re.compile(
    rf"\b{_VIEW_VERBS}{_BRIDGE}\s+(?P<dir>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}\b",
    re.IGNORECASE,
)

# Compact parenthetical notation: e.g. "(looking NW)" or "(view ENE)" handled above, plus "(NW view)"
CAPTION_ADJECTIVE_VIEW_RE = re.compile(
    rf"\b(?P<dir>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}(?:-facing)?\s+(?:view|vista|panorama|outlook|lookout|angle|perspective)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BearingSample:
    """Single camera viewing direction sample (center bearing + angular width)."""

    bearing_deg: float        # Degrees clockwise from North [0, 360)
    sweep_deg: float = 36.0   # Angular FOV/sweep width in degrees
    source: str = "EXIF"      # "EXIF" or "caption"


def _token_to_degrees(token: str) -> float | None:
    """Convert a compass direction word or abbreviation to degrees clockwise from North."""
    cleaned = re.sub(r"(?:ward|wards|erly)$", "", token.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return COMPASS_16_DEG.get(cleaned)


def extract_exif_bearing(photo_path: Path) -> BearingSample | None:
    """Tier 1: Read ``EXIF:GPSImgDirection`` (tag 17) from a photo if present."""
    try:
        with Image.open(photo_path) as img:
            exif = img.getexif()
            if not exif:
                return None
            gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
            if not gps_ifd:
                return None
            raw_dir = gps_ifd.get(17)  # GPSImgDirection
            if raw_dir is None:
                return None
            deg = float(raw_dir)
            if not math.isfinite(deg):
                return None
            return BearingSample(bearing_deg=deg % 360.0, sweep_deg=36.0, source="EXIF")
    except Exception:
        return None


def parse_caption_bearings(caption: str | None) -> list[BearingSample]:
    """Tier 2: Extract explicit viewing-direction bearings from a ``## Media`` caption.

    Requires explicit viewing verbs (``looking``, ``facing``, ``view``,
    ``panning``, etc.) and filters out capitalized place names (e.g.,
    ``South Rim``, ``North Rim``, ``West Fork``) to avoid false positives.
    """
    if not caption:
        return []

    samples: list[BearingSample] = []

    # 1. Check explicit pan/sweep ranges first ("panning from WNW to NNE")
    used_spans: list[tuple[int, int]] = []
    for m in CAPTION_SWEEP_RE.finditer(caption):
        d1 = _token_to_degrees(m.group("d1"))
        d2 = _token_to_degrees(m.group("d2"))
        if d1 is not None and d2 is not None:
            # Take shortest angular arc between d1 and d2
            delta = (d2 - d1 + 540.0) % 360.0 - 180.0
            center = (d1 + delta / 2.0) % 360.0
            sweep = max(36.0, min(220.0, abs(delta) + 24.0))
            samples.append(BearingSample(bearing_deg=center, sweep_deg=sweep, source="caption"))
            used_spans.append(m.span())

    def _overlaps(span: tuple[int, int]) -> bool:
        return any(not (span[1] <= s0 or span[0] >= s1) for s0, s1 in used_spans)

    # 2. Check explicit single viewing directions ("looking NNW", "facing east-southeast")
    for pattern in (CAPTION_SINGLE_DIR_RE, CAPTION_ADJECTIVE_VIEW_RE):
        for m in pattern.finditer(caption):
            if _overlaps(m.span()):
                continue
            deg = _token_to_degrees(m.group("dir"))
            if deg is not None:
                samples.append(BearingSample(bearing_deg=deg, sweep_deg=36.0, source="caption"))
                used_spans.append(m.span())

    return samples


def resolve_item_bearings(
    item: dict,
    caption: str | None,
    parse_captions: bool = True,
) -> list[BearingSample]:
    """3-Tier bearing lookup: EXIF GPSImgDirection -> Caption viewing verb -> None."""
    # Tier 1: Native EXIF compass direction (photos only)
    if item["kind"] == "photo":
        exif_b = extract_exif_bearing(item["path"])
        if exif_b is not None:
            return [exif_b]

    # Tier 2: Explicit viewing direction parsed from DayXX_YY_descriptions.md
    if parse_captions and caption:
        cap_b = parse_caption_bearings(caption)
        if cap_b:
            return cap_b

    # Tier 3: Clean pin with no direction arrow
    return []


# =============================================================================
# Screen-Space Pin Clustering & Angular Wedge Merging
# =============================================================================

@dataclass
class PinCluster:
    """One or more colocated photo/video items grouped into a single map badge."""

    indices: list[int] = field(default_factory=list)
    mx_list: list[float] = field(default_factory=list)
    my_list: list[float] = field(default_factory=list)
    px_list: list[float] = field(default_factory=list)
    py_list: list[float] = field(default_factory=list)
    has_video: bool = False
    bearings: list[BearingSample] = field(default_factory=list)

    @property
    def mx(self) -> float:
        """Mean Web Mercator X coordinate."""
        return sum(self.mx_list) / len(self.mx_list)

    @property
    def my(self) -> float:
        """Mean Web Mercator Y coordinate."""
        return sum(self.my_list) / len(self.my_list)

    @property
    def px(self) -> float:
        """Mean screen X pixel."""
        return sum(self.px_list) / len(self.px_list)

    @property
    def py(self) -> float:
        """Mean screen Y pixel."""
        return sum(self.py_list) / len(self.py_list)

    @property
    def label(self) -> str:
        """Compact badge text such as ``'3'``, ``'4–7'``, or ``'4–6,9'``."""
        nums = sorted(set(self.indices))
        if not nums:
            return ""
        runs: list[tuple[int, int]] = []
        start = prev = nums[0]
        for n in nums[1:]:
            if n == prev + 1:
                prev = n
            else:
                runs.append((start, prev))
                start = prev = n
        runs.append((start, prev))

        parts = [f"{a}" if a == b else f"{a}–{b}" for a, b in runs]
        joined = ",".join(parts)
        if len(joined) > 9 and len(runs) > 1:
            return f"{nums[0]}…{nums[-1]}"
        return joined


def cluster_pins_screen_space(
    plottable_items: list[dict],
    bounds: tuple[float, float, float, float],
    map_w_px: int,
    map_h_px: int,
    cluster_px: int,
) -> list[PinCluster]:
    """Group colocated media items whose rendered centers fall within ``cluster_px`` pixels."""
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)

    clusters: list[PinCluster] = []
    for it in plottable_items:
        lat, lon = it["pin_lat"], it["pin_lon"]
        mx, my = lonlat_to_mercator(lon, lat)
        px = (mx - xmin) / span_x * map_w_px
        py = (ymax - my) / span_y * map_h_px

        target: PinCluster | None = None
        if cluster_px > 0 and clusters:
            best_d = float("inf")
            for cl in clusters:
                d = math.hypot(px - cl.px, py - cl.py)
                if d <= cluster_px and d < best_d:
                    best_d = d
                    target = cl

        if target is None:
            target = PinCluster()
            clusters.append(target)

        target.indices.append(it["display_idx"])
        target.mx_list.append(mx)
        target.my_list.append(my)
        target.px_list.append(px)
        target.py_list.append(py)
        if it["kind"] == "video":
            target.has_video = True
        target.bearings.extend(it["bearings"])

    return clusters


def merge_cluster_wedges(
    bearings: list[BearingSample],
    close_merge_deg: float = 30.0,
    arc_merge_deg: float = 45.0,
) -> tuple[list[tuple[float, float]], bool]:
    """Merge a cluster's camera bearings into clean non-cluttered directional wedges.

    Algorithm:
      1. Converts each ``BearingSample`` into a circular angular interval
         ``[start_deg, end_deg]`` in ``[0, 360)``.
      2. Merges overlapping intervals and intervals whose centers/edges lie
         within ``close_merge_deg`` (handling 350°/10° North wrap-around).
      3. When 4+ wedges remain or total coverage is broad, merges adjacent
         intervals separated by <= ``arc_merge_deg`` into continuous panoramic arcs.
      4. If merged coverage exceeds 300°, returns ``([], True)`` signaling a
         clean 360° panoramic halo.

    Returns:
        Tuple ``(wedges, is_full_halo)`` where each wedge is
        ``(center_compass_deg, sweep_width_deg)``.
    """
    if not bearings:
        return [], False

    # Represent each sample as an expanded angular interval on the circle [0, 360)
    raw_intervals: list[tuple[float, float]] = []
    for b in bearings:
        half = max(18.0, min(180.0, b.sweep_deg / 2.0))
        a = (b.bearing_deg - half) % 360.0
        c = (b.bearing_deg + half) % 360.0
        if b.sweep_deg >= 359.0:
            return [], True
        if a <= c:
            raw_intervals.append((a, c))
        else:
            # Wraps across 0°/360° North
            raw_intervals.append((a, 360.0))
            raw_intervals.append((0.0, c))

    def _merge_with_gap(intervals: list[tuple[float, float]], gap_tol: float) -> list[tuple[float, float]]:
        if not intervals:
            return []
        srt = sorted(intervals, key=lambda t: t[0])
        merged: list[list[float]] = [[srt[0][0], srt[0][1]]]
        for s, e in srt[1:]:
            if s <= merged[-1][1] + gap_tol:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        # Wrap-around merge between last interval and first interval across 360°/0°
        if len(merged) > 1 and (merged[0][0] + 360.0) - merged[-1][1] <= gap_tol:
            first_s, first_e = merged.pop(0)
            merged[-1][1] = max(merged[-1][1], first_e + 360.0)
        return [(a, b) for a, b in merged]

    # First merge close bearings (within ~12° edge gap ~= 30° center separation for 36° wedges)
    merged = _merge_with_gap(raw_intervals, gap_tol=max(0.0, close_merge_deg - 24.0))

    # If still cluttered (>3 wedges), merge neighboring quadrants into panoramic sweeps
    if len(merged) > 3:
        merged = _merge_with_gap(merged, gap_tol=max(0.0, arc_merge_deg - 20.0))

    total_span = sum(min(360.0, e - s) for s, e in merged)
    if total_span >= 300.0:
        return [], True

    wedges: list[tuple[float, float]] = []
    for s, e in merged:
        span = min(300.0, max(36.0, e - s))
        center = (s + (e - s) / 2.0) % 360.0
        wedges.append((center, span))
    return wedges, False


# =============================================================================
# Description Loading & Culled-File Sync
# =============================================================================

def load_descriptions_by_unit(cfg: CairnConfig) -> dict[str, StoryUnitDescription]:
    """Load all ``data/descriptions/**/*.md`` files keyed by lowercased unit ID."""
    if not cfg.maps.use_descriptions or not cfg.paths.descriptions_dir.exists():
        return {}

    out: dict[str, StoryUnitDescription] = {}
    for md_path in discover_description_files(cfg.paths.descriptions_dir):
        try:
            desc = parse_description_file(md_path)
            out[desc.unit.lower()] = desc
        except Exception as exc:
            print(f"  [WARN] Could not parse description {md_path.name}: {exc}")
    return out


UNIT_FOLDER_RE = re.compile(r"^Day(\d+)_(\d+)$", re.IGNORECASE)


def sync_day_units_from_output_folders(
    day_plan: dict,
    shared_waypoints: list[dict],
    cfg: CairnConfig,
) -> tuple[list[dict], bool, bool]:
    """Rebuild a day's story units from existing ``output/<date>/DayXX_YY/`` folders.

    Reuses every media item's already-interpolated GPX telemetry from
    ``build_trip_plan(cfg)`` (falling back to on-the-fly extraction if an extra
    file was placed in a folder manually), then recomputes each unit's full
    summary via ``compute_unit_summary()``.

    Returns:
        Tuple ``(units, used_disk_folders, differed_from_plan)``.
    """
    date_str = day_plan["date_str"]
    day_out_dir = cfg.paths.output_dir / date_str
    if not day_out_dir.is_dir():
        return day_plan["units"], False, False

    unit_dirs: list[tuple[int, int, Path]] = []
    for child in day_out_dir.iterdir():
        if not child.is_dir():
            continue
        m = UNIT_FOLDER_RE.match(child.name)
        if m:
            unit_dirs.append((int(m.group(1)), int(m.group(2)), child))

    if not unit_dirs:
        return day_plan["units"], False, False

    unit_dirs.sort(key=lambda t: (t[0], t[1]))
    gpx = day_plan["gpx"]
    start_ele = gpx["start_ele_ft"]
    aligned_by_name = {
        it["filename"].lower(): it
        for u in day_plan["units"]
        for it in u["items"]
    }

    disk_units: list[dict] = []
    prev_last: dict | None = None

    for _, _, unit_dir in unit_dirs:
        u_items: list[dict] = []
        for p in sorted(unit_dir.iterdir()):
            if not p.is_file() or p.name.endswith("_original"):
                continue
            if p.suffix.lower() not in cfg.media.all_media_exts:
                continue

            it = aligned_by_name.get(p.name.lower())
            if it is None:
                # Handle any media file dropped directly into DayXX_YY/ outside photo_sources
                it = extract_media_item(p, unit_dir.name, cfg)
                if it is None or it["time_utc"] is None:
                    print(f"  [WARN] {unit_dir.name}: Skipping unreadable file '{p.name}'.")
                    continue
                it["ts"] = it["time_utc"].timestamp()
                it["time_local"] = it["time_utc"].astimezone(cfg.trip.tz)
                it["local_date"] = it["time_local"].strftime("%Y-%m-%d")
                it.update(interpolate_gpx(gpx, it["ts"]))
                it["net_ele_ft"] = (
                    (it["ele_ft"] - start_ele)
                    if (it["ele_ft"] is not None and start_ele is not None)
                    else None
                )
            u_items.append(it)

        if not u_items:
            print(f"  [WARN] Skipping empty output folder: {unit_dir}")
            continue

        u_items.sort(key=lambda x: (x["ts"], x["filename"]))
        in_gap = gap_metrics(prev_last, u_items[0], cfg) if prev_last is not None else None
        disk_units.append(
            compute_unit_summary(unit_dir.name, u_items, in_gap, gpx, shared_waypoints, cfg)
        )
        prev_last = u_items[-1]

    if not disk_units:
        return day_plan["units"], False, False

    def _sig(units: list[dict]) -> list[tuple[str, tuple[str, ...]]]:
        return [
            (u["unit_id"].lower(), tuple(sorted(it["filename"].lower() for it in u["items"])))
            for u in units
        ]

    differed = _sig(disk_units) != _sig(day_plan["units"])
    return disk_units, True, differed


def prepare_unit_for_mapping(
    unit: dict,
    date_str: str,
    desc: StoryUnitDescription | None,
    cfg: CairnConfig,
) -> dict:
    """Align unit items with kept files in ``output/<date>/<unit>/``, indices, and bearings.

    Respects culled photos (if ``output/<date>/<unit>/`` already exists), preserves
    original ``manifest.md`` / description ``#NN`` indices before skipping
    ``*_GPS Status.jpg`` pins, and resolves 3-tier camera bearings.
    """
    unit_id = unit["unit_id"]
    items = list(unit["items"])

    # Filter out any photos manually culled from output/<date>/<unit>/
    exported_dir = cfg.paths.output_dir / date_str / unit_id
    if exported_dir.is_dir():
        kept_names = {
            p.name.lower()
            for p in exported_dir.iterdir()
            if p.is_file() and p.suffix.lower() in cfg.media.all_media_exts
        }
        if kept_names:
            filtered = [it for it in items if it["filename"].lower() in kept_names]
            if filtered:
                items = filtered

    media_lookup = desc.media_by_filename if desc else {}
    prepared_items: list[dict] = []

    for pos, it in enumerate(items, start=1):
        entry = media_lookup.get(it["filename"].lower())
        display_idx = entry.index if (entry and entry.index is not None) else pos
        caption = entry.description if entry else None

        lat, lon, coord_src = effective_coords(it)
        is_excluded_pin = it["is_gps_status"] and not cfg.maps.include_gps_status_pins
        bearings = (
            []
            if is_excluded_pin
            else resolve_item_bearings(
                it,
                caption=caption,
                parse_captions=cfg.maps.parse_caption_directions,
            )
        )

        prepared_items.append(
            {
                **it,
                "display_idx": display_idx,
                "pin_lat": lat,
                "pin_lon": lon,
                "pin_coord_src": coord_src,
                "exclude_pin": is_excluded_pin,
                "bearings": bearings,
            }
        )

    title = desc.title if (desc and desc.title) else None
    first, last = prepared_items[0], prepared_items[-1]
    mile_start = first["cum_mi"]
    mile_end = last["cum_mi"]
    mile_span = max(0.0, mile_end - mile_start)
    is_stationary = (mile_span < 0.02) or (unit["phase_str"] in {"PRE", "POST"})

    return {
        **unit,
        "title": title,
        "prepared_items": prepared_items,
        "plottable_items": [
            it for it in prepared_items
            if (not it["exclude_pin"]) and it["pin_lat"] is not None and it["pin_lon"] is not None
        ],
        "kept_count": len(prepared_items),
        "ts_start": first["ts"],
        "ts_end": last["ts"],
        "time_start": first["time_local"],
        "time_end": last["time_local"],
        "duration_str": format_duration(last["ts"] - first["ts"]),
        "mile_start": mile_start,
        "mile_end": mile_end,
        "mile_span": mile_span,
        "is_stationary": is_stationary,
    }


def slice_gpx_points_for_unit(gpx: dict, unit: dict) -> list[dict]:
    """Return GPX trackpoints strictly spanning ``unit`` with interpolated endpoints."""
    if unit["is_offsite"] or unit["is_stationary"]:
        return []

    pts = gpx["points"]
    if not pts:
        return []

    t0 = max(pts[0]["ts"], unit["ts_start"])
    t1 = min(pts[-1]["ts"], unit["ts_end"])
    if t1 <= t0:
        return []

    start_interp = interpolate_gpx(gpx, t0)
    end_interp = interpolate_gpx(gpx, t1)

    sliced: list[dict] = [
        {
            "ts": t0,
            "time_utc": datetime.fromtimestamp(t0, tz=timezone.utc),
            "lat": start_interp["lat"],
            "lon": start_interp["lon"],
            "ele_ft": start_interp["ele_ft"],
            "cum_mi": start_interp["cum_mi"],
        }
    ]
    for p in pts:
        if t0 < p["ts"] < t1:
            sliced.append(p)
    sliced.append(
        {
            "ts": t1,
            "time_utc": datetime.fromtimestamp(t1, tz=timezone.utc),
            "lat": end_interp["lat"],
            "lon": end_interp["lon"],
            "ele_ft": end_interp["ele_ft"],
            "cum_mi": end_interp["cum_mi"],
        }
    )
    return sliced


# =============================================================================
# Matplotlib Cartographic Rendering Helpers
# =============================================================================

def _compute_smoothed_elevation_series(gpx: dict, window: int) -> tuple[list[float], list[float]]:
    """Return parallel ``(miles, smooth_ele_ft)`` arrays matching ``export_units.py``."""
    pts = gpx["points"]
    raw_eles = [p["ele_ft"] for p in pts]
    half = max(1, window) // 2
    miles: list[float] = []
    eles: list[float] = []
    for i, p in enumerate(pts):
        lo = max(0, i - half)
        hi = min(len(pts), i + half + 1)
        vals = [e for e in raw_eles[lo:hi] if e is not None]
        if vals:
            miles.append(p["cum_mi"])
            eles.append(sum(vals) / len(vals))
    return miles, eles


def _draw_scale_bar_and_north_arrow(
    ax: Any,
    bounds: tuple[float, float, float, float],
    attribution: str,
) -> None:
    """Draw a crisp ground-accurate scale bar, North arrow, and subtle attribution."""
    import matplotlib.patheffects as pe
    from matplotlib.patches import FancyBboxPatch

    xmin, xmax, ymin, ymax = bounds
    span_x = xmax - xmin
    span_y = ymax - ymin

    _, mid_lat = mercator_to_lonlat(0.5 * (xmin + xmax), 0.5 * (ymin + ymax))
    cos_lat = max(0.2, math.cos(math.radians(mid_lat)))
    ground_width_mi = (span_x * cos_lat) / 1609.344

    # Pick a clean human-readable scale bar length (~18% of map width)
    target_mi = ground_width_mi * 0.18
    nice_mi = [0.05, 0.1, 0.2, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0]
    if target_mi < 0.15:
        target_ft = target_mi * 5280.0
        nice_ft = [100, 200, 250, 500, 750, 1000]
        bar_ft = min(nice_ft, key=lambda v: abs(v - target_ft))
        bar_merc_m = (bar_ft / 3.28084) / cos_lat
        bar_label = f"{bar_ft:,} ft"
    else:
        bar_mi = min(nice_mi, key=lambda v: abs(v - target_mi))
        bar_merc_m = (bar_mi * 1609.344) / cos_lat
        bar_label = f"{bar_mi:g} mi"

    # Scale bar in bottom-left corner with subtle translucent backing
    pad_x = span_x * 0.028
    pad_y = span_y * 0.045
    bx0 = xmin + pad_x
    by0 = ymin + pad_y
    box_w = bar_merc_m + span_x * 0.025
    box_h = span_y * 0.068

    ax.add_patch(
        FancyBboxPatch(
            (bx0 - span_x * 0.012, by0 - span_y * 0.018),
            box_w,
            box_h,
            boxstyle="round,pad=0.0,rounding_size=" + str(span_y * 0.008),
            facecolor="#0F172A",
            edgecolor="#475569",
            alpha=0.78,
            linewidth=0.8,
            zorder=24,
        )
    )
    ax.plot([bx0, bx0 + bar_merc_m], [by0, by0], color="#FFFFFF", linewidth=2.6, solid_capstyle="butt", zorder=25)
    tick_h = span_y * 0.012
    ax.plot([bx0, bx0], [by0 - tick_h * 0.3, by0 + tick_h], color="#FFFFFF", linewidth=1.6, zorder=25)
    ax.plot([bx0 + bar_merc_m, bx0 + bar_merc_m], [by0 - tick_h * 0.3, by0 + tick_h], color="#FFFFFF", linewidth=1.6, zorder=25)
    ax.text(
        bx0 + bar_merc_m / 2.0,
        by0 + span_y * 0.014,
        bar_label,
        color="#FFFFFF",
        fontsize=8.5,
        fontweight="bold",
        ha="center",
        va="bottom",
        zorder=26,
    )

    # North arrow in top-right corner
    nx = xmax - span_x * 0.036
    ny = ymax - span_y * 0.078
    arrow_len = span_y * 0.055
    ax.add_patch(
        FancyBboxPatch(
            (nx - span_x * 0.022, ny - span_y * 0.030),
            span_x * 0.044,
            span_y * 0.095,
            boxstyle="round,pad=0.0,rounding_size=" + str(span_y * 0.008),
            facecolor="#0F172A",
            edgecolor="#475569",
            alpha=0.78,
            linewidth=0.8,
            zorder=24,
        )
    )
    ax.annotate(
        "",
        xy=(nx, ny + arrow_len * 0.72),
        xytext=(nx, ny - arrow_len * 0.35),
        arrowprops={"arrowstyle": "-|>,head_width=0.32,head_length=0.45", "color": "#FFFFFF", "lw": 1.8},
        zorder=25,
    )
    ax.text(
        nx,
        ny + arrow_len * 0.76,
        "N",
        color="#FFFFFF",
        fontsize=9,
        fontweight="bold",
        ha="center",
        va="bottom",
        zorder=26,
    )

    # Compact basemap attribution in bottom-right corner
    ax.text(
        xmax - span_x * 0.012,
        ymin + span_y * 0.012,
        attribution,
        color="#E2E8F0",
        fontsize=6.8,
        ha="right",
        va="bottom",
        bbox={"facecolor": "#0F172A", "alpha": 0.68, "edgecolor": "none", "pad": 2.0},
        path_effects=[pe.withStroke(linewidth=1.2, foreground="#0F172A")],
        zorder=26,
    )


def _draw_named_waypoints(
    ax: Any,
    waypoints: list[dict],
    bounds: tuple[float, float, float, float],
    panel_w_px: int = 1450,
    panel_h_px: int = 800,
    gnis_features: list[dict] | None = None,
    avoid_boxes_px: list[tuple[float, float, float, float]] | None = None,
    max_labels: int = 14,
) -> list[tuple[float, float, float, float]]:
    """Plot prominent user waypoints and USGS GNIS geographic feature names with collision avoidance.

    User waypoints (``data/waypoints.csv`` and GPX ``<wpt>``) always take top
    priority, followed by GNIS summits/buttes/points, springs/rapids/falls,
    valleys/basins/ridges, and historic camps. Every label avoids overlapping
    HUD corners, Start/Stop dots, placed photo pin badges, and other labels.
    """
    import matplotlib.patheffects as pe

    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)

    # Combine user waypoints (priority 0) with GNIS features (priority 1..4)
    candidates: list[dict] = []
    for w in waypoints:
        name = str(w.get("name") or "").strip()
        if name:
            candidates.append(
                {
                    "name": name,
                    "lat": w["lat"],
                    "lon": w["lon"],
                    "category": "waypoint",
                    "priority": 0,
                }
            )
    for gf in (gnis_features or []):
        candidates.append(gf)

    candidates.sort(key=lambda item: (item["priority"], item["name"].lower()))

    # Protect HUD corners + any caller-supplied photo-badge/endpoint boxes
    occupied: list[tuple[float, float, float, float]] = [
        (0.0, panel_h_px - 92.0, min(panel_w_px * 0.30, 350.0), float(panel_h_px)),
        (panel_w_px - 102.0, 0.0, float(panel_w_px), 112.0),
        (panel_w_px - 440.0, panel_h_px - 36.0, float(panel_w_px), float(panel_h_px)),
    ]
    if avoid_boxes_px:
        occupied.extend(avoid_boxes_px)

    margin_x = 18.0
    margin_y = 14.0
    seen: set[str] = set()
    placed_boxes: list[tuple[float, float, float, float]] = []
    placed_count = 0

    for feat in candidates:
        if placed_count >= max_labels:
            break
        name = feat["name"]
        key = name.lower()
        if key in seen:
            continue

        mx, my = lonlat_to_mercator(feat["lon"], feat["lat"])
        if not (xmin <= mx <= xmax and ymin <= my <= ymax):
            continue

        px = (mx - xmin) / span_x * panel_w_px
        py = (ymax - my) / span_y * panel_h_px
        if not (margin_x <= px <= panel_w_px - margin_x and margin_y <= py <= panel_h_px - margin_y):
            continue

        cat = feat.get("category", "landform")
        is_water = cat in {"water", "stream"}
        has_marker = cat in {"waypoint", "peak", "water", "cultural"}
        font_sz = 8.4 if cat in {"waypoint", "peak"} else 7.8
        est_hw = max(24.0, len(name) * (font_sz * 0.40) + 6.0)
        est_hh = font_sz * 0.85 + 3.0

        # Candidate label anchor offsets in screen pixels (dx, dy, ha, va)
        if has_marker:
            offsets = [
                (0.0, -(est_hh + 7.0), "center", "bottom"),
                (0.0, +(est_hh + 7.0), "center", "top"),
                (+(est_hw + 9.0), 0.0, "left", "center"),
                (-(est_hw + 9.0), 0.0, "right", "center"),
            ]
        else:
            offsets = [
                (0.0, 0.0, "center", "center"),
                (0.0, -(est_hh + 6.0), "center", "bottom"),
                (0.0, +(est_hh + 6.0), "center", "top"),
            ]

        chosen = None
        for dx, dy, ha, va in offsets:
            lx = px + dx
            ly = py + dy
            if ha == "left":
                bx0, bx1 = lx, lx + 2.0 * est_hw
            elif ha == "right":
                bx0, bx1 = lx - 2.0 * est_hw, lx
            else:
                bx0, bx1 = lx - est_hw, lx + est_hw

            if va == "bottom":
                by0, by1 = ly - 2.0 * est_hh, ly
            elif va == "top":
                by0, by1 = ly, ly + 2.0 * est_hh
            else:
                by0, by1 = ly - est_hh, ly + est_hh

            box = (bx0, by0, bx1, by1)
            if bx0 < margin_x or bx1 > panel_w_px - margin_x or by0 < margin_y or by1 > panel_h_px - margin_y:
                continue
            if any(_boxes_overlap(box, ob, pad=4.0) for ob in occupied):
                continue
            chosen = (lx, ly, ha, va, box)
            break

        if chosen is None:
            continue

        lx, ly, ha, va, box = chosen
        seen.add(key)
        occupied.append(box)
        placed_boxes.append(box)
        if has_marker:
            m_box = (px - 7.0, py - 7.0, px + 7.0, py + 7.0)
            occupied.append(m_box)
            placed_boxes.append(m_box)
        placed_count += 1

        # Project text pixel position back into Web Mercator data coordinates
        text_mx = xmin + (lx / panel_w_px) * span_x
        text_my = ymax - (ly / panel_h_px) * span_y

        if cat == "waypoint":
            ax.scatter([mx], [my], marker="^", s=44, facecolor="#F8FAFC", edgecolor="#0F172A", linewidth=1.1, zorder=11)
            txt_color = "#FFFFFF"
            font_style = "normal"
        elif cat == "peak":
            ax.scatter([mx], [my], marker="^", s=38, facecolor="#FEF08A", edgecolor="#0F172A", linewidth=1.1, zorder=11)
            txt_color = "#F8FAFC"
            font_style = "normal"
        elif is_water:
            if cat == "water":
                ax.scatter([mx], [my], marker="o", s=26, facecolor="#38BDF8", edgecolor="#0F172A", linewidth=1.0, zorder=11)
            txt_color = "#7DD3FC"
            font_style = "italic"
        elif cat == "cultural":
            ax.scatter([mx], [my], marker="D", s=26, facecolor="#FDE68A", edgecolor="#0F172A", linewidth=1.0, zorder=11)
            txt_color = "#FEF3C7"
            font_style = "normal"
        else:
            txt_color = "#F1F5F9"
            font_style = "italic"

        ax.text(
            text_mx,
            text_my,
            name,
            color=txt_color,
            fontsize=font_sz,
            fontweight="bold",
            fontstyle=font_style,
            ha=ha,
            va=va,
            path_effects=[pe.withStroke(linewidth=3.0, foreground="#0F172A")],
            zorder=12,
        )

    return placed_boxes


def _draw_offline_grid_fallback(ax: Any, bounds: tuple[float, float, float, float]) -> None:
    """Draw a subtle dark cartographic grid when basemap tiles are unavailable."""
    xmin, xmax, ymin, ymax = bounds
    ax.set_facecolor("#1E2530")
    ax.grid(True, color="#334155", linestyle=":", linewidth=0.6, alpha=0.7)
    ax.text(
        0.5 * (xmin + xmax),
        ymin + (ymax - ymin) * 0.96,
        "[Offline / Tile Unavailable — Vector Route View]",
        color="#94A3B8",
        fontsize=8,
        ha="center",
        va="top",
        zorder=25,
    )


def _is_breadcrumb_gpx(gpx: dict) -> bool:
    """Return ``True`` if ``gpx`` was synthesized in point-to-point breadcrumb mode."""
    if gpx.get("gpx_source_mode") == "breadcrumb":
        return True
    name_low = str(gpx.get("name") or "").lower()
    desc_low = str(gpx.get("gpx_description") or "").lower()
    return ("mode=breadcrumb" in desc_low) or (name_low.startswith("photo-") and "breadcrumb" in name_low)


def _draw_elevation_panel(
    ax: Any,
    gpx: dict,
    cfg: CairnConfig,
    highlight_unit: dict | None = None,
    overview_units: list[dict] | None = None,
) -> None:
    """Render the paired full-day smoothed elevation profile strip."""
    import matplotlib.ticker as mticker

    miles, eles = _compute_smoothed_elevation_series(gpx, cfg.telemetry.ele_smooth_window)
    ax.set_facecolor(PANEL_BG_HEX)
    for spine in ax.spines.values():
        spine.set_color(BORDER_HEX)
        spine.set_linewidth(0.9)

    if not miles or not eles:
        ax.text(0.5, 0.5, "No GPX elevation data", color=TEXT_MUTED_HEX, ha="center", va="center", transform=ax.transAxes)
        return

    ymin = min(eles)
    ymax = max(eles)
    yrange = max(120.0, ymax - ymin)
    y_lo = ymin - yrange * 0.14
    y_hi = ymax + yrange * 0.18

    is_breadcrumb = _is_breadcrumb_gpx(gpx)
    ele_ls = (0, (4.0, 3.0)) if is_breadcrumb else "-"

    # Base full-day elevation curve & subtle fill
    ax.fill_between(miles, y_lo, eles, color="#64748B", alpha=0.14 if is_breadcrumb else 0.22, zorder=2)
    ax.plot(miles, eles, color="#94A3B8", linewidth=1.6, linestyle=ele_ls, zorder=3)
    if is_breadcrumb:
        ax.scatter(miles, eles, s=16, facecolor="#CBD5E1", edgecolor="#0F172A", linewidth=0.6, zorder=3.5)

    if overview_units is not None:
        # Shade each active story unit band with alternating colors matching the overview map
        for idx, u in enumerate(overview_units):
            color = OVERVIEW_UNIT_PALETTE[idx % len(OVERVIEW_UNIT_PALETTE)]
            unit_num = f"{idx + 1:02d}"
            if u["is_offsite"]:
                continue
            if u["is_stationary"]:
                m_pt = u["mile_start"]
                ax.axvline(m_pt, color=color, linestyle="--", linewidth=1.2, alpha=0.85, zorder=4)
                ax.text(
                    m_pt,
                    y_hi - yrange * 0.04,
                    unit_num,
                    color=color,
                    fontsize=7.2,
                    fontweight="bold",
                    ha="center",
                    va="top",
                    bbox={"facecolor": "#0F172A", "edgecolor": color, "alpha": 0.85, "pad": 1.2, "lw": 0.7},
                    zorder=7,
                )
            else:
                ms, me = u["mile_start"], u["mile_end"]
                ax.axvspan(ms, me, color=color, alpha=0.16, zorder=1)
                seg_m = [m for m in miles if ms <= m <= me]
                seg_e = [e for m, e in zip(miles, eles) if ms <= m <= me]
                if len(seg_m) >= 2:
                    ax.plot(seg_m, seg_e, color=color, linewidth=2.4 if is_breadcrumb else 2.6, linestyle=ele_ls, zorder=5)
                ax.text(
                    0.5 * (ms + me),
                    y_hi - yrange * 0.04,
                    unit_num,
                    color=color,
                    fontsize=7.4,
                    fontweight="bold",
                    ha="center",
                    va="top",
                    bbox={"facecolor": "#0F172A", "edgecolor": color, "alpha": 0.85, "pad": 1.2, "lw": 0.7},
                    zorder=7,
                )

    elif highlight_unit is not None and not highlight_unit["is_offsite"]:
        hl_color = cfg.maps.track_highlight_color
        if highlight_unit["is_stationary"]:
            m_pt = highlight_unit["mile_start"]
            e_pt = highlight_unit["ele_start"] if highlight_unit["ele_start"] is not None else eles[-1]
            ax.axvline(m_pt, color=hl_color, linestyle="--", linewidth=1.6, zorder=4)
            ax.scatter([m_pt], [e_pt], s=55, facecolor=hl_color, edgecolor="#FFFFFF", linewidth=1.4, zorder=6)
            ax.text(
                m_pt,
                y_hi - yrange * 0.05,
                f" {highlight_unit['unit_id']} ({highlight_unit['phase_str']})",
                color=hl_color,
                fontsize=8.0,
                fontweight="bold",
                ha="right" if m_pt > miles[-1] * 0.75 else "left",
                va="top",
                zorder=7,
            )
        else:
            ms, me = highlight_unit["mile_start"], highlight_unit["mile_end"]
            ax.axvspan(ms, me, color=hl_color, alpha=0.22, zorder=1)
            seg_m = [m for m in miles if ms <= m <= me]
            seg_e = [e for m, e in zip(miles, eles) if ms <= m <= me]
            if len(seg_m) >= 2:
                ax.fill_between(seg_m, y_lo, seg_e, color=hl_color, alpha=0.18 if is_breadcrumb else 0.25, zorder=3)
                ax.plot(seg_m, seg_e, color=hl_color, linewidth=2.6 if is_breadcrumb else 3.0, linestyle=ele_ls, zorder=5)
                ax.scatter(
                    [seg_m[0], seg_m[-1]],
                    [seg_e[0], seg_e[-1]],
                    s=34,
                    facecolor=[START_PIN_HEX, END_PIN_HEX],
                    edgecolor="#FFFFFF",
                    linewidth=1.0,
                    zorder=6,
                )

    ax.set_xlim(0.0, max(0.1, miles[-1]))
    ax.set_ylim(y_lo, y_hi)
    ax.grid(True, color="#334155", linestyle="--", linewidth=0.5, alpha=0.6)
    ax.tick_params(colors=TEXT_MUTED_HEX, labelsize=8.0)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:,.0f} ft"))
    ax.xaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.1f} mi"))
    ax.yaxis.set_major_locator(mticker.MaxNLocator(nbins=4))
    ax.xaxis.set_major_locator(mticker.MaxNLocator(nbins=7))
    ele_prefix = "Photo-Stop Elevation Profile (Point-to-Point)" if is_breadcrumb else "Day Elevation Profile"
    ax.set_title(
        f"{ele_prefix}  (Total {gpx['total_mi']:.2f} mi  |  "
        f"+{gpx['total_gain_ft']:,.0f} / -{gpx['total_loss_ft']:,.0f} ft smoothed)",
        color=TEXT_MUTED_HEX,
        fontsize=8.5,
        loc="left",
        pad=4,
    )


def _save_figure_jpeg(fig: Any, out_path: Path, dpi: int, jpeg_quality: int) -> None:
    """Render a Matplotlib figure to an optimized JPEG via Pillow."""
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, facecolor=fig.get_facecolor())
    buf.seek(0)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(buf) as im:
        im.convert("RGB").save(out_path, format="JPEG", quality=jpeg_quality, optimize=True)


# =============================================================================
# Map Card Renderers (Day Overview + Zoomed Story Unit)
# =============================================================================

def render_day_overview_map(
    day_plan: dict,
    prepared_units: list[dict],
    waypoints: list[dict],
    preset: BasemapPreset,
    out_path: Path,
    cfg: CairnConfig,
    offline: bool = False,
) -> None:
    """Render ``DayXX_overview_map.jpg`` showing the full day's route & unit Start/Stop pins."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.patheffects as pe
    import matplotlib.pyplot as plt
    from matplotlib.gridspec import GridSpec

    gpx = day_plan["gpx"]
    pts = gpx["points"]
    if not pts:
        return

    mp = cfg.maps
    tz_lbl = cfg.trip.tz_label
    fig_w_in = mp.width_px / mp.dpi
    fig_h_in = mp.height_px / mp.dpi

    fig = plt.figure(figsize=(fig_w_in, fig_h_in), dpi=mp.dpi, facecolor=CARD_BG_HEX)
    if mp.include_elevation_profile:
        gs = GridSpec(2, 1, figure=fig, height_ratios=[0.74, 0.26], hspace=0.15, left=0.06, right=0.98, top=0.840, bottom=0.06)
        ax_map = fig.add_subplot(gs[0])
        ax_ele = fig.add_subplot(gs[1])
    else:
        gs = GridSpec(1, 1, figure=fig, left=0.04, right=0.98, top=0.840, bottom=0.04)
        ax_map = fig.add_subplot(gs[0])
        ax_ele = None

    # Determine map panel pixel geometry for exact Web Mercator aspect ratio
    pos = ax_map.get_position()
    panel_w_px = max(300, int(round(pos.width * mp.width_px)))
    panel_h_px = max(200, int(round(pos.height * mp.height_px)))

    track_lonlat = [(p["lon"], p["lat"]) for p in pts]
    bounds = compute_framed_mercator_bounds(
        track_lonlat,
        aspect_w_over_h=panel_w_px / panel_h_px,
        pad_frac=0.14,
        min_span_mi=max(0.5, mp.min_unit_span_mi),
    )

    use_dem_contours = (
        _preset_supports_usgs_contours(preset)
        and mp.contour_source == "3dep_dem"
        and mp.contour_mode != "off"
        and mp.contour_opacity > 0.0
    )
    dem_ft = (
        _fetch_cached_dem_grid(bounds, panel_w_px, panel_h_px, mp.tile_cache_dir, offline=offline)
        if use_dem_contours
        else None
    )

    basemap_img, had_tiles = fetch_basemap_image(
        preset,
        bounds,
        panel_w_px,
        panel_h_px,
        mp.tile_cache_dir,
        offline=offline,
        is_overview=True,
        contour_mode=mp.contour_mode,
        contour_color=mp.contour_color,
        contour_casing=mp.contour_casing,
        contour_casing_opacity=mp.contour_casing_opacity,
        contour_opacity=mp.contour_opacity,
        contour_max_density=mp.contour_max_density,
        skip_raster_contours=(dem_ft is not None),
    )
    xmin, xmax, ymin, ymax = bounds

    if had_tiles:
        ax_map.imshow(basemap_img, extent=(xmin, xmax, ymin, ymax), origin="upper", interpolation="bilinear", zorder=0)
    else:
        _draw_offline_grid_fallback(ax_map, bounds)

    contour_polylines = (
        _draw_dem_contours(ax_map, dem_ft, bounds, panel_w_px, panel_h_px, cfg, is_overview=True)
        if dem_ft is not None
        else []
    )

    is_breadcrumb = _is_breadcrumb_gpx(gpx)

    # Full-day context track (dark casing + bright muted line; dotted in breadcrumb mode)
    tx, ty = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in pts))
    if is_breadcrumb:
        ax_map.plot(tx, ty, color="#0F172A", linewidth=3.4, alpha=0.65, linestyle=(0, (3.0, 3.0)), zorder=3)
        ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=1.6, alpha=0.82, linestyle=(0, (3.0, 3.0)), zorder=4)
    else:
        ax_map.plot(tx, ty, color="#0F172A", linewidth=4.8, alpha=0.85, solid_capstyle="round", zorder=3)
        ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=2.2, alpha=0.9, solid_capstyle="round", zorder=4)

    # Overlay each story unit's track segment & simple Start/Stop annotations.
    # Pre-seed Day Start and Day End so unit badge '01' offsets cleanly beside the green Start dot.
    span_x = xmax - xmin
    span_y = ymax - ymin
    label_anchors: list[tuple[float, float]] = [(tx[0], ty[0]), (tx[-1], ty[-1])]

    for idx, u in enumerate(prepared_units):
        color = OVERVIEW_UNIT_PALETTE[idx % len(OVERVIEW_UNIT_PALETTE)]
        unit_num = f"{idx + 1:02d}"

        if u["is_offsite"]:
            continue

        u_slice = slice_gpx_points_for_unit(gpx, u)
        if len(u_slice) >= 2:
            ux, uy = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in u_slice))
            if is_breadcrumb:
                ax_map.plot(ux, uy, color="#0F172A", linewidth=4.8, alpha=0.78, linestyle=(0, (5.0, 3.5)), zorder=6)
                ax_map.plot(ux, uy, color=color, linewidth=2.6, alpha=0.95, linestyle=(0, (5.0, 3.5)), zorder=7)
                ax_map.scatter(ux, uy, s=18, facecolor=color, edgecolor="#0F172A", linewidth=0.8, zorder=8)
            else:
                ax_map.plot(ux, uy, color="#0F172A", linewidth=6.2, alpha=0.88, solid_capstyle="round", zorder=6)
                ax_map.plot(ux, uy, color=color, linewidth=3.4, alpha=0.98, solid_capstyle="round", zorder=7)
            sx, sy = ux[0], uy[0]
            ex, ey = ux[-1], uy[-1]
            # Subtle Stop tick diamond
            ax_map.scatter([ex], [ey], marker="D", s=34, facecolor=color, edgecolor="#0F172A", linewidth=1.1, zorder=15)
        else:
            lat, lon, _ = u["start_coords"]
            if lat is None or lon is None:
                continue
            sx, sy = lonlat_to_mercator(lon, lat)

        # Deconflict overlapping numbered badges (e.g., stationary camp units near trail end)
        ox, oy = sx, sy
        for attempt in range(8):
            if not any(abs(ox - ax0) < span_x * 0.032 and abs(oy - ay0) < span_y * 0.042 for ax0, ay0 in label_anchors):
                break
            ang = math.radians(45.0 * attempt + 30.0)
            rad_x = span_x * 0.030 * (1 + attempt // 4)
            rad_y = span_y * 0.042 * (1 + attempt // 4)
            ox = sx + math.cos(ang) * rad_x
            oy = sy + math.sin(ang) * rad_y
        label_anchors.append((ox, oy))

        if ox != sx or oy != sy:
            ax_map.plot([sx, ox], [sy, oy], color="#FFFFFF", linewidth=1.0, alpha=0.85, zorder=16)

        badge_shape = "s" if u["is_stationary"] else "o"
        ax_map.scatter([sx], [sy], marker=badge_shape, s=28, facecolor=color, edgecolor="#0F172A", linewidth=1.0, zorder=16)
        ax_map.text(
            ox,
            oy,
            unit_num,
            color="#0F172A",
            fontsize=8.2,
            fontweight="bold",
            ha="center",
            va="center",
            bbox={"boxstyle": "circle,pad=0.26" if not u["is_stationary"] else "round,pad=0.22", "facecolor": color, "edgecolor": "#0F172A", "linewidth": 1.3},
            zorder=18,
        )

    # Prominent Day Start & Day End indicators
    ax_map.scatter([tx[0]], [ty[0]], s=90, facecolor=START_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
    ax_map.scatter([tx[-1]], [ty[-1]], s=90, facecolor=END_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)

    gnis_feats = fetch_gnis_features(bounds, mp.tile_cache_dir, offline=offline) if mp.show_gnis_features else []
    ov_avoid: list[tuple[float, float, float, float]] = [
        ((ax0 - xmin) / span_x * panel_w_px - 18.0, (ymax - ay0) / span_y * panel_h_px - 18.0,
         (ax0 - xmin) / span_x * panel_w_px + 18.0, (ymax - ay0) / span_y * panel_h_px + 18.0)
        for ax0, ay0 in label_anchors
    ]
    wpt_boxes = _draw_named_waypoints(
        ax_map,
        waypoints,
        bounds,
        panel_w_px=panel_w_px,
        panel_h_px=panel_h_px,
        gnis_features=gnis_feats,
        avoid_boxes_px=ov_avoid,
        max_labels=16,
    )
    if contour_polylines:
        ov_track_px = [
            ((mx0 - xmin) / span_x * panel_w_px, (ymax - my0) / span_y * panel_h_px)
            for mx0, my0 in zip(tx, ty)
        ]
        _draw_dynamic_contour_labels(
            ax_map,
            contour_polylines,
            bounds,
            panel_w_px=panel_w_px,
            panel_h_px=panel_h_px,
            avoid_boxes_px=ov_avoid + wpt_boxes,
            track_pts_px=ov_track_px,
            cfg=cfg,
            is_overview=True,
        )
    _draw_scale_bar_and_north_arrow(ax_map, bounds, preset.attribution)

    ax_map.set_xlim(xmin, xmax)
    ax_map.set_ylim(ymin, ymax)
    ax_map.set_aspect("equal", adjustable="box")
    ax_map.set_xticks([])
    ax_map.set_yticks([])
    for spine in ax_map.spines.values():
        spine.set_color(BORDER_HEX)
        spine.set_linewidth(1.0)

    # Top Header Banner
    net_ele = (
        gpx["end_ele_ft"] - gpx["start_ele_ft"]
        if (gpx["start_ele_ft"] is not None and gpx["end_ele_ft"] is not None)
        else 0.0
    )
    total_items = sum(u["kept_count"] for u in prepared_units)
    from matplotlib.lines import Line2D

    fig.text(
        0.04,
        0.968,
        f"Day {day_plan['day_num']:02d} Overview — {gpx['route_title']}",
        color=TEXT_PRIMARY_HEX,
        fontsize=14.5,
        fontweight="bold",
        ha="left",
        va="top",
    )
    fig.text(
        0.04,
        0.924,
        f"{day_plan['date_str']}  |  {gpx['start_local']:%H:%M}–{gpx['end_local']:%H:%M} {tz_lbl}  |  "
        f"{gpx['total_mi']:.2f} mi  |  {gpx['start_ele_ft']:,.0f} → {gpx['end_ele_ft']:,.0f} ft (net {net_ele:+,.0f} ft)  |  "
        f"{len(prepared_units)} story units ({total_items} items)",
        color=TEXT_MUTED_HEX,
        fontsize=9.3,
        ha="left",
        va="top",
    )

    # Dedicated color-coded legend row cleanly below the subtitle (never overlaps telemetry)
    ov_handles = [
        Line2D([0], [0], marker="o", color="none", markerfacecolor=START_PIN_HEX, markeredgecolor="#FFFFFF", markeredgewidth=1.2, markersize=7.5, label="Day Start"),
        Line2D([0], [0], marker="o", color="none", markerfacecolor=END_PIN_HEX, markeredgecolor="#FFFFFF", markeredgewidth=1.2, markersize=7.5, label="Day End"),
        Line2D([0], [0], marker="o", color="none", markerfacecolor=OVERVIEW_UNIT_PALETTE[0], markeredgecolor="#0F172A", markeredgewidth=1.0, markersize=7.5, label="Unit Start"),
        Line2D([0], [0], marker="D", color="none", markerfacecolor=OVERVIEW_UNIT_PALETTE[0], markeredgecolor="#0F172A", markeredgewidth=1.0, markersize=6.5, label="Unit Stop"),
    ]
    if any(u["is_stationary"] and not u["is_offsite"] for u in prepared_units):
        ov_handles.append(
            Line2D([0], [0], marker="s", color="none", markerfacecolor=CAMP_PIN_HEX, markeredgecolor="#0F172A", markeredgewidth=1.0, markersize=7.0, label="Camp / Night Unit")
        )
    if is_breadcrumb:
        ov_handles.append(
            Line2D([0], [0], color=OVERVIEW_UNIT_PALETTE[0], linewidth=2.4, linestyle=(0, (4.5, 3.0)), label="Photo Breadcrumb (Point-to-Point)")
        )
    fig.legend(
        handles=ov_handles,
        loc="center left",
        bbox_to_anchor=(0.036, 0.874),
        ncol=len(ov_handles),
        frameon=False,
        fontsize=8.3,
        labelcolor="#CBD5E1",
        handletextpad=0.45,
        columnspacing=1.4,
        borderaxespad=0.0,
    )

    if ax_ele is not None:
        _draw_elevation_panel(ax_ele, gpx, cfg, overview_units=prepared_units)

    _save_figure_jpeg(fig, out_path, mp.dpi, mp.jpeg_quality)
    plt.close(fig)


def _estimate_badge_half_size_px(label: str, is_single: bool) -> tuple[float, float]:
    """Estimate rendered screen half-width and half-height (px) of a numbered pin badge."""
    if is_single:
        return 14.0, 14.0
    half_w = max(16.0, 4.8 * len(label) + 9.0)
    return half_w, 12.5


def _boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    pad: float = 3.0,
) -> bool:
    """Return ``True`` if two pixel bounding boxes ``(x0, y0, x1, y1)`` overlap."""
    return not (
        a[2] + pad <= b[0]
        or b[2] + pad <= a[0]
        or a[3] + pad <= b[1]
        or b[3] + pad <= a[1]
    )


def _angular_diff_deg(a: float, b: float) -> float:
    """Return shortest angular distance in degrees ``[0, 180]`` between two bearings."""
    d = abs((a - b) % 360.0)
    return 360.0 - d if d > 180.0 else d


def _point_to_box_dist_px(px: float, py: float, box: tuple[float, float, float, float]) -> float:
    """Return Euclidean pixel distance from point ``(px, py)`` to axis-aligned ``box``."""
    dx = max(box[0] - px, 0.0, px - box[2])
    dy = max(box[1] - py, 0.0, py - box[3])
    return math.hypot(dx, dy)


def _segments_intersect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
) -> bool:
    """Return ``True`` if 2D line segments ``p1-p2`` and ``q1-q2`` strictly cross."""
    def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    o1 = _orient(p1, p2, q1)
    o2 = _orient(p1, p2, q2)
    o3 = _orient(q1, q2, p1)
    o4 = _orient(q1, q2, p2)
    return (o1 * o2 < 0.0) and (o3 * o4 < 0.0)


def _place_unit_pin_badges(
    clusters: list[PinCluster],
    cluster_wedges: list[tuple[list[tuple[float, float]], bool]],
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    start_px: tuple[float, float] | None,
    end_px: tuple[float, float] | None,
    track_pts_px: list[tuple[float, float]],
) -> list[tuple[float, float, bool, bool]]:
    """Compute displaced, collision-free badge placements ``(badge_mx, badge_my, displaced, on_endpoint)``.

    Displaces **every** numbered photo/video badge off its GPS anchor point with
    a crisp leader line so the active trail line, green Start dot, red Stop dot,
    blue/purple anchor dots, and yellow camera view wedges all remain completely
    unobstructed on every zoomed story-unit map.
    """
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)

    # Pre-seed ALL anchor dots (Start, Stop, and every cluster GPS point) so no
    # displaced badge can ever land on top of another photo's on-track anchor dot.
    obstacles: list[tuple[float, float, float, float]] = []
    if start_px is not None:
        obstacles.append((start_px[0] - 13.0, start_px[1] - 13.0, start_px[0] + 13.0, start_px[1] + 13.0))
    if end_px is not None:
        obstacles.append((end_px[0] - 13.0, end_px[1] - 13.0, end_px[0] + 13.0, end_px[1] + 13.0))
    for cl in clusters:
        obstacles.append((cl.px - 9.5, cl.py - 9.5, cl.px + 9.5, cl.py + 9.5))

    # Avoid HUD boxes: bottom-left scale bar, top-right North arrow, bottom-right attribution
    hud_boxes = [
        (0.0, panel_h_px - 88.0, min(panel_w_px * 0.30, 340.0), float(panel_h_px)),
        (panel_w_px - 96.0, 0.0, float(panel_w_px), 106.0),
        (panel_w_px - 420.0, panel_h_px - 34.0, float(panel_w_px), float(panel_h_px)),
    ]

    if len(track_pts_px) > 100:
        step = max(1, len(track_pts_px) // 100)
        sampled_track = track_pts_px[::step]
    else:
        sampled_track = track_pts_px

    def _px_to_merc(px: float, py: float) -> tuple[float, float]:
        mx = xmin + (px / panel_w_px) * span_x
        my = ymax - (py / panel_h_px) * span_y
        return mx, my

    placements: list[tuple[float, float, bool, bool]] = []
    placed_leaders: list[tuple[tuple[float, float], tuple[float, float]]] = []
    margin_x = 24.0
    margin_y = 20.0

    for cl, (wedges, _is_halo) in zip(clusters, cluster_wedges):
        lbl = cl.label
        is_single = len(cl.indices) == 1 and len(lbl) <= 2
        hw, hh = _estimate_badge_half_size_px(lbl, is_single)

        on_endpoint = False
        if start_px is not None and math.hypot(cl.px - start_px[0], cl.py - start_px[1]) <= 14.0:
            on_endpoint = True
        if end_px is not None and math.hypot(cl.px - end_px[0], cl.py - end_px[1]) <= 14.0:
            on_endpoint = True

        # Search 16 compass angles x 3 rings for the cleanest displaced callout position
        best_score = float("inf")
        best_px = (cl.px, cl.py)
        base_r = max(34.0, hw + 17.0)
        radii = (base_r, base_r + 18.0, base_r + 38.0)

        for r_idx, rad in enumerate(radii):
            for k in range(16):
                compass_deg = k * 22.5
                ang_rad = math.radians(compass_deg)
                # Screen coordinates: +x = East (+sin), -y = North (-cos)
                cx = cl.px + math.sin(ang_rad) * rad
                cy = cl.py - math.cos(ang_rad) * rad
                cand_box = (cx - hw, cy - hh, cx + hw, cy + hh)

                score = r_idx * 6.0  # Mild preference for tight, readable leader lines

                if (
                    cand_box[0] < margin_x
                    or cand_box[2] > panel_w_px - margin_x
                    or cand_box[1] < margin_y
                    or cand_box[3] > panel_h_px - margin_y
                ):
                    score += 5000.0

                for ob in obstacles:
                    if _boxes_overlap(cand_box, ob, pad=4.0):
                        score += 2000.0
                for hb in hud_boxes:
                    if _boxes_overlap(cand_box, hb, pad=3.0):
                        score += 1200.0

                # Prevent crossing leader lines between nearby switchback callouts
                cand_seg = ((cl.px, cl.py), (cx, cy))
                for l_start, l_end in placed_leaders:
                    if _segments_intersect(cand_seg[0], cand_seg[1], l_start, l_end):
                        score += 650.0

                # Step cleanly off the trail polyline (measured to full badge box edges)
                if sampled_track:
                    min_edge_d = min(_point_to_box_dist_px(tx0, ty0, cand_box) for tx0, ty0 in sampled_track)
                    if min_edge_d < 12.0:
                        score += (12.0 - min_edge_d) * 14.0

                # Prefer stepping behind/away from this cluster's own yellow camera view wedges
                for w_center, w_sweep in wedges:
                    ang_sep = _angular_diff_deg(compass_deg, w_center)
                    if ang_sep < (w_sweep / 2.0 + 20.0):
                        score += 55.0

                if score < best_score:
                    best_score = score
                    best_px = (cx, cy)

        bx, by = _px_to_merc(best_px[0], best_px[1])
        placed_box = (best_px[0] - hw, best_px[1] - hh, best_px[0] + hw, best_px[1] + hh)
        obstacles.append(placed_box)
        placed_leaders.append(((cl.px, cl.py), best_px))
        placements.append((bx, by, True, on_endpoint))

    return placements


def render_unit_map(
    day_plan: dict,
    unit: dict,
    waypoints: list[dict],
    preset: BasemapPreset,
    out_path: Path,
    cfg: CairnConfig,
    offline: bool = False,
) -> tuple[int, int]:
    """Render zoomed ``DayXX_YY_map.jpg`` with clustered pins and 3-tier FOV wedges.

    Returns:
        Tuple ``(num_clusters, num_wedges)`` for console reporting.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.gridspec import GridSpec
    from matplotlib.patches import Circle, Wedge

    gpx = day_plan["gpx"]
    pts = gpx["points"]
    mp = cfg.maps
    tz_lbl = cfg.trip.tz_label

    fig_w_in = mp.width_px / mp.dpi
    fig_h_in = mp.height_px / mp.dpi

    fig = plt.figure(figsize=(fig_w_in, fig_h_in), dpi=mp.dpi, facecolor=CARD_BG_HEX)
    if mp.include_elevation_profile and not unit["is_offsite"]:
        gs = GridSpec(2, 1, figure=fig, height_ratios=[0.74, 0.26], hspace=0.15, left=0.06, right=0.98, top=0.840, bottom=0.06)
        ax_map = fig.add_subplot(gs[0])
        ax_ele = fig.add_subplot(gs[1])
    else:
        gs = GridSpec(1, 1, figure=fig, left=0.04, right=0.98, top=0.840, bottom=0.04)
        ax_map = fig.add_subplot(gs[0])
        ax_ele = None

    pos = ax_map.get_position()
    panel_w_px = max(300, int(round(pos.width * mp.width_px)))
    panel_h_px = max(200, int(round(pos.height * mp.height_px)))

    u_slice = slice_gpx_points_for_unit(gpx, unit)
    plottable = unit["plottable_items"]

    # Gather framing coordinates: active unit track slice + plotted pin locations
    frame_pts: list[tuple[float, float]] = [(p["lon"], p["lat"]) for p in u_slice]
    frame_pts.extend((it["pin_lon"], it["pin_lat"]) for it in plottable)
    if not frame_pts:
        lat, lon, _ = unit["start_coords"]
        if lat is not None and lon is not None:
            frame_pts.append((lon, lat))
        elif pts:
            frame_pts.extend((p["lon"], p["lat"]) for p in pts)

    bounds = compute_framed_mercator_bounds(
        frame_pts,
        aspect_w_over_h=panel_w_px / panel_h_px,
        pad_frac=0.24,
        min_span_mi=mp.min_unit_span_mi,
    )

    use_dem_contours = (
        _preset_supports_usgs_contours(preset)
        and mp.contour_source == "3dep_dem"
        and mp.contour_mode != "off"
        and mp.contour_opacity > 0.0
    )
    dem_ft = (
        _fetch_cached_dem_grid(bounds, panel_w_px, panel_h_px, mp.tile_cache_dir, offline=offline)
        if use_dem_contours
        else None
    )

    basemap_img, had_tiles = fetch_basemap_image(
        preset,
        bounds,
        panel_w_px,
        panel_h_px,
        mp.tile_cache_dir,
        offline=offline,
        is_overview=False,
        contour_mode=mp.contour_mode,
        contour_color=mp.contour_color,
        contour_casing=mp.contour_casing,
        contour_casing_opacity=mp.contour_casing_opacity,
        contour_opacity=mp.contour_opacity,
        contour_max_density=mp.contour_max_density,
        skip_raster_contours=(dem_ft is not None),
    )
    xmin, xmax, ymin, ymax = bounds
    span_x = xmax - xmin
    span_y = ymax - ymin

    if had_tiles:
        ax_map.imshow(basemap_img, extent=(xmin, xmax, ymin, ymax), origin="upper", interpolation="bilinear", zorder=0)
    else:
        _draw_offline_grid_fallback(ax_map, bounds)

    contour_polylines = (
        _draw_dem_contours(ax_map, dem_ft, bounds, panel_w_px, panel_h_px, cfg, is_overview=False)
        if dem_ft is not None
        else []
    )

    is_breadcrumb = _is_breadcrumb_gpx(gpx)

    # 1. Muted full-day context track beneath the zoomed view
    context_pts_px: list[tuple[float, float]] = []
    if pts and not unit["is_offsite"]:
        tx, ty = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in pts))
        if is_breadcrumb:
            ax_map.plot(tx, ty, color="#0F172A", linewidth=3.4, alpha=0.55, linestyle=(0, (2.0, 3.5)), zorder=3)
            ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=1.6, alpha=0.70, linestyle=(0, (2.0, 3.5)), zorder=4)
        else:
            ax_map.plot(tx, ty, color="#0F172A", linewidth=4.6, alpha=0.70, solid_capstyle="round", zorder=3)
            ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=2.0, alpha=0.80, linestyle="--", zorder=4)
        context_pts_px = [
            ((mx0 - xmin) / span_x * panel_w_px, (ymax - my0) / span_y * panel_h_px)
            for mx0, my0 in zip(tx, ty)
            if xmin <= mx0 <= xmax and ymin <= my0 <= ymax
        ]

    # 2. Highlighted active story-unit track segment + prominent Start/Stop dots
    start_px: tuple[float, float] | None = None
    end_px: tuple[float, float] | None = None
    track_pts_px: list[tuple[float, float]] = []

    if len(u_slice) >= 2:
        ux, uy = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in u_slice))
        if is_breadcrumb:
            ax_map.plot(ux, uy, color="#0F172A", linewidth=5.4, alpha=0.82, linestyle=(0, (5.5, 3.5)), zorder=6)
            ax_map.plot(ux, uy, color=mp.track_highlight_color, linewidth=3.0, alpha=0.96, linestyle=(0, (5.5, 3.5)), zorder=7)
        else:
            ax_map.plot(ux, uy, color="#0F172A", linewidth=7.2, alpha=0.90, solid_capstyle="round", zorder=6)
            ax_map.plot(ux, uy, color=mp.track_highlight_color, linewidth=4.0, alpha=0.98, solid_capstyle="round", zorder=7)
        # Prominent Start/Stop markers sitting cleanly on the track ends above the camera wedges
        ax_map.scatter([ux[0]], [uy[0]], s=96, facecolor=START_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
        ax_map.scatter([ux[-1]], [uy[-1]], s=96, facecolor=END_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
        start_px = ((ux[0] - xmin) / span_x * panel_w_px, (ymax - uy[0]) / span_y * panel_h_px)
        end_px = ((ux[-1] - xmin) / span_x * panel_w_px, (ymax - uy[-1]) / span_y * panel_h_px)
        track_pts_px = [
            ((mx0 - xmin) / span_x * panel_w_px, (ymax - my0) / span_y * panel_h_px)
            for mx0, my0 in zip(ux, uy)
        ]
    elif unit["is_stationary"] and not unit["is_offsite"]:
        lat, lon, _ = unit["start_coords"]
        if lat is not None and lon is not None:
            cx, cy = lonlat_to_mercator(lon, lat)
            ax_map.scatter([cx], [cy], s=180, facecolor="none", edgecolor=CAMP_PIN_HEX, linewidth=2.6, zorder=8)
        track_pts_px = context_pts_px

    # 3. Screen-space clustered photo/video pins + angularly merged camera-facing FOV wedges
    clusters = cluster_pins_screen_space(plottable, bounds, panel_w_px, panel_h_px, mp.pin_cluster_px)
    cluster_wedges = [merge_cluster_wedges(cl.bearings) for cl in clusters]
    badge_placements = _place_unit_pin_badges(
        clusters=clusters,
        cluster_wedges=cluster_wedges,
        bounds=bounds,
        panel_w_px=panel_w_px,
        panel_h_px=panel_h_px,
        start_px=start_px,
        end_px=end_px,
        track_pts_px=track_pts_px,
    )

    mpp_x = span_x / panel_w_px
    wedge_radius_m = 46.0 * mpp_x
    halo_radius_m = 34.0 * mpp_x
    total_wedges = 0

    for cl, (wedges, is_halo), (bx, by, displaced, on_endpoint) in zip(clusters, cluster_wedges, badge_placements):
        # Camera view wedges stay strictly anchored at the true GPS point (cl.mx, cl.my)
        if is_halo:
            total_wedges += 1
            ax_map.add_patch(
                Circle(
                    (cl.mx, cl.my),
                    radius=halo_radius_m,
                    facecolor=mp.wedge_color,
                    edgecolor="#0F172A",
                    alpha=0.32,
                    linewidth=1.1,
                    linestyle="--",
                    zorder=13,
                )
            )
        else:
            for center_deg, sweep_deg in wedges:
                total_wedges += 1
                math_center = (90.0 - center_deg) % 360.0
                hw = sweep_deg / 2.0
                ax_map.add_patch(
                    Wedge(
                        (cl.mx, cl.my),
                        r=wedge_radius_m,
                        theta1=math_center - hw,
                        theta2=math_center + hw,
                        facecolor=mp.wedge_color,
                        edgecolor="#0F172A",
                        alpha=0.44,
                        linewidth=1.1,
                        zorder=13,
                    )
                )
                if sweep_deg <= 75.0:
                    rad_ang = math.radians(math_center)
                    tip_x = cl.mx + math.cos(rad_ang) * wedge_radius_m * 0.96
                    tip_y = cl.my + math.sin(rad_ang) * wedge_radius_m * 0.96
                    ax_map.plot(
                        [cl.mx, tip_x],
                        [cl.my, tip_y],
                        color="#FEF08A",
                        linewidth=1.5,
                        alpha=0.92,
                        zorder=14,
                    )

        # Draw crisp dark-cased white leader line & on-track anchor dot for every displaced badge
        pin_fill = mp.pin_video_color if cl.has_video else mp.pin_photo_color
        if displaced:
            ax_map.plot([cl.mx, bx], [cl.my, by], color="#0F172A", linewidth=2.6, alpha=0.85, zorder=17)
            ax_map.plot([cl.mx, bx], [cl.my, by], color="#FFFFFF", linewidth=1.2, alpha=0.95, zorder=18)
            if not on_endpoint:
                ax_map.scatter([cl.mx], [cl.my], s=54, facecolor=pin_fill, edgecolor="#FFFFFF", linewidth=1.4, zorder=19)

        # Draw compact numbered badge at its collision-free position (bx, by)
        lbl = cl.label
        is_single = len(cl.indices) == 1 and len(lbl) <= 2
        box_style = "circle,pad=0.28" if is_single else "round,pad=0.26,rounding_size=0.45"
        ax_map.text(
            bx,
            by,
            lbl,
            color="#FFFFFF",
            fontsize=8.2 if len(lbl) <= 4 else 7.4,
            fontweight="bold",
            ha="center",
            va="center",
            bbox={"boxstyle": box_style, "facecolor": pin_fill, "edgecolor": "#FFFFFF", "linewidth": 1.4},
            zorder=20,
        )

    gnis_feats = fetch_gnis_features(bounds, mp.tile_cache_dir, offline=offline) if mp.show_gnis_features else []
    unit_avoid: list[tuple[float, float, float, float]] = []
    if start_px is not None:
        unit_avoid.append((start_px[0] - 15.0, start_px[1] - 15.0, start_px[0] + 15.0, start_px[1] + 15.0))
    if end_px is not None:
        unit_avoid.append((end_px[0] - 15.0, end_px[1] - 15.0, end_px[0] + 15.0, end_px[1] + 15.0))
    for cl, (bx, by, _disp, _on_ep) in zip(clusters, badge_placements):
        unit_avoid.append((cl.px - 12.0, cl.py - 12.0, cl.px + 12.0, cl.py + 12.0))
        bpx = (bx - xmin) / span_x * panel_w_px
        bpy = (ymax - by) / span_y * panel_h_px
        lbl_i = cl.label
        hw_i, hh_i = _estimate_badge_half_size_px(lbl_i, len(cl.indices) == 1 and len(lbl_i) <= 2)
        unit_avoid.append((bpx - hw_i - 4.0, bpy - hh_i - 4.0, bpx + hw_i + 4.0, bpy + hh_i + 4.0))
    wpt_boxes = _draw_named_waypoints(
        ax_map,
        waypoints,
        bounds,
        panel_w_px=panel_w_px,
        panel_h_px=panel_h_px,
        gnis_features=gnis_feats,
        avoid_boxes_px=unit_avoid,
        max_labels=10,
    )
    if contour_polylines:
        _draw_dynamic_contour_labels(
            ax_map,
            contour_polylines,
            bounds,
            panel_w_px=panel_w_px,
            panel_h_px=panel_h_px,
            avoid_boxes_px=unit_avoid + wpt_boxes,
            track_pts_px=track_pts_px,
            cfg=cfg,
            is_overview=False,
        )
    _draw_scale_bar_and_north_arrow(ax_map, bounds, preset.attribution)

    ax_map.set_xlim(xmin, xmax)
    ax_map.set_ylim(ymin, ymax)
    ax_map.set_aspect("equal", adjustable="box")
    ax_map.set_xticks([])
    ax_map.set_yticks([])
    for spine in ax_map.spines.values():
        spine.set_color(BORDER_HEX)
        spine.set_linewidth(1.0)

    # Top Header Banner
    title_text = f"{unit['unit_id']} — {unit['title']}" if unit["title"] else f"{unit['unit_id']} — {gpx['route_title']}"
    if len(title_text) > 84:
        title_text = title_text[:81] + "..."

    mile_str = (
        f"{unit['mile_start']:.2f}–{unit['mile_end']:.2f} mi"
        if unit["mile_span"] >= 0.01
        else f"{unit['mile_start']:.2f} mi ({unit['phase_str']})"
    )
    if unit["is_offsite"]:
        mile_str = f"Off-site (~{unit['max_offsite_mi']:.1f} mi from track)"

    ele_str = ""
    if unit["ele_start"] is not None and unit["ele_end"] is not None:
        if abs(unit["ele_end"] - unit["ele_start"]) >= 15:
            ele_str = f"  |  {unit['ele_start']:,.0f} → {unit['ele_end']:,.0f} ft"
        else:
            ele_str = f"  |  {unit['ele_start']:,.0f} ft"
        if unit["net_ele_end"] is not None:
            ele_str += f" (net {unit['net_ele_end']:+,.0f} ft)"

    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    fig.text(0.04, 0.968, title_text, color=TEXT_PRIMARY_HEX, fontsize=14.0, fontweight="bold", ha="left", va="top")
    fig.text(
        0.04,
        0.924,
        f"{day_plan['date_str']}  |  {unit['time_start']:%H:%M}–{unit['time_end']:%H:%M} {tz_lbl} ({unit['duration_str']})  |  "
        f"{unit['kept_count']} items  |  Mile {mile_str}{ele_str}",
        color=TEXT_MUTED_HEX,
        fontsize=9.2,
        ha="left",
        va="top",
    )

    # Dedicated color-coded legend row cleanly below the subtitle (never overlaps telemetry)
    unit_handles: list[Any] = []
    if len(u_slice) >= 2:
        if is_breadcrumb:
            unit_handles.append(Line2D([0], [0], color=mp.track_highlight_color, linewidth=2.6, linestyle=(0, (5.0, 3.0)), label="Photo Path (Breadcrumb)"))
        else:
            unit_handles.append(Line2D([0], [0], color=mp.track_highlight_color, linewidth=3.2, label="Unit Track"))
        unit_handles.append(Line2D([0], [0], marker="o", color="none", markerfacecolor=START_PIN_HEX, markeredgecolor="#FFFFFF", markeredgewidth=1.2, markersize=7.5, label="Unit Start"))
        unit_handles.append(Line2D([0], [0], marker="o", color="none", markerfacecolor=END_PIN_HEX, markeredgecolor="#FFFFFF", markeredgewidth=1.2, markersize=7.5, label="Unit Stop"))
    unit_handles.append(
        Line2D([0], [0], marker="o", color="none", markerfacecolor=mp.pin_photo_color, markeredgecolor="#FFFFFF", markeredgewidth=1.1, markersize=7.5, label="Photo Pin")
    )
    if any(cl.has_video for cl in clusters):
        unit_handles.append(
            Line2D([0], [0], marker="o", color="none", markerfacecolor=mp.pin_video_color, markeredgecolor="#FFFFFF", markeredgewidth=1.1, markersize=7.5, label="Incl. Video")
        )
    if total_wedges > 0:
        unit_handles.append(
            Patch(facecolor=mp.wedge_color, edgecolor="#0F172A", alpha=0.80, linewidth=0.9, label="Camera View")
        )
    fig.legend(
        handles=unit_handles,
        loc="center left",
        bbox_to_anchor=(0.036, 0.874),
        ncol=len(unit_handles),
        frameon=False,
        fontsize=8.3,
        labelcolor="#CBD5E1",
        handletextpad=0.45,
        columnspacing=1.4,
        borderaxespad=0.0,
    )

    if ax_ele is not None:
        _draw_elevation_panel(ax_ele, gpx, cfg, highlight_unit=unit)

    _save_figure_jpeg(fig, out_path, mp.dpi, mp.jpeg_quality)
    plt.close(fig)
    return len(clusters), total_wedges


# =============================================================================
# Annotated GPX Exporter (for onX Backcountry)
# =============================================================================

def _build_gpx_objects_for_day(
    day_plan: dict,
    prepared_units: list[dict],
    cfg: CairnConfig,
) -> tuple[list[gpxpy.gpx.GPXTrack], list[gpxpy.gpx.GPXWaypoint]]:
    """Construct GPX 1.1 tracks and waypoints for one trip day."""
    gpx_data = day_plan["gpx"]
    ag = cfg.annotated_gpx
    tz_lbl = cfg.trip.tz_label

    tracks: list[gpxpy.gpx.GPXTrack] = []
    waypoints: list[gpxpy.gpx.GPXWaypoint] = []

    # 1. Full-day unaltered context track
    if ag.include_full_day_track and gpx_data["points"]:
        full_trk = gpxpy.gpx.GPXTrack(
            name=f"Day {day_plan['day_num']:02d} Full Track — {gpx_data['route_title']}",
            description=(
                f"{day_plan['date_str']} | {gpx_data['total_mi']:.2f} mi | "
                f"+{gpx_data['total_gain_ft']:,.0f}/-{gpx_data['total_loss_ft']:,.0f} ft"
            ),
        )
        seg = gpxpy.gpx.GPXTrackSegment()
        for p in gpx_data["points"]:
            ele_m = (p["ele_ft"] / 3.28084) if p["ele_ft"] is not None else None
            seg.points.append(
                gpxpy.gpx.GPXTrackPoint(
                    latitude=p["lat"],
                    longitude=p["lon"],
                    elevation=round(ele_m, 2) if ele_m is not None else None,
                    time=p["time_utc"],
                )
            )
        full_trk.segments.append(seg)
        tracks.append(full_trk)

    # 2. Per-unit sliced tracks & Start/End (or Camp) waypoints
    for u in prepared_units:
        title_suffix = f" — {u['title']}" if u["title"] else ""
        mile_tag = (
            f"mi {u['mile_start']:.2f}–{u['mile_end']:.2f}"
            if u["mile_span"] >= 0.01
            else f"mi {u['mile_start']:.2f}"
        )
        time_tag = f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} {tz_lbl}"

        # Per-unit selectable <trk> for active trail units
        if ag.include_unit_tracks and (not u["is_stationary"]) and (not u["is_offsite"]):
            u_slice = slice_gpx_points_for_unit(gpx_data, u)
            if len(u_slice) >= 2:
                u_trk = gpxpy.gpx.GPXTrack(
                    name=f"{u['unit_id']}{title_suffix} ({mile_tag})",
                    description=f"{day_plan['date_str']} | {time_tag} | {u['kept_count']} items | {mile_tag}",
                )
                u_seg = gpxpy.gpx.GPXTrackSegment()
                for p in u_slice:
                    ele_m = (p["ele_ft"] / 3.28084) if p["ele_ft"] is not None else None
                    u_seg.points.append(
                        gpxpy.gpx.GPXTrackPoint(
                            latitude=p["lat"],
                            longitude=p["lon"],
                            elevation=round(ele_m, 2) if ele_m is not None else None,
                            time=p["time_utc"],
                        )
                    )
                u_trk.segments.append(u_seg)
                tracks.append(u_trk)

        # Boundary <wpt> markers
        if ag.include_unit_waypoints:
            if u["is_offsite"]:
                coords = [(it["pin_lat"], it["pin_lon"]) for it in u["plottable_items"]]
                if coords:
                    lat = sum(c[0] for c in coords) / len(coords)
                    lon = sum(c[1] for c in coords) / len(coords)
                    waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=lat,
                            longitude=lon,
                            name=f"{u['unit_id']} Off-Site",
                            description=f"{u['unit_id']}{title_suffix} | {time_tag} | {u['kept_count']} items",
                        )
                    )
            elif u["is_stationary"]:
                lat, lon, _ = u["start_coords"]
                if lat is not None and lon is not None:
                    ele_m = (u["ele_start"] / 3.28084) if u["ele_start"] is not None else None
                    waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=lat,
                            longitude=lon,
                            elevation=round(ele_m, 2) if ele_m is not None else None,
                            name=f"{u['unit_id']} Camp",
                            description=f"{u['unit_id']}{title_suffix} | {u['phase_str']} | {time_tag} | {mile_tag}",
                        )
                    )
            else:
                s_lat, s_lon, _ = u["start_coords"]
                e_lat, e_lon, _ = u["end_coords"]
                if s_lat is not None and s_lon is not None:
                    s_ele_m = (u["ele_start"] / 3.28084) if u["ele_start"] is not None else None
                    waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=s_lat,
                            longitude=s_lon,
                            elevation=round(s_ele_m, 2) if s_ele_m is not None else None,
                            name=f"{u['unit_id']} Start",
                            description=f"{u['unit_id']} Start{title_suffix} | {u['time_start']:%H:%M} {tz_lbl} | mi {u['mile_start']:.2f}",
                        )
                    )
                if e_lat is not None and e_lon is not None:
                    e_ele_m = (u["ele_end"] / 3.28084) if u["ele_end"] is not None else None
                    waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=e_lat,
                            longitude=e_lon,
                            elevation=round(e_ele_m, 2) if e_ele_m is not None else None,
                            name=f"{u['unit_id']} End",
                            description=f"{u['unit_id']} End{title_suffix} | {u['time_end']:%H:%M} {tz_lbl} | mi {u['mile_end']:.2f}",
                        )
                    )

    return tracks, waypoints


def write_annotated_gpx_file(
    tracks: list[gpxpy.gpx.GPXTrack],
    waypoints: list[gpxpy.gpx.GPXWaypoint],
    out_path: Path,
    name: str,
) -> Path:
    """Serialize tracks and waypoints into a clean GPX 1.1 XML file."""
    gpx = gpxpy.gpx.GPX()
    gpx.creator = "cairn-log export_maps.py"
    gpx.name = name
    gpx.tracks.extend(tracks)
    gpx.waypoints.extend(waypoints)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(gpx.to_xml(version="1.1"), encoding="utf-8")
    return out_path


def archive_source_gpx(source_gpx_path: Path, out_dir: Path) -> Path:
    """Copy a day's original source ``.gpx`` track into ``output/<date>/_maps/``.

    Preserves original filename and file timestamps via ``shutil.copy2`` while
    guarding against copying a file onto itself. Never modifies the source file
    in ``data/gpx/``.
    """
    dest_path = out_dir / source_gpx_path.name
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if source_gpx_path.resolve() != dest_path.resolve():
        shutil.copy2(source_gpx_path, dest_path)
    return dest_path


# =============================================================================
# CLI & Orchestration Entry Point
# =============================================================================

def parse_args() -> argparse.Namespace:
    """Parse CLI options for target selection, basemap presets, and GPX exports."""
    parser = argparse.ArgumentParser(
        description=(
            "Render full-day overview maps, zoomed story-unit topo/hybrid maps "
            "(with clustered photo pins & 3-tier camera view wedges), and optional "
            "onX Backcountry annotated GPX files."
        )
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"Path to YAML configuration file (default: {DEFAULT_CONFIG_PATH}).",
    )
    parser.add_argument(
        "--day",
        nargs="+",
        help="Day number(s) (e.g., 1 2) or ISO date(s) (e.g., 2026-11-22) to export.",
    )
    parser.add_argument(
        "--unit",
        nargs="+",
        help="Specific story-unit ID(s) to render (e.g., Day01_01 Day01_03).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Export all discovered trip days.",
    )
    parser.add_argument(
        "--basemap",
        type=str,
        default=None,
        help=f"Override maps.basemap ({', '.join(BASEMAP_PRESETS.keys())}).",
    )
    parser.add_argument(
        "--contours",
        choices=("auto", "index", "full", "off"),
        default=None,
        help="Override maps.contour_mode for USGS.Hybrid (auto, index, full, off).",
    )
    parser.add_argument(
        "--contour-color",
        type=str,
        default=None,
        help="Override maps.contour_color (e.g., '#BAE6FD', '#F1F5F9', or 'original').",
    )
    parser.add_argument(
        "--contour-source",
        choices=("3dep_dem", "usgs_raster"),
        default=None,
        help="Override maps.contour_source (3dep_dem vector contours + dynamic labels, or usgs_raster).",
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--gpx-only",
        action="store_true",
        help="Export annotated GPX files only (skip rendering map JPEGs and tile downloads).",
    )
    mode_group.add_argument(
        "--maps-only",
        action="store_true",
        help="Render map JPEGs only (skip annotated GPX even if enabled in config.yml).",
    )

    parser.add_argument(
        "--gpx",
        action="store_true",
        help="Also export per-day annotated GPX files for onX Backcountry.",
    )
    parser.add_argument(
        "--combine-gpx",
        action="store_true",
        help="Also export one combined output/trip_annotated.gpx across all selected days.",
    )
    parser.add_argument(
        "--no-overview",
        action="store_true",
        help="Skip rendering DayXX_overview_map.jpg.",
    )
    parser.add_argument(
        "--no-elevation",
        action="store_true",
        help="Omit the bottom elevation profile strip from map cards.",
    )
    parser.add_argument(
        "--no-directions",
        action="store_true",
        help="Disable Tier 2 caption-parsed camera directions (keep Tier 1 EXIF only).",
    )
    parser.add_argument(
        "--no-features",
        action="store_true",
        help="Disable USGS GNIS geographic feature name labels (keep data/waypoints.csv only).",
    )
    parser.add_argument(
        "--no-archive-gpx",
        action="store_true",
        help="Skip archiving each day's source .gpx file into output/<date>/_maps/.",
    )
    parser.add_argument(
        "--no-sync-output",
        action="store_true",
        help="Ignore existing output/<date>/DayXX_YY/ folders and use config/DP unit splits directly.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use cached tiles only (never attempt network tile/overlay downloads).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned map cards, pin clusters, and GPX exports without writing files.",
    )
    return parser.parse_args()


def main() -> int:
    """Entry point: load config, build trip plan, and export maps and/or annotated GPX."""
    args = parse_args()
    cfg = load_config(args.config)

    # Apply per-run CLI overrides onto effective runtime flags
    do_maps = not args.gpx_only
    do_gpx = False if args.maps_only else (args.gpx or args.gpx_only or args.combine_gpx or cfg.annotated_gpx.enabled)
    do_combine_gpx = False if args.maps_only else (args.combine_gpx or (do_gpx and cfg.annotated_gpx.combine_trip_file))
    do_overview = False if (args.no_overview or args.unit) else cfg.maps.include_day_overview
    do_archive_gpx = False if args.no_archive_gpx else cfg.maps.archive_source_gpx
    do_sync_output = False if args.no_sync_output else cfg.maps.sync_units_from_output

    if (
        args.no_elevation
        or args.no_directions
        or args.no_features
        or args.contours is not None
        or args.contour_color is not None
        or args.contour_source is not None
    ):
        # Build a lightweight copy of cfg.maps with CLI toggles applied
        from dataclasses import replace

        cfg = replace(
            cfg,
            maps=replace(
                cfg.maps,
                show_gnis_features=False if args.no_features else cfg.maps.show_gnis_features,
                contour_source=args.contour_source if args.contour_source is not None else cfg.maps.contour_source,
                contour_mode=args.contours if args.contours is not None else cfg.maps.contour_mode,
                contour_color=args.contour_color if args.contour_color is not None else cfg.maps.contour_color,
                include_elevation_profile=False if args.no_elevation else cfg.maps.include_elevation_profile,
                parse_caption_directions=False if args.no_directions else cfg.maps.parse_caption_directions,
            ),
        )

    preset = resolve_basemap_preset(args.basemap or cfg.maps.basemap)

    if do_maps and not args.dry_run:
        try:
            import matplotlib  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "Map card rendering requires matplotlib. Install it with:\n"
                "  pip install matplotlib\n"
                "(Tip: Run with --gpx-only or --dry-run anytime without matplotlib.)"
            ) from exc

    print("=" * 96)
    print(
        f"CAIRN-LOG :: ANNOTATED MAP & GPX EXPORTER  "
        f"(basemap={preset.name}, contours={cfg.maps.contour_mode}, maps={do_maps}, "
        f"gpx={do_gpx}, archive_gpx={do_archive_gpx}, dry_run={args.dry_run})"
    )
    print("=" * 96)

    day_plans, _ = build_trip_plan(cfg)

    # Load shared waypoints first so disk-synced unit summaries get nearest-waypoint data
    shared_waypoints = load_optional_waypoints(cfg.paths.waypoints_csv)
    for dp in day_plans:
        shared_waypoints.extend(dp["gpx"]["waypoints"])

    # Sync units from existing output/<date>/DayXX_YY/ folders BEFORE --unit filtering
    if do_sync_output:
        for dp in day_plans:
            planned_count = len(dp["units"])
            synced_units, used_disk, differed = sync_day_units_from_output_folders(
                dp, shared_waypoints, cfg
            )
            if used_disk:
                dp["planned_unit_count"] = planned_count
                dp["units"] = synced_units
                dp["synced_from_output"] = True
                dp["synced_differs_from_plan"] = differed

    # Resolve target days (--unit overrides day selection by locating matching days)
    want_units = {u.strip().lower() for u in (args.unit or [])}
    if want_units:
        targets = [
            dp for dp in day_plans
            if any(u["unit_id"].lower() in want_units for u in dp["units"])
        ]
    else:
        targets = select_target_days(day_plans, args.day, args.all, cfg)

    if not targets:
        print("No matching days or story units found.")
        return 1

    # Load descriptions (for polished titles + Tier 2 viewing directions)
    descriptions = load_descriptions_by_unit(cfg)

    combined_tracks: list[gpxpy.gpx.GPXTrack] = []
    combined_waypoints: list[gpxpy.gpx.GPXWaypoint] = []
    maps_written = 0
    gpx_written = 0
    source_gpx_archived = 0

    for dp in targets:
        day_num = dp["day_num"]
        date_str = dp["date_str"]
        maps_subdir = cfg.maps.output_subdir
        out_dir = (cfg.paths.output_dir / date_str / maps_subdir) if maps_subdir else (cfg.paths.output_dir / date_str)

        prepared_all = [
            prepare_unit_for_mapping(u, date_str, descriptions.get(u["unit_id"].lower()), cfg)
            for u in dp["units"]
        ]
        prepared_selected = (
            [u for u in prepared_all if u["unit_id"].lower() in want_units]
            if want_units
            else prepared_all
        )

        unit_src_note = ""
        if dp.get("synced_differs_from_plan"):
            plan_kind = "manual" if dp.get("split_source") == "manual" else "DP"
            unit_src_note = (
                f"; synced from output\\{date_str} "
                f"(planned: {dp['planned_unit_count']} {plan_kind})"
            )
        elif dp.get("split_source") == "manual":
            unit_src_note = "; manual splits"

        print(
            f"\nDAY {day_num:02d} ({date_str}) — {dp['gpx']['route_title']}\n"
            f"  Units      : {len(prepared_selected)} selected (of {len(prepared_all)}{unit_src_note})\n"
            f"  Output dir : {out_dir}"
        )

        # 1. Full-day overview map
        if do_maps and do_overview:
            ov_path = out_dir / f"Day{day_num:02d}_overview_map.jpg"
            if args.dry_run:
                print(f"  [DRY-RUN] overview -> {ov_path}")
            else:
                render_day_overview_map(
                    dp, prepared_all, shared_waypoints, preset, ov_path, cfg, offline=args.offline
                )
                maps_written += 1
                print(f"  [OK] Overview map -> {ov_path.name}")

        # 2. Zoomed per-unit map cards
        if do_maps:
            for u in prepared_selected:
                u_path = out_dir / f"{u['unit_id']}_map.jpg"
                n_pins = len(u["plottable_items"])
                n_dir = sum(1 for it in u["plottable_items"] if it["bearings"])
                if args.dry_run:
                    print(
                        f"  [DRY-RUN] {u['unit_id']} -> {u_path.name} "
                        f"({n_pins} pin items, {n_dir} w/ view direction"
                        f"{', stationary' if u['is_stationary'] else ''})"
                    )
                else:
                    n_cl, n_wg = render_unit_map(
                        dp, u, shared_waypoints, preset, u_path, cfg, offline=args.offline
                    )
                    maps_written += 1
                    print(
                        f"  [OK] {u['unit_id']} -> {u_path.name}  "
                        f"[{n_pins} items -> {n_cl} pin badge(s), {n_wg} view wedge(s)]"
                    )

        # 3. Per-day annotated GPX for onX Backcountry
        if do_gpx:
            day_trks, day_wpts = _build_gpx_objects_for_day(dp, prepared_selected, cfg)
            combined_tracks.extend(day_trks)
            combined_waypoints.extend(day_wpts)
            gpx_path = out_dir / f"Day{day_num:02d}_{date_str}_annotated.gpx"
            if args.dry_run:
                print(
                    f"  [DRY-RUN] annotated GPX -> {gpx_path.name} "
                    f"({len(day_trks)} tracks, {len(day_wpts)} waypoints)"
                )
            else:
                write_annotated_gpx_file(
                    day_trks, day_wpts, gpx_path, name=f"Day {day_num:02d} ({date_str}) — {dp['gpx']['route_title']}"
                )
                gpx_written += 1
                print(
                    f"  [OK] Annotated GPX -> {gpx_path.name}  "
                    f"({len(day_trks)} tracks, {len(day_wpts)} waypoints)"
                )

        # 4. Archive original source GPX track into _maps/ (mirrors _review/ description sync)
        if do_archive_gpx:
            src_gpx_path: Path = dp["gpx"]["path"]
            archive_dest = out_dir / src_gpx_path.name
            if args.dry_run:
                print(f"  [DRY-RUN] archive source GPX -> {archive_dest.name}")
            else:
                archived = archive_source_gpx(src_gpx_path, out_dir)
                source_gpx_archived += 1
                print(f"  [OK] Archived source GPX -> {archived.name}")

    # 4. Optional combined multi-day master GPX
    if do_combine_gpx and (combined_tracks or combined_waypoints):
        master_path = cfg.paths.output_dir / "trip_annotated.gpx"
        if args.dry_run:
            print(
                f"\n[DRY-RUN] combined GPX -> {master_path} "
                f"({len(combined_tracks)} tracks, {len(combined_waypoints)} waypoints)"
            )
        else:
            write_annotated_gpx_file(
                combined_tracks, combined_waypoints, master_path, name="cairn-log Trip Annotated Tracks"
            )
            gpx_written += 1
            print(
                f"\n[OK] Combined trip GPX -> {master_path}  "
                f"({len(combined_tracks)} tracks, {len(combined_waypoints)} waypoints)"
            )

    print("\n" + "=" * 96)
    if args.dry_run:
        print("SUMMARY: Dry-run complete (zero files written).")
    else:
        archive_note = f", {source_gpx_archived} source GPX file(s) archived" if do_archive_gpx else ""
        print(
            f"SUMMARY: {maps_written} map card(s) rendered, "
            f"{gpx_written} annotated GPX file(s) written{archive_note}."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
