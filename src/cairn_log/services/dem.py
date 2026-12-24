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
from pathlib import Path
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

from cairn_log import USER_AGENT
from cairn_log.domain.geo import FT_PER_M, lonlat_to_mercator, mercator_to_lonlat

USGS_3DEP_EXPORT_URL = (
    "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer/exportImage"
)


def coords_in_us_3dep_bounds(latlon_pts: list[tuple[float, float]]) -> bool:
    """Return ``True`` if all ``(lat, lon)`` coordinates fall inside USGS 3DEP coverage."""
    if not latlon_pts:
        return False
    for lat, lon in latlon_pts:
        in_conus_ak = (24.0 <= lat <= 72.0) and (-170.0 <= lon <= -65.0)
        in_hi = (18.5 <= lat <= 22.5) and (-161.0 <= lon <= -154.0)
        in_pr_vi = (17.5 <= lat <= 18.7) and (-68.0 <= lon <= -64.5)
        if not (in_conus_ak or in_hi or in_pr_vi):
            return False
    return True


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
    tif_path = cache_dir / "3dep_dem" / f"{digest}.tif"

    raw_bytes: bytes | None = None
    if tif_path.is_file():
        try:
            raw_bytes = tif_path.read_bytes()
        except OSError:
            raw_bytes = None

    if raw_bytes is None and not offline:
        query = urllib.parse.urlencode(
            {
                "bbox": f"{xmin:.3f},{ymin:.3f},{xmax:.3f},{ymax:.3f}",
                "bboxSR": "3857",
                "imageSR": "3857",
                "size": f"{req_w},{req_h}",
                "format": "tiff",
                "pixelType": "F32",
                "noDataInterpretation": "esriNoDataMatchAny",
                "interpolation": "+RSP_BilinearInterpolation",
                "f": "image",
            }
        )
        req = urllib.request.Request(f"{USGS_3DEP_EXPORT_URL}?{query}", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=22.0) as resp:
                data = resp.read()
            if len(data) > 256:
                raw_bytes = data
                try:
                    tif_path.parent.mkdir(parents=True, exist_ok=True)
                    tif_path.write_bytes(data)
                except OSError:
                    pass
        except (urllib.error.URLError, TimeoutError, OSError):
            raw_bytes = None

    if raw_bytes is None:
        return None

    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            arr_m = np.asarray(im, dtype=np.float64)
    except (OSError, ValueError):
        return None

    if arr_m.ndim != 2 or arr_m.size < 16:
        return None

    valid_mask = np.isfinite(arr_m) & (arr_m > -500.0) & (arr_m < 9000.0)
    if valid_mask.sum() < arr_m.size * 0.5:
        return None
    if not valid_mask.all():
        med_val = float(np.median(arr_m[valid_mask]))
        arr_m = np.where(valid_mask, arr_m, med_val)

    smoothed_m = _gaussian_smooth_2d(arr_m, sigma=1.1)
    return smoothed_m * FT_PER_M


def bilinear_sample_dem_ft(
    dem_ft: Any,
    bounds: tuple[float, float, float, float],
    lat: float,
    lon: float,
) -> float | None:
    """Sample ``dem_ft`` bilinearly at ``(lat, lon)`` and return elevation in **meters**."""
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

    v00 = float(dem_ft[r0, c0])
    v10 = float(dem_ft[r0, c0 + 1])
    v01 = float(dem_ft[r0 + 1, c0])
    v11 = float(dem_ft[r0 + 1, c0 + 1])
    ele_ft = (1.0 - dy) * ((1.0 - dx) * v00 + dx * v10) + dy * ((1.0 - dx) * v01 + dx * v11)
    return ele_ft / FT_PER_M
