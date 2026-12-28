"""
cairn-log :: USGS 3DEP 10 m Digital Elevation Model Fetcher & Sampler
=====================================================================

Downloads and caches float32 GeoTIFF elevation rasters from the USGS 3D
Elevation Program (3DEP) ImageServer without GDAL, applies separable Gaussian
smoothing for clean contour generation, and evaluates sub-pixel bilinear
elevations for track synthesis. Zero Matplotlib dependencies live here.
"""

from __future__ import annotations

import hashlib
import io
import math
from pathlib import Path
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

from cairn_log.domain.constants import DEM_CACHE_SUBDIR, USER_AGENT
from cairn_log.domain.geo import (
    FT_PER_M,
    coords_in_us_3dep_bounds,
    lonlat_to_mercator,
    mercator_to_lonlat,
)

USGS_3DEP_EXPORT_URL = (
    "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer/exportImage"
)
TIFF_MAGIC_HEADERS: tuple[bytes, ...] = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")


def _decode_dem_tiff_meters(raw_bytes: bytes) -> Any | None:
    """Decode ``raw_bytes`` as a 2D float64 elevation raster in meters, or ``None`` if invalid."""
    import numpy as np

    if len(raw_bytes) < 16 or raw_bytes[:4] not in TIFF_MAGIC_HEADERS:
        return None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            arr_m = np.asarray(im, dtype=np.float64)
    except (OSError, ValueError, TypeError):
        return None
    if arr_m.ndim != 2 or arr_m.size < 16:
        return None
    return arr_m


def _gaussian_smooth_2d(arr: Any, sigma: float = 1.15) -> Any:
    """Apply separable 1D Gaussian convolution with edge-replicated padding via NumPy."""
    import numpy as np

    if sigma <= 0.0:
        return arr
    radius = max(1, int(round(sigma * 2.5)))
    offsets = np.arange(-radius, radius + 1, dtype=np.float64)
    kernel = np.exp(-0.5 * (offsets / sigma) ** 2)
    kernel /= kernel.sum()

    padded_x = np.pad(arr, ((0, 0), (radius, radius)), mode="edge")
    smooth_x = sum(kernel[i] * padded_x[:, i : i + arr.shape[1]] for i in range(len(kernel)))
    padded_y = np.pad(smooth_x, ((radius, radius), (0, 0)), mode="edge")
    smooth_xy = sum(kernel[i] * padded_y[i : i + arr.shape[0], :] for i in range(len(kernel)))
    return smooth_xy


