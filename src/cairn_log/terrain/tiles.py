"""
cairn-log :: Basemap Presets, Web Mercator Tile Stitcher & Raster Overlays
==========================================================================

Defines configurable 2D basemap presets (``Esri.TopoHybrid``, ``USGS.Hybrid``,
``USGS.USTopo``, ``USGS.USImagery``, ``Esri.Hybrid``, ``OpenTopoMap``),
fetches and caches 256x256 XYZ tiles and dynamic ArcGIS export overlays using
Pillow and Python's standard library, and stitches cropped high-resolution
basemap images for ``cairn maps``.
"""

from __future__ import annotations

import hashlib
import io
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageFilter

from cairn_log import USER_AGENT
from cairn_log.core.geo import (
    EARTH_MERCATOR_RADIUS_M,
    INITIAL_RES_M_PER_PX,
    M_PER_MI,
    mercator_to_lonlat,
)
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
                "using live composite preset 'USGS.Hybrid' (USGSImageryOnly + Contours + GNIS)."
            )
        return BASEMAP_PRESETS[canonical]
    valid = ", ".join(BASEMAP_PRESETS.keys())
    raise ValueError(f"Unknown basemap preset '{name}'. Available presets: {valid}")


def preset_supports_usgs_contours(preset: BasemapPreset) -> bool:
    """Return ``True`` if ``preset`` uses USGS contour overlays."""
    return any(slug == "usgs_contours" for slug, _ in preset.overlay_export_urls)


def download_bytes(url: str, timeout_sec: float = 15.0, retries: int = 2) -> bytes | None:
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

    while z > 1:
        tx0, ty0 = _lonlat_to_tile_xy(lon_min, lat_max, z)
        tx1, ty1 = _lonlat_to_tile_xy(lon_max, lat_min, z)
        if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) <= max_tiles:
            break
        z -= 1
    return z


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
        except (OSError, ValueError):
            pass

    if offline:
        return None

    raw = download_bytes(url_template.format(z=z, x=x, y=y))
    if not raw:
        return None

    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgba = im.convert("RGBA")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        rgba.save(cache_path, format="PNG")
        return rgba
    except (OSError, ValueError):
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
    """Download/cache and stitch all XYZ tiles covering ``bounds`` at ``zoom``."""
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
                mosaic.paste(tile_im, ((tx - tx0) * 256, (ty - ty0) * 256))

    left_x, _, _, top_y = _tile_xy_to_mercator_bounds(tx0, ty0, zoom)
    _, bot_y, right_x, _ = _tile_xy_to_mercator_bounds(tx1, ty1, zoom)
    return mosaic, (left_x, right_x, bot_y, top_y), loaded


def _measure_overlay_density(rgba_img: Image.Image, alpha_threshold: int = 24) -> float:
    """Return the fraction [0.0, 1.0] of pixels in ``rgba_img`` above ``alpha_threshold``."""
    alpha_hist = rgba_img.getchannel("A").histogram()
    total = sum(alpha_hist)
    return (sum(alpha_hist[alpha_threshold + 1 :]) / total) if total > 0 else 0.0


def _scale_rgba_alpha(rgba_img: Image.Image, opacity: float) -> Image.Image:
    """Return a copy of ``rgba_img`` with its alpha channel scaled by ``opacity``."""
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


def compute_density_aware_contour_opacity(base_opacity: float, density: float) -> float:
    """Adjust contour opacity smoothly from actual ink density."""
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
    """Recolor USGS brown contour ink, convert white label halos to charcoal, and add dark casing."""
    import numpy as np

    arr = np.asarray(rgba_img.convert("RGBA"), dtype=np.float32)
    r, g, b, a = arr[..., 0], arr[..., 1], arr[..., 2], arr[..., 3]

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
    """Fetch a pixel-aligned transparent PNG32 overlay from an ArcGIS MapServer."""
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
        except (OSError, ValueError):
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

    raw = download_bytes(f"{export_url}?{urllib.parse.urlencode(param_dict)}", timeout_sec=20.0, retries=2)
    if not raw:
        return None

    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgba = im.convert("RGBA")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        rgba.save(cache_path, format="PNG")
        return rgba
    except (OSError, ValueError):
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
    """Fetch, composite, and crop a basemap image exactly aligned to ``bounds``."""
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
    ground_width_mi = ((xmax - xmin) * max(0.2, math.cos(math.radians(mid_lat)))) / M_PER_MI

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
                    eff_opacity = compute_density_aware_contour_opacity(contour_opacity, density)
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
