"""
cairn-log :: USGS 3DEP Vector Contour & Dynamic Elevation Label Renderer
========================================================================

Extracts adaptive minor/index vector contour lines from smoothed 3DEP DEM grids
with dark outer casing and places uphill-oriented index contour elevation labels
along gentle, collision-free segments away from trails and photo badges.
"""

from __future__ import annotations

import math
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.domain.geo import boxes_overlap, mercator_to_px, point_to_box_dist_px, px_to_mercator
from cairn_log.renderers.map_decorations import build_hud_avoid_boxes_px


def _choose_contour_interval_ft(ele_span_ft: float, is_overview: bool) -> tuple[int, int]:
    """Select clean USGS-style ``(minor_interval_ft, index_interval_ft)`` for ``ele_span_ft``."""
    target_lines = 24.0 if is_overview else 28.0
    raw = max(10.0, ele_span_ft / target_lines)
    candidates = [(10, 50), (20, 100), (40, 200), (50, 250), (80, 400), (100, 500), (200, 1000), (250, 1250)]
    chosen_minor, chosen_idx = min(candidates, key=lambda pair: abs(pair[0] - raw))
    return chosen_minor, chosen_idx


def draw_dem_contours(
    ax: Any,
    dem_ft: Any,
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    cfg: CairnConfig,
    *,
    is_overview: bool = False,
) -> list[tuple[int, list[tuple[float, float]]]]:
    """Draw cased vector contour polylines onto ``ax`` and return index contour paths."""
    import numpy as np

    mp = cfg.maps
    if dem_ft is None or mp.contour_mode == "off" or mp.contour_opacity <= 0.0:
        return []

    rows, cols = dem_ft.shape
    if rows < 4 or cols < 4:
        return []

    xmin, xmax, ymin, ymax = bounds
    e_min = float(np.min(dem_ft))
    e_max = float(np.max(dem_ft))
    span_ft = e_max - e_min
    if span_ft < 25.0:
        return []

    minor_step, index_step = _choose_contour_interval_ft(span_ft, is_overview=is_overview)
    draw_minor = (mp.contour_mode == "full") or (mp.contour_mode == "auto" and span_ft <= 8000.0)

    xs = np.linspace(xmin, xmax, cols)
    ys = np.linspace(ymax, ymin, rows)
    fg_color = "#BAE6FD" if mp.contour_color.lower() == "original" else mp.contour_color

    lo_idx = int(math.ceil(e_min / index_step)) * index_step
    hi_idx = int(math.floor(e_max / index_step)) * index_step
    index_levels = list(range(lo_idx, hi_idx + 1, index_step)) if hi_idx >= lo_idx else []

    if draw_minor:
        lo_m = int(math.ceil(e_min / minor_step)) * minor_step
        hi_m = int(math.floor(e_max / minor_step)) * minor_step
        minor_levels = [lv for lv in range(lo_m, hi_m + 1, minor_step) if (lv % index_step) != 0]
        if minor_levels:
            dx_px = max(0.5, float(panel_w_px) / max(1, cols - 1))
            dy_px = max(0.5, float(panel_h_px) / max(1, rows - 1))
            gy, gx = np.gradient(np.ma.getdata(dem_ft).astype(np.float64))
            ft_per_px = np.hypot(gx / dx_px, gy / dy_px)
            min_minor_spacing_px = 2.4 if mp.contour_mode == "full" else 3.4
            cliff_mask = np.ma.getmaskarray(dem_ft) | (~np.isfinite(ft_per_px)) | (
                ft_per_px > (minor_step / min_minor_spacing_px)
            )
            if not bool(np.all(cliff_mask)):
                minor_dem = np.ma.masked_where(cliff_mask, dem_ft)
                if mp.contour_casing and mp.contour_casing_opacity > 0.0:
                    ax.contour(
                        xs,
                        ys,
                        minor_dem,
                        levels=minor_levels,
                        colors="#0F172A",
                        linewidths=1.25,
                        alpha=mp.contour_casing_opacity * 0.62,
                        zorder=1.2,
                    )
                ax.contour(
                    xs,
                    ys,
                    minor_dem,
                    levels=minor_levels,
                    colors=fg_color,
                    linewidths=0.62,
                    alpha=mp.contour_opacity * 0.62,
                    zorder=1.4,
                )

    index_polylines: list[tuple[int, list[tuple[float, float]]]] = []
    if index_levels:
        if mp.contour_casing and mp.contour_casing_opacity > 0.0:
            ax.contour(
                xs,
                ys,
                dem_ft,
                levels=index_levels,
                colors="#0F172A",
                linewidths=2.2,
                alpha=mp.contour_casing_opacity,
                zorder=1.6,
            )
        cs_idx = ax.contour(
            xs,
            ys,
            dem_ft,
            levels=index_levels,
            colors=fg_color,
            linewidths=1.15,
            alpha=mp.contour_opacity,
            zorder=1.8,
        )

        # Extract polyline vertices across Matplotlib 3.8+ allsegs
        allsegs = getattr(cs_idx, "allsegs", None)
        if allsegs is not None:
            for lv, seg_list in zip(index_levels, allsegs):
                for seg in seg_list:
                    if len(seg) >= 8:
                        pts = [(float(pt[0]), float(pt[1])) for pt in seg]
                        # Ensure polyline fits panel density
                        if len(pts) >= max(8, int(0.02 * max(panel_w_px, panel_h_px))):
                            index_polylines.append((int(lv), pts))

    return index_polylines


