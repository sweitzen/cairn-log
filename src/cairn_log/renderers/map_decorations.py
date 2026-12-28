"""
cairn-log :: Cartographic HUD, Waypoint/GNIS Labels & Elevation Strip Helpers
=============================================================================

Shared Matplotlib cartographic decorations used across overview and zoomed
story-unit map cards: ground-accurate scale bar, North arrow, basemap
attribution, collision-avoiding user waypoint and GNIS landform labels, offline
grid fallback, and paired smoothed elevation profile panels.
"""

from __future__ import annotations

import bisect
import io
import math
from pathlib import Path
from typing import Any

from PIL import Image

from cairn_log.config import CairnConfig
from cairn_log.core.gpx_io import is_breadcrumb_gpx
from cairn_log.domain.geo import (
    FT_PER_M,
    FT_PER_MI,
    M_PER_MI,
    boxes_overlap,
    lonlat_to_mercator,
    mercator_to_lonlat,
    mercator_to_px,
    px_to_mercator,
)

OVERVIEW_UNIT_PALETTE: list[str] = [
    "#FF6B2B",
    "#22D3EE",
    "#FACC15",
    "#34D399",
    "#F472B6",
    "#60A5FA",
    "#FB923C",
    "#A3E635",
    "#C084FC",
    "#2DD4BF",
]

CARD_BG_HEX = "#11151C"
PANEL_BG_HEX = "#1A202C"
BORDER_HEX = "#334155"
TEXT_PRIMARY_HEX = "#F8FAFC"
TEXT_MUTED_HEX = "#CBD5E1"
START_PIN_HEX = "#22C55E"
END_PIN_HEX = "#EF4444"
CAMP_PIN_HEX = "#F59E0B"


def build_hud_avoid_boxes_px(panel_w_px: int, panel_h_px: int) -> list[tuple[float, float, float, float]]:
    """Return screen-space pixel bounding boxes reserved for scale bar, North arrow, and attribution HUD."""
    return [
        (0.0, panel_h_px - 92.0, min(panel_w_px * 0.32, 360.0), float(panel_h_px)),
        (panel_w_px - 105.0, 0.0, float(panel_w_px), 115.0),
        (panel_w_px - 440.0, panel_h_px - 38.0, float(panel_w_px), float(panel_h_px)),
    ]


