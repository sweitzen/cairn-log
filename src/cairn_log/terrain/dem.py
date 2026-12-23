"""
cairn-log :: USGS 3DEP 10 m DEM Fetcher, Bilinear Sampler & Vector Contours
===========================================================================

Downloads and caches USGS 3DEP 10 m floating-point GeoTIFF elevation grids
over Web Mercator bounding boxes, provides smooth bilinear ground-elevation
sampling for ``cairn synth``, and renders adaptive-interval Matplotlib vector
contours with collision-avoiding inline labels for ``cairn maps``.
"""

from __future__ import annotations

import hashlib
import io
import math
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image

from cairn_log.core.geo import FT_PER_M, M_PER_MI, lonlat_to_mercator, mercator_to_lonlat
from cairn_log.terrain.tiles import compute_density_aware_contour_opacity, download_bytes

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig

USGS_3DEP_DEM_EXPORT_URL = (
    "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer/exportImage"
)


def coords_in_us_3dep_bounds(pts: list[tuple[float, float]]) -> bool:
    """Quick bounding check for USGS 3DEP elevation coverage (CONUS, AK, HI, PR/VI)."""
    if not pts:
        return False
    lats = [p[0] for p in pts]
    lons = [p[1] for p in pts]
    return (17.5 <= min(lats) and max(lats) <= 72.0) and (-180.0 <= min(lons) and max(lons) <= -64.0)


def smooth_dem_grid(grid: Any, passes: int = 2) -> Any:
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


def fetch_cached_dem_grid(
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    cache_dir: Path,
    offline: bool = False,
    max_dim: int = 420,
) -> Any | None:
    """Fetch a cached 32-bit float USGS 3DEP DEM grid (in feet) covering ``bounds``."""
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
        raw_bytes = download_bytes(f"{USGS_3DEP_DEM_EXPORT_URL}?{params}", timeout_sec=20.0, retries=2)
        if not raw_bytes:
            return None
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(raw_bytes)
        except OSError:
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
        z_ft = z_clean * np.float32(FT_PER_M)
        relief = float(np.nanmax(z_ft) - np.nanmin(z_ft))
        if not math.isfinite(relief) or relief < 5.0:
            return None
        return smooth_dem_grid(z_ft, passes=2)
    except (OSError, ValueError, TypeError):
        return None


def bilinear_sample_dem_ft(
    dem_ft: Any,
    bounds: tuple[float, float, float, float],
    lat: float,
    lon: float,
) -> float | None:
    """Bilinearly sample elevation (in meters) from a Web Mercator DEM grid in feet."""
    xmin, xmax, ymin, ymax = bounds
    mx, my = lonlat_to_mercator(lon, lat)
    if not (xmin <= mx <= xmax and ymin <= my <= ymax):
        return None

    h, w = dem_ft.shape
    fx = (mx - xmin) / max(1e-6, xmax - xmin) * (w - 1)
    fy = (ymax - my) / max(1e-6, ymax - ymin) * (h - 1)

    x0 = max(0, min(w - 1, int(math.floor(fx))))
    y0 = max(0, min(h - 1, int(math.floor(fy))))
    x1 = min(w - 1, x0 + 1)
    y1 = min(h - 1, y0 + 1)
    dx = fx - x0
    dy = fy - y0

    v00 = float(dem_ft[y0, x0])
    v10 = float(dem_ft[y0, x1])
    v01 = float(dem_ft[y1, x0])
    v11 = float(dem_ft[y1, x1])
    if not all(math.isfinite(v) for v in (v00, v10, v01, v11)):
        return None

    ele_ft = (
        v00 * (1.0 - dx) * (1.0 - dy)
        + v10 * dx * (1.0 - dy)
        + v01 * (1.0 - dx) * dy
        + v11 * dx * dy
    )
    return ele_ft / FT_PER_M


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


def draw_dem_contours(
    ax: Any,
    dem_ft: Any,
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    cfg: CairnConfig,
    is_overview: bool = False,
) -> list[tuple[float, bool, Any]]:
    """Render crisp vector contours from a 3DEP DEM grid and return polylines for labeling."""
    import matplotlib.patheffects as pe
    import numpy as np

    mp = cfg.maps
    if mp.contour_mode == "off" or mp.contour_opacity <= 0.0:
        return []

    xmin, xmax, ymin, ymax = bounds
    _, mid_lat = mercator_to_lonlat(0.5 * (xmin + xmax), 0.5 * (ymin + ymax))
    ground_width_mi = ((xmax - xmin) * max(0.2, math.cos(math.radians(mid_lat)))) / M_PER_MI

    z_min = float(np.nanmin(dem_ft))
    z_max = float(np.nanmax(dem_ft))
    relief_ft = max(1.0, z_max - z_min)

    minor_step, index_step = _choose_dem_contour_intervals(
        relief_ft, ground_width_mi, is_overview=is_overview, contour_mode=mp.contour_mode
    )

    h, w = dem_ft.shape
    xs = np.linspace(xmin, xmax, w)
    ys = np.linspace(ymax, ymin, h)

    def _levels_for_step(step: float) -> list[float]:
        """Generate sorted contour elevation levels at ``step``-ft intervals."""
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

    eff_index_alpha = compute_density_aware_contour_opacity(mp.contour_opacity, active_density)
    eff_minor_alpha = max(0.28, eff_index_alpha * 0.72)
    casing_alpha = mp.contour_casing_opacity * min(1.0, eff_index_alpha / 0.75) if mp.contour_casing else 0.0

    def _style_cs(cs_obj: Any, alpha_val: float, casing_lw: float) -> None:
        """Apply uniform stroke styling and optional dark halo casing to a contour set."""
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


def _point_to_box_dist_px(px: float, py: float, box: tuple[float, float, float, float]) -> float:
    """Return Euclidean pixel distance from point ``(px, py)`` to axis-aligned ``box``."""
    dx = max(box[0] - px, 0.0, px - box[2])
    dy = max(box[1] - py, 0.0, py - box[3])
    return math.hypot(dx, dy)


def draw_dynamic_contour_labels(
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
    """Dynamically place tangent-aligned, crowding-free elevation labels along vector contours."""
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