def draw_dynamic_contour_labels(
    ax: Any,
    contour_polylines: list[tuple[int, list[tuple[float, float]]]],
    bounds: tuple[float, float, float, float],
    *,
    panel_w_px: int,
    panel_h_px: int,
    avoid_boxes_px: list[tuple[float, float, float, float]],
    track_pts_px: list[tuple[float, float]],
    cfg: CairnConfig,
    is_overview: bool = False,
) -> None:
    """Place readable, collision-free index contour elevation labels (e.g. ``5,200``)."""
    import matplotlib.patheffects as pe

    mp = cfg.maps
    if not mp.contour_labels or mp.contour_max_labels <= 0 or not contour_polylines:
        return

    max_lbls = min(mp.contour_max_labels, 8 if is_overview else mp.contour_max_labels)
    fg_color = "#E0F2FE" if mp.contour_color.lower() == "original" else mp.contour_color

    occupied: list[tuple[float, float, float, float]] = [
        *build_hud_avoid_boxes_px(panel_w_px, panel_h_px),
        *avoid_boxes_px,
    ]

    sampled_trk = track_pts_px[:: max(1, len(track_pts_px) // 80)] if len(track_pts_px) > 80 else track_pts_px
    placed = 0
    margin = 34.0

    # Sort longest contour polylines first for smooth straight label runs
    ordered = sorted(contour_polylines, key=lambda item: -len(item[1]))
    seen_levels_count: dict[int, int] = {}

    for level_ft, merc_pts in ordered:
        if placed >= max_lbls:
            break
        if seen_levels_count.get(level_ft, 0) >= 2:
            continue

        px_pts = [mercator_to_px(mx, my, bounds, panel_w_px, panel_h_px) for mx, my in merc_pts]
        mid_i = len(px_pts) // 2
        candidates_i = [mid_i, len(px_pts) // 3, (2 * len(px_pts)) // 3]

        lbl_str = f"{level_ft:,}"
        hw = max(16.0, len(lbl_str) * 3.2 + 4.0)
        hh = 7.5

        for ci in candidates_i:
            if ci < 3 or ci + 3 >= len(px_pts):
                continue
            cx, cy = px_pts[ci]
            if not (margin <= cx <= panel_w_px - margin and margin <= cy <= panel_h_px - margin):
                continue
            box = (cx - hw, cy - hh, cx + hw, cy + hh)
            if any(boxes_overlap(box, ob, pad=8.0) for ob in occupied):
                continue
            if sampled_trk and min(point_to_box_dist_px(tx, ty, box) for tx, ty in sampled_trk) < 14.0:
                continue

            p_prev = px_pts[ci - 3]
            p_next = px_pts[ci + 3]
            ang_deg = math.degrees(math.atan2(-(p_next[1] - p_prev[1]), p_next[0] - p_prev[0]))
            if ang_deg > 90.0:
                ang_deg -= 180.0
            elif ang_deg < -90.0:
                ang_deg += 180.0

            mx_c, my_c = px_to_mercator(cx, cy, bounds, panel_w_px, panel_h_px)
            ax.text(
                mx_c,
                my_c,
                lbl_str,
                color=fg_color,
                fontsize=6.8,
                fontweight="bold",
                ha="center",
                va="center",
                rotation=ang_deg,
                rotation_mode="anchor",
                path_effects=[pe.withStroke(linewidth=2.6, foreground="#0F172A")],
                zorder=2.4,
            )
            occupied.append((cx - hw - 26.0, cy - hh - 26.0, cx + hw + 26.0, cy + hh + 26.0))
            seen_levels_count[level_ft] = seen_levels_count.get(level_ft, 0) + 1
            placed += 1
            break