def draw_scale_bar_and_north_arrow(
    ax: Any,
    bounds: tuple[float, float, float, float],
    attribution: str,
) -> None:
    """Draw a ground-accurate scale bar, North arrow, and attribution pill onto ``ax``."""
    import matplotlib.patheffects as pe
    from matplotlib.patches import FancyBboxPatch

    xmin, xmax, ymin, ymax = bounds
    span_x = xmax - xmin
    span_y = ymax - ymin

    _, mid_lat = mercator_to_lonlat(0.5 * (xmin + xmax), 0.5 * (ymin + ymax))
    cos_lat = max(0.2, math.cos(math.radians(mid_lat)))
    ground_width_mi = (span_x * cos_lat) / M_PER_MI

    target_mi = ground_width_mi * 0.18
    if target_mi < 0.15:
        target_ft = target_mi * FT_PER_MI
        bar_ft = min([100, 200, 250, 500, 750, 1000], key=lambda v: abs(v - target_ft))
        bar_merc_m = (bar_ft / FT_PER_M) / cos_lat
        bar_label = f"{bar_ft:,} ft"
    else:
        bar_mi = min([0.05, 0.1, 0.2, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0], key=lambda v: abs(v - target_mi))
        bar_merc_m = (bar_mi * M_PER_MI) / cos_lat
        bar_label = f"{bar_mi:g} mi"

    bx0 = xmin + span_x * 0.028
    by0 = ymin + span_y * 0.045
    ax.add_patch(
        FancyBboxPatch(
            (bx0 - span_x * 0.012, by0 - span_y * 0.018),
            bar_merc_m + span_x * 0.025,
            span_y * 0.068,
            boxstyle=f"round,pad=0.0,rounding_size={span_y * 0.008}",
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
    ax.text(bx0 + bar_merc_m / 2.0, by0 + span_y * 0.014, bar_label, color="#FFFFFF", fontsize=8.5, fontweight="bold", ha="center", va="bottom", zorder=26)

    nx = xmax - span_x * 0.036
    ny = ymax - span_y * 0.078
    arrow_len = span_y * 0.055
    ax.add_patch(
        FancyBboxPatch(
            (nx - span_x * 0.022, ny - span_y * 0.030),
            span_x * 0.044,
            span_y * 0.095,
            boxstyle=f"round,pad=0.0,rounding_size={span_y * 0.008}",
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
    ax.text(nx, ny + arrow_len * 0.76, "N", color="#FFFFFF", fontsize=9, fontweight="bold", ha="center", va="bottom", zorder=26)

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


def draw_named_waypoints(
    ax: Any,
    waypoints: list[dict[str, Any]],
    bounds: tuple[float, float, float, float],
    *,
    panel_w_px: int = 1450,
    panel_h_px: int = 800,
    gnis_features: list[dict[str, Any]] | None = None,
    avoid_boxes_px: list[tuple[float, float, float, float]] | None = None,
    max_labels: int = 14,
) -> list[tuple[float, float, float, float]]:
    """Plot prioritized user waypoints and USGS GNIS geographic labels with collision avoidance."""
    import matplotlib.patheffects as pe

    xmin, xmax, ymin, ymax = bounds

    candidates: list[dict[str, Any]] = []
    for w in waypoints:
        name = str(w.get("name") or "").strip()
        if name:
            candidates.append({"name": name, "lat": w["lat"], "lon": w["lon"], "category": "waypoint", "priority": 0})
    candidates.extend(gnis_features or [])
    candidates.sort(key=lambda item: (item["priority"], item["name"].lower()))

    occupied: list[tuple[float, float, float, float]] = [
        *build_hud_avoid_boxes_px(panel_w_px, panel_h_px),
        *(avoid_boxes_px or []),
    ]

    margin_x, margin_y = 18.0, 14.0
    seen: set[str] = set()
    placed_boxes: list[tuple[float, float, float, float]] = []
    placed_count = 0

    for feat in candidates:
        if placed_count >= max_labels:
            break
        name = feat["name"]
        if name.lower() in seen:
            continue
        mx, my = lonlat_to_mercator(feat["lon"], feat["lat"])
        if not (xmin <= mx <= xmax and ymin <= my <= ymax):
            continue
        px, py = mercator_to_px(mx, my, bounds, panel_w_px, panel_h_px)
        if not (margin_x <= px <= panel_w_px - margin_x and margin_y <= py <= panel_h_px - margin_y):
            continue

        cat = feat.get("category", "landform")
        has_marker = cat in {"waypoint", "peak", "water", "cultural"}
        font_sz = 8.4 if cat in {"waypoint", "peak"} else 7.8
        est_hw = max(24.0, len(name) * (font_sz * 0.40) + 6.0)
        est_hh = font_sz * 0.85 + 3.0

        offsets = (
            [
                (0.0, -(est_hh + 7.0), "center", "bottom"),
                (0.0, +(est_hh + 7.0), "center", "top"),
                (+11.0, 0.0, "left", "center"),
                (-11.0, 0.0, "right", "center"),
                (0.0, -(est_hh + 17.0), "center", "bottom"),
                (0.0, +(est_hh + 17.0), "center", "top"),
                (+18.0, -10.0, "left", "bottom"),
                (-18.0, -10.0, "right", "bottom"),
            ]
            if has_marker
            else [
                (0.0, 0.0, "center", "center"),
                (0.0, -(est_hh + 6.0), "center", "bottom"),
                (0.0, +(est_hh + 6.0), "center", "top"),
                (0.0, -(est_hh + 16.0), "center", "bottom"),
                (0.0, +(est_hh + 16.0), "center", "top"),
            ]
        )

        chosen = None
        for dx, dy, ha, va in offsets:
            lx, ly = px + dx, py + dy
            bx0 = lx if ha == "left" else (lx - 2.0 * est_hw if ha == "right" else lx - est_hw)
            bx1 = lx + 2.0 * est_hw if ha == "left" else (lx if ha == "right" else lx + est_hw)
            by0 = ly - 2.0 * est_hh if va == "bottom" else (ly if va == "top" else ly - est_hh)
            by1 = ly if va == "bottom" else (ly + 2.0 * est_hh if va == "top" else ly + est_hh)
            box = (bx0, by0, bx1, by1)
            if bx0 < margin_x or bx1 > panel_w_px - margin_x or by0 < margin_y or by1 > panel_h_px - margin_y:
                continue
            if any(boxes_overlap(box, ob, pad=4.0) for ob in occupied):
                continue
            chosen = (lx, ly, ha, va, box)
            break

        if chosen is None:
            continue

        lx, ly, ha, va, box = chosen
        seen.add(name.lower())
        occupied.append(box)
        placed_boxes.append(box)
        if has_marker:
            m_box = (px - 7.0, py - 7.0, px + 7.0, py + 7.0)
            occupied.append(m_box)
            placed_boxes.append(m_box)
        placed_count += 1

        text_mx, text_my = px_to_mercator(lx, ly, bounds, panel_w_px, panel_h_px)
        if cat == "waypoint":
            ax.scatter([mx], [my], marker="^", s=44, facecolor="#F8FAFC", edgecolor="#0F172A", linewidth=1.1, zorder=11)
            txt_color, font_style = "#FFFFFF", "normal"
        elif cat == "peak":
            ax.scatter([mx], [my], marker="^", s=38, facecolor="#FEF08A", edgecolor="#0F172A", linewidth=1.1, zorder=11)
            txt_color, font_style = "#F8FAFC", "normal"
        elif cat in {"water", "stream"}:
            if cat == "water":
                ax.scatter([mx], [my], marker="o", s=26, facecolor="#38BDF8", edgecolor="#0F172A", linewidth=1.0, zorder=11)
            txt_color, font_style = "#7DD3FC", "italic"
        elif cat == "cultural":
            ax.scatter([mx], [my], marker="D", s=26, facecolor="#FDE68A", edgecolor="#0F172A", linewidth=1.0, zorder=11)
            txt_color, font_style = "#FEF3C7", "normal"
        else:
            txt_color, font_style = "#F1F5F9", "italic"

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


def draw_offline_grid_fallback(ax: Any, bounds: tuple[float, float, float, float]) -> None:
    """Draw a dark cartographic coordinate grid when basemap tiles are offline."""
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


def draw_elevation_panel(
    ax: Any,
    gpx: dict[str, Any],
    cfg: CairnConfig,
    *,
    highlight_unit: dict[str, Any] | None = None,
    overview_units: list[dict[str, Any]] | None = None,
) -> None:
    """Render the paired full-day smoothed elevation profile strip below the map."""
    import matplotlib.ticker as mticker

    pts = gpx["points"]
    miles = [float(p["cum_mi"]) for p in pts if p.get("smooth_ele_ft") is not None]
    eles = [float(p["smooth_ele_ft"]) for p in pts if p.get("smooth_ele_ft") is not None]

    ax.set_facecolor(PANEL_BG_HEX)
    for spine in ax.spines.values():
        spine.set_color(BORDER_HEX)
        spine.set_linewidth(0.9)

    if not miles or not eles:
        ax.text(0.5, 0.5, "No GPX elevation data", color=TEXT_MUTED_HEX, ha="center", va="center", transform=ax.transAxes)
        return

    ymin, ymax = min(eles), max(eles)
    yrange = max(120.0, ymax - ymin)
    y_lo = ymin - yrange * 0.14
    y_hi = ymax + yrange * 0.18

    is_breadcrumb = is_breadcrumb_gpx(gpx)
    ele_ls: Any = (0, (4.0, 3.0)) if is_breadcrumb else "-"

    ax.fill_between(miles, y_lo, eles, color="#64748B", alpha=0.14 if is_breadcrumb else 0.22, zorder=2)
    ax.plot(miles, eles, color="#94A3B8", linewidth=1.6, linestyle=ele_ls, zorder=3)

    def _slice_profile_segment(ms_raw: float, me_raw: float) -> tuple[list[float], list[float]]:
        """Extract ``(seg_miles, seg_eles)`` across ``[ms_raw, me_raw]`` with linearly interpolated endpoints."""
        c0 = max(miles[0], min(miles[-1], ms_raw))
        c1 = max(c0, min(miles[-1], me_raw))

        def _interp(m_val: float) -> float:
            """Linearly interpolate elevation (ft) at cumulative mileage ``m_val``."""
            if m_val <= miles[0]:
                return eles[0]
            if m_val >= miles[-1]:
                return eles[-1]
            hi = bisect.bisect_right(miles, m_val)
            lo = max(0, hi - 1)
            hi = min(len(miles) - 1, hi)
            span = miles[hi] - miles[lo]
            frac = ((m_val - miles[lo]) / span) if span > 1e-9 else 0.0
            return eles[lo] + frac * (eles[hi] - eles[lo])

        sm = [c0]
        se = [_interp(c0)]
        for m_i, e_i in zip(miles, eles):
            if c0 < m_i < c1:
                sm.append(m_i)
                se.append(e_i)
        if c1 > c0:
            sm.append(c1)
            se.append(_interp(c1))
        return sm, se

    if overview_units is not None:
        for idx, u in enumerate(overview_units):
            if u.get("is_offsite"):
                continue
            color = OVERVIEW_UNIT_PALETTE[idx % len(OVERVIEW_UNIT_PALETTE)]
            unit_num = f"{idx + 1:02d}"
            if u.get("is_stationary"):
                m_pt = float(u["mile_start"])
                ax.axvline(m_pt, color=color, linestyle="--", linewidth=1.2, alpha=0.85, zorder=4)
                ax.text(m_pt, y_hi - yrange * 0.04, unit_num, color=color, fontsize=7.2, fontweight="bold", ha="center", va="top", bbox={"facecolor": "#0F172A", "edgecolor": color, "alpha": 0.85, "pad": 1.2, "lw": 0.7}, zorder=7)
            else:
                ms, me = float(u["mile_start"]), float(u["mile_end"])
                ax.axvspan(ms, me, color=color, alpha=0.16, zorder=1)
                seg_m, seg_e = _slice_profile_segment(ms, me)
                if len(seg_m) >= 2:
                    ax.plot(seg_m, seg_e, color=color, linewidth=2.5, linestyle=ele_ls, zorder=5)
                ax.text(0.5 * (ms + me), y_hi - yrange * 0.04, unit_num, color=color, fontsize=7.4, fontweight="bold", ha="center", va="top", bbox={"facecolor": "#0F172A", "edgecolor": color, "alpha": 0.85, "pad": 1.2, "lw": 0.7}, zorder=7)

    elif highlight_unit is not None and not highlight_unit.get("is_offsite"):
        hl_color = cfg.maps.track_highlight_color
        if highlight_unit.get("is_stationary"):
            m_pt = float(highlight_unit["mile_start"])
            e_pt = float(highlight_unit["ele_start"]) if highlight_unit.get("ele_start") is not None else eles[-1]
            ax.axvline(m_pt, color=hl_color, linestyle="--", linewidth=1.6, zorder=4)
            ax.scatter([m_pt], [e_pt], s=55, facecolor=hl_color, edgecolor="#FFFFFF", linewidth=1.4, zorder=6)
        else:
            ms, me = float(highlight_unit["mile_start"]), float(highlight_unit["mile_end"])
            ax.axvspan(ms, me, color=hl_color, alpha=0.22, zorder=1)
            seg_m, seg_e = _slice_profile_segment(ms, me)
            if len(seg_m) >= 2:
                ax.fill_between(seg_m, y_lo, seg_e, color=hl_color, alpha=0.24, zorder=3)
                ax.plot(seg_m, seg_e, color=hl_color, linewidth=2.8, linestyle=ele_ls, zorder=5)
                ax.scatter([seg_m[0], seg_m[-1]], [seg_e[0], seg_e[-1]], s=34, facecolor=[START_PIN_HEX, END_PIN_HEX], edgecolor="#FFFFFF", linewidth=1.0, zorder=6)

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
        f"{ele_prefix}  (Total {gpx['total_mi']:.2f} mi  |  +{gpx['total_gain_ft']:,.0f} / -{gpx['total_loss_ft']:,.0f} ft smoothed)",
        color=TEXT_MUTED_HEX,
        fontsize=8.5,
        loc="left",
        pad=4,
    )


def save_figure_jpeg(fig: Any, out_path: Path, dpi: int, jpeg_quality: int) -> None:
    """Render a Matplotlib figure to an optimized RGB JPEG via Pillow."""
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, facecolor=fig.get_facecolor())
    buf.seek(0)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(buf) as im:
        im.convert("RGB").save(out_path, format="JPEG", quality=jpeg_quality, optimize=True)