def fetch_cached_dem_grid(
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    cache_dir: Path,
    *,
    offline: bool = False,
    max_dim: int = 560,
) -> Any | None:
    """Fetch and cache a smoothed float64 elevation grid in **feet** covering EPSG:3857 ``bounds``."""
    try:
        import numpy as np
    except ImportError:
        return None

    xmin, xmax, ymin, ymax = bounds
    lon0, lat0 = mercator_to_lonlat(xmin, ymin)
    lon1, lat1 = mercator_to_lonlat(xmax, ymax)
    if not coords_in_us_3dep_bounds([(lat0, lon0), (lat1, lon1)]):
        return None

    scale = min(1.0, max_dim / float(max(panel_w_px, panel_h_px, 1)))
    req_w = max(64, int(round(panel_w_px * scale)))
    req_h = max(64, int(round(panel_h_px * scale)))

    cache_key = f"3dep_v1|{xmin:.1f},{ymin:.1f},{xmax:.1f},{ymax:.1f}|{req_w}x{req_h}"
    digest = hashlib.sha1(cache_key.encode("utf-8")).hexdigest()[:20]
    tif_path = cache_dir / DEM_CACHE_SUBDIR / f"{digest}.tif"

    arr_m: Any | None = None
    if tif_path.is_file():
        try:
            arr_m = _decode_dem_tiff_meters(tif_path.read_bytes())
        except OSError:
            arr_m = None
        if arr_m is None:
            try:
                tif_path.unlink()
            except OSError:
                pass

    if arr_m is None and not offline:
        query = urllib.parse.urlencode(
            {
                "bbox": f"{xmin:.3f},{ymin:.3f},{xmax:.3f},{ymax:.3f}",
                "bboxSR": "3857",
                "imageSR": "3857",
                "size": f"{req_w},{req_h}",
                "format": "tiff",
                "pixelType": "F32",
                "noDataInterpretation": "esriNoDataMatchAny",
                "interpolation": "RSP_BilinearInterpolation",
                "f": "image",
            }
        )
        url = f"{USGS_3DEP_EXPORT_URL}?{query}"
        for attempt in range(2):
            if attempt > 0:
                time.sleep(0.35)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=22.0) as resp:
                    data = resp.read()
            except (urllib.error.URLError, TimeoutError, OSError):
                continue
            decoded = _decode_dem_tiff_meters(data)
            if decoded is not None:
                arr_m = decoded
                try:
                    tif_path.parent.mkdir(parents=True, exist_ok=True)
                    tif_path.write_bytes(data)
                except OSError:
                    pass
                break

    if arr_m is None:
        return None

    valid_mask = np.isfinite(arr_m) & (arr_m > -500.0) & (arr_m < 9000.0)
    if valid_mask.sum() < arr_m.size * 0.5:
        return None
    if valid_mask.all():
        smoothed_m = _gaussian_smooth_2d(arr_m, sigma=1.1)
        return smoothed_m * FT_PER_M

    weights = valid_mask.astype(np.float64)
    weighted_sum = _gaussian_smooth_2d(np.where(valid_mask, arr_m, 0.0), sigma=1.1)
    weight_norm = _gaussian_smooth_2d(weights, sigma=1.1)
    smoothed_m = weighted_sum / np.maximum(1e-6, weight_norm)
    return np.ma.masked_array(smoothed_m * FT_PER_M, mask=~valid_mask)


def bilinear_sample_dem_m(
    dem_ft: Any,
    bounds: tuple[float, float, float, float],
    lat: float,
    lon: float,
) -> float | None:
    """Sample ``dem_ft`` bilinearly at ``(lat, lon)`` and return elevation in **meters** (or ``None`` over NoData)."""
    xmin, xmax, ymin, ymax = bounds
    mx, my = lonlat_to_mercator(lon, lat)
    if not (xmin <= mx <= xmax and ymin <= my <= ymax):
        return None

    rows, cols = dem_ft.shape
    if rows < 2 or cols < 2:
        return None

    fx = ((mx - xmin) / max(1e-6, xmax - xmin)) * (cols - 1)
    fy = ((ymax - my) / max(1e-6, ymax - ymin)) * (rows - 1)
    c0 = max(0, min(cols - 2, int(fx)))
    r0 = max(0, min(rows - 2, int(fy)))
    dx = max(0.0, min(1.0, fx - c0))
    dy = max(0.0, min(1.0, fy - r0))

    mask_arr = getattr(dem_ft, "mask", None)
    if mask_arr is not None and mask_arr is not False:
        if (
            bool(mask_arr[r0, c0])
            or bool(mask_arr[r0, c0 + 1])
            or bool(mask_arr[r0 + 1, c0])
            or bool(mask_arr[r0 + 1, c0 + 1])
        ):
            return None

    v00 = float(dem_ft[r0, c0])
    v10 = float(dem_ft[r0, c0 + 1])
    v01 = float(dem_ft[r0 + 1, c0])
    v11 = float(dem_ft[r0 + 1, c0 + 1])
    min_valid_ft = -500.0 * FT_PER_M
    max_valid_ft = 9000.0 * FT_PER_M
    if not all(math.isfinite(v) and min_valid_ft < v < max_valid_ft for v in (v00, v10, v01, v11)):
        return None
    ele_ft = (1.0 - dy) * ((1.0 - dx) * v00 + dx * v10) + dy * ((1.0 - dx) * v01 + dx * v11)
    return ele_ft / FT_PER_M
