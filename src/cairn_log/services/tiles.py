"""
cairn-log :: Web Mercator Basemap Presets & Slippy-Tile Stitcher
================================================================

Defines static and interactive journal basemap tile presets, fetches and caches
XYZ / ArcGIS EPSG:3857 slippy tiles on disk, composites multi-layer imagery and
place labels via Pillow, and exports the canonical basemap catalog for the
interactive HTML trip journal.
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import math
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request

from PIL import Image, ImageFilter

from cairn_log.domain.constants import USER_AGENT, normalize_static_basemap
from cairn_log.domain.geo import MERCATOR_R_M, coords_in_us_3dep_bounds, mercator_to_lonlat

TILE_PX = 256
HALF_CIRCUMFERENCE_M = math.pi * MERCATOR_R_M


@dataclass(frozen=True)
class TileLayerDef:
    """Single XYZ or ArcGIS tile layer template within a basemap preset."""

    cache_key: str
    url_template: str
    max_native_zoom: int = 18
    opacity: float = 1.0
    is_contour_overlay: bool = False


@dataclass(frozen=True)
class BasemapPreset:
    """Named multi-layer cartographic basemap preset for static map cards."""

    name: str
    label: str
    attribution: str
    layers: tuple[TileLayerDef, ...]
    supports_usgs_contours: bool = False


USGS_IMAGERY_URL = (
    "https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}"
)
USGS_TOPO_URL = "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{z}/{y}/{x}"
USGS_MAX_NATIVE_ZOOM = 16
USGS_TOPO_LABEL = "USGS US Topo"
USGS_TOPO_ATTRIB = "Basemap: USGS The National Map (US Topo)"
USGS_IMAGERY_ATTRIB = "Basemap: USGS The National Map (Orthoimagery)"
USGS_IMAGERY_TOPO_ATTRIB = "Basemap: USGS The National Map (Orthoimagery & 3DEP)"

ESRI_WORLD_IMAGERY_URL = (
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
)
ESRI_PLACES_URL = (
    "https://services.arcgisonline.com/ArcGIS/rest/services/Reference/"
    "World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}"
)
ESRI_MAX_NATIVE_ZOOM = 18
ESRI_HYBRID_ATTRIB = "Basemap: Esri World Imagery & Places"
ESRI_TOPO_HYBRID_ATTRIB = "Basemap: Esri World Imagery + USGS 3DEP Contours & GNIS"

OPENTOPOMAP_JOURNAL_URL = "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png"
OPENTOPOMAP_STATIC_URL = OPENTOPOMAP_JOURNAL_URL.replace("{s}", "a")
OPENTOPOMAP_MAX_NATIVE_ZOOM = 17
OPENTOPOMAP_LABEL = "OpenTopoMap"
OPENTOPOMAP_ATTRIB = "Basemap: OpenTopoMap (CC-BY-SA) / OpenStreetMap"

OFFLINE_GRID_LABEL = "Offline Coordinate Grid"
OFFLINE_GRID_ATTRIB = "Offline Coordinate Graticule (WGS84)"

USGS_IMAGERY_LAYER = TileLayerDef(
    cache_key="usgs_imagery",
    url_template=USGS_IMAGERY_URL,
    max_native_zoom=USGS_MAX_NATIVE_ZOOM,
)
USGS_TOPO_LAYER = TileLayerDef(
    cache_key="usgs_topo",
    url_template=USGS_TOPO_URL,
    max_native_zoom=USGS_MAX_NATIVE_ZOOM,
)
ESRI_IMAGERY_LAYER = TileLayerDef(
    cache_key="esri_imagery",
    url_template=ESRI_WORLD_IMAGERY_URL,
    max_native_zoom=ESRI_MAX_NATIVE_ZOOM,
)
ESRI_PLACES_LAYER = TileLayerDef(
    cache_key="esri_places",
    url_template=ESRI_PLACES_URL,
    max_native_zoom=ESRI_MAX_NATIVE_ZOOM,
    opacity=0.92,
)
OPENTOPOMAP_LAYER = TileLayerDef(
    cache_key="opentopomap",
    url_template=OPENTOPOMAP_STATIC_URL,
    max_native_zoom=OPENTOPOMAP_MAX_NATIVE_ZOOM,
)

BASEMAP_PRESETS: dict[str, BasemapPreset] = {
    "esri_topo_hybrid": BasemapPreset(
        name="esri_topo_hybrid",
        label="Esri World Imagery + USGS 3DEP Contours & GNIS",
        attribution=ESRI_TOPO_HYBRID_ATTRIB,
        supports_usgs_contours=True,
        layers=(ESRI_IMAGERY_LAYER,),
    ),
    "usgs_imagery_topo": BasemapPreset(
        name="usgs_imagery_topo",
        label="USGS Orthoimagery + Topo Hybrid",
        attribution=USGS_IMAGERY_TOPO_ATTRIB,
        supports_usgs_contours=True,
        layers=(USGS_IMAGERY_LAYER, ESRI_PLACES_LAYER),
    ),
    "usgs_topo": BasemapPreset(
        name="usgs_topo",
        label=USGS_TOPO_LABEL,
        attribution=USGS_TOPO_ATTRIB,
        supports_usgs_contours=False,
        layers=(USGS_TOPO_LAYER,),
    ),
    "esri_hybrid": BasemapPreset(
        name="esri_hybrid",
        label="Esri World Imagery Hybrid",
        attribution=ESRI_HYBRID_ATTRIB,
        supports_usgs_contours=True,
        layers=(ESRI_IMAGERY_LAYER, ESRI_PLACES_LAYER),
    ),
    "opentopomap": BasemapPreset(
        name="opentopomap",
        label=OPENTOPOMAP_LABEL,
        attribution=OPENTOPOMAP_ATTRIB,
        supports_usgs_contours=False,
        layers=(OPENTOPOMAP_LAYER,),
    ),
    "offline_grid": BasemapPreset(
        name="offline_grid",
        label=OFFLINE_GRID_LABEL,
        attribution=OFFLINE_GRID_ATTRIB,
        supports_usgs_contours=False,
        layers=(),
    ),
}

USGS_RASTER_CONTOUR_LAYER = TileLayerDef(
    cache_key="usgs_contours_raster",
    url_template="https://carto.nationalmap.gov/arcgis/rest/services/contours/MapServer/tile/{z}/{y}/{x}",
    max_native_zoom=USGS_MAX_NATIVE_ZOOM,
    opacity=0.88,
    is_contour_overlay=True,
)


def export_journal_basemaps_dict() -> dict[str, dict[str, Any]]:
    """Export canonical 2D slippy-map basemap presets for ``window.CAIRN_TRIP.basemaps``."""
    return {
        "Esri.Hybrid": {
            "label": "Esri Topo/Satellite Hybrid",
            "layers": [
                {
                    "url": ESRI_IMAGERY_LAYER.url_template,
                    "maxNativeZoom": ESRI_IMAGERY_LAYER.max_native_zoom,
                    "attribution": ESRI_HYBRID_ATTRIB,
                },
                {
                    "url": ESRI_PLACES_LAYER.url_template,
                    "maxNativeZoom": ESRI_PLACES_LAYER.max_native_zoom,
                    "zIndex": 2,
                },
            ],
        },
        "USGS.USTopo": {
            "label": USGS_TOPO_LABEL,
            "layers": [
                {
                    "url": USGS_TOPO_LAYER.url_template,
                    "maxNativeZoom": USGS_TOPO_LAYER.max_native_zoom,
                    "attribution": USGS_TOPO_ATTRIB,
                }
            ],
        },
        "USGS.USImagery": {
            "label": "USGS Orthoimagery",
            "layers": [
                {
                    "url": USGS_IMAGERY_LAYER.url_template,
                    "maxNativeZoom": USGS_IMAGERY_LAYER.max_native_zoom,
                    "attribution": USGS_IMAGERY_ATTRIB,
                }
            ],
        },
        "OpenTopoMap": {
            "label": OPENTOPOMAP_LABEL,
            "layers": [
                {
                    "url": OPENTOPOMAP_JOURNAL_URL,
                    "maxNativeZoom": OPENTOPOMAP_LAYER.max_native_zoom,
                    "attribution": OPENTOPOMAP_ATTRIB,
                }
            ],
        },
        "Offline.Grid": {
            "label": OFFLINE_GRID_LABEL,
            "layers": [
                {
                    "isGrid": True,
                    "attribution": OFFLINE_GRID_ATTRIB,
                }
            ],
        },
    }


def resolve_basemap_preset(name: str) -> BasemapPreset:
    """Look up a ``BasemapPreset`` by canonical key or normalized alias (e.g. ``'opentopo'``, ``'offline_grid'``)."""
    key = normalize_static_basemap(name or "esri_topo_hybrid").lower()
    if key not in BASEMAP_PRESETS:
        avail = ", ".join(sorted(BASEMAP_PRESETS.keys()))
        raise ValueError(f"Unknown basemap preset {name!r}. Available presets: {avail}.")
    return BASEMAP_PRESETS[key]


def preset_supports_usgs_contours(preset: BasemapPreset) -> bool:
    """Return ``True`` if ``preset`` is an imagery layer suited for vector/raster contour overlay."""
    return preset.supports_usgs_contours


def _mercator_to_tile_xy(mx: float, my: float, zoom: int) -> tuple[float, float]:
    """Convert EPSG:3857 meters ``(mx, my)`` to fractional XYZ tile coordinates at ``zoom``."""
    n_tiles = 2**zoom
    tx = ((mx + HALF_CIRCUMFERENCE_M) / (2.0 * HALF_CIRCUMFERENCE_M)) * n_tiles
    ty = ((HALF_CIRCUMFERENCE_M - my) / (2.0 * HALF_CIRCUMFERENCE_M)) * n_tiles
    return tx, ty


def _choose_zoom(bounds: tuple[float, float, float, float], width_px: int, max_zoom: int) -> int:
    """Choose the sharpest XYZ zoom level matching ``width_px`` across ``bounds``."""
    xmin, xmax, _, _ = bounds
    target_mpp = max(0.2, (xmax - xmin) / max(1, width_px))
    ideal_z = math.log2((2.0 * HALF_CIRCUMFERENCE_M) / (TILE_PX * target_mpp))
    return max(3, min(max_zoom, int(round(ideal_z))))


def _fetch_single_tile(
    layer: TileLayerDef,
    z: int,
    x: int,
    y: int,
    cache_dir: Path,
    offline: bool,
) -> Image.Image | None:
    """Load one 256x256 tile from disk cache or download it via HTTPS."""
    n_tiles = 2**z
    if y < 0 or y >= n_tiles:
        return None
    wrapped_x = ((x % n_tiles) + n_tiles) % n_tiles
    ext = ".png" if layer.url_template.lower().endswith(".png") or layer.is_contour_overlay else ".img"
    tile_path = cache_dir / layer.cache_key / str(z) / str(wrapped_x) / f"{y}{ext}"

    if tile_path.is_file():
        try:
            with Image.open(tile_path) as im:
                return im.convert("RGBA")
        except OSError:
            pass

    if offline:
        return None

    url = layer.url_template.format(z=z, x=wrapped_x, y=y)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            raw = resp.read()
        with Image.open(io.BytesIO(raw)) as im:
            rgba = im.convert("RGBA")
        try:
            tile_path.parent.mkdir(parents=True, exist_ok=True)
            tile_path.write_bytes(raw)
        except OSError:
            pass
        return rgba
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def _hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
    """Convert a ``'#RRGGBB'`` hex color string to an ``(R, G, B)`` integer tuple."""
    h = hex_str.strip().lstrip("#")
    if len(h) == 6:
        try:
            return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        except ValueError:
            return (186, 230, 253)
    return (186, 230, 253)


def _style_raster_contour_overlay(
    overlay: Image.Image,
    contour_color: str,
    contour_casing: bool,
    contour_casing_opacity: float,
    contour_opacity: float,
    contour_max_density: float,
) -> Image.Image | None:
    """Recolor and dark-case USGS raster contour tiles, suppressing solid ink blobs on cliffs."""
    alpha = overlay.getchannel("A")
    hist = alpha.histogram()
    non_zero = sum(hist[16:])
    total_px = max(1, overlay.width * overlay.height)
    density = non_zero / total_px
    if density <= 0.0 or density > 0.85:
        return None
    atten = min(1.0, max(0.28, contour_max_density / density)) if density > contour_max_density else 1.0
    eff_opacity = contour_opacity * atten
    eff_case_opacity = contour_casing_opacity * atten

    if contour_color.strip().lower() == "original":
        r_ch, g_ch, b_ch, a_ch = overlay.split()
        scaled_a = a_ch.point(lambda a: int(round(a * eff_opacity)))
        return Image.merge("RGBA", (r_ch, g_ch, b_ch, scaled_a))

    fg_rgb = _hex_to_rgb(contour_color)
    fg_a = alpha.point(lambda a: int(round(a * eff_opacity)))
    fg_img = Image.new("RGBA", overlay.size, (*fg_rgb, 0))
    fg_img.putalpha(fg_a)

    if not contour_casing or eff_case_opacity <= 0.0:
        return fg_img

    dilated = alpha.filter(ImageFilter.MaxFilter(3))
    case_a = dilated.point(lambda a: int(round(a * eff_case_opacity)))
    cased = Image.new("RGBA", overlay.size, (15, 23, 42, 0))
    cased.putalpha(case_a)
    return Image.alpha_composite(cased, fg_img)


def _stitch_layer(
    layer: TileLayerDef,
    bounds: tuple[float, float, float, float],
    width_px: int,
    height_px: int,
    cache_dir: Path,
    offline: bool,
    *,
    require_complete: bool = False,
) -> tuple[Image.Image | None, int]:
    """Stitch and crop all tiles of ``layer`` covering ``bounds`` to ``(width_px, height_px)``."""
    xmin, xmax, ymin, ymax = bounds
    zoom = _choose_zoom(bounds, width_px, layer.max_native_zoom)
    tx0, ty0 = _mercator_to_tile_xy(xmin, ymax, zoom)
    tx1, ty1 = _mercator_to_tile_xy(xmax, ymin, zoom)

    ix0, iy0 = int(math.floor(tx0)), int(math.floor(ty0))
    ix1, iy1 = int(math.floor(tx1)), int(math.floor(ty1))
    cols = max(1, ix1 - ix0 + 1)
    rows = max(1, iy1 - iy0 + 1)
    if cols * rows > 144:
        return None, 0

    mosaic = Image.new("RGBA", (cols * TILE_PX, rows * TILE_PX), (0, 0, 0, 0))
    loaded = 0
    for ty in range(iy0, iy1 + 1):
        for tx in range(ix0, ix1 + 1):
            tile = _fetch_single_tile(layer, zoom, tx, ty, cache_dir, offline)
            if tile is not None:
                mosaic.paste(tile, ((tx - ix0) * TILE_PX, (ty - iy0) * TILE_PX))
                loaded += 1

    if loaded == 0 or (require_complete and loaded < cols * rows):
        return None, 0

    crop_box = (
        (tx0 - ix0) * TILE_PX,
        (ty0 - iy0) * TILE_PX,
        (tx1 - ix0) * TILE_PX,
        (ty1 - iy0) * TILE_PX,
    )
    cropped = mosaic.crop(crop_box).resize((width_px, height_px), Image.Resampling.LANCZOS)
    return cropped, loaded


def fetch_basemap_image(
    preset: BasemapPreset,
    bounds: tuple[float, float, float, float],
    width_px: int,
    height_px: int,
    cache_dir: Path,
    *,
    offline: bool = False,
    is_overview: bool = False,
    contour_mode: str = "auto",
    contour_color: str = "#BAE6FD",
    contour_casing: bool = True,
    contour_casing_opacity: float = 0.72,
    contour_opacity: float = 0.88,
    contour_max_density: float = 0.22,
    skip_raster_contours: bool = False,
) -> tuple[Image.Image, bool]:
    """Composite all tile layers of ``preset`` over ``bounds`` into an RGB Pillow image."""
    canvas = Image.new("RGBA", (width_px, height_px), (26, 32, 44, 255))
    if not preset.layers:
        return canvas.convert("RGB"), False
    total_loaded = 0

    layers_to_draw = list(preset.layers)
    xmin, xmax, ymin, ymax = bounds
    lon_c, lat_c = mercator_to_lonlat(0.5 * (xmin + xmax), 0.5 * (ymin + ymax))
    in_us = coords_in_us_3dep_bounds([(lat_c, lon_c)])
    want_raster_contours = (
        not skip_raster_contours
        and preset.supports_usgs_contours
        and in_us
        and contour_mode != "off"
        and contour_opacity > 0.0
        and not (is_overview and contour_mode == "index")
    )
    if want_raster_contours:
        layers_to_draw.append(USGS_RASTER_CONTOUR_LAYER)

    for idx, layer in enumerate(layers_to_draw):
        stitched, count = _stitch_layer(
            layer,
            bounds,
            width_px,
            height_px,
            cache_dir,
            offline,
            require_complete=(idx == 0 and not layer.is_contour_overlay),
        )
        if stitched is None or count == 0:
            if idx == 0:
                return canvas.convert("RGB"), False
            continue
        total_loaded += count
        if layer.is_contour_overlay:
            styled = _style_raster_contour_overlay(
                stitched,
                contour_color=contour_color,
                contour_casing=contour_casing,
                contour_casing_opacity=contour_casing_opacity,
                contour_opacity=contour_opacity,
                contour_max_density=contour_max_density,
            )
            if styled is not None:
                canvas = Image.alpha_composite(canvas, styled)
        else:
            if layer.opacity < 0.999:
                r_c, g_c, b_c, a_c = stitched.split()
                a_c = a_c.point(lambda a, op=layer.opacity: int(round(a * op)))
                stitched = Image.merge("RGBA", (r_c, g_c, b_c, a_c))
            canvas = Image.alpha_composite(canvas, stitched)

    return canvas.convert("RGB"), (total_loaded > 0)
