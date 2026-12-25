"""
cairn-log :: Day Overview & Story-Unit Topographic Map Card Renderers
=====================================================================

Renders publication-ready dark-slate topographic JPEG cards:
  - ``DayXX_overview_map.jpg`` (full-day route, color-coded unit bands, and
    paired elevation profile)
  - ``DayXX_YY_map.jpg`` (zoomed story unit with screen-space clustered badges,
    3-tier camera viewing-direction wedges, 3DEP contours, and GNIS features)
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.bearings import resolve_item_bearings
from cairn_log.core.descriptions import StoryUnitDescription
from cairn_log.core.gpx_io import is_breadcrumb_gpx, slice_gpx_points_for_unit
from cairn_log.core.trip_plan import effective_coords
from cairn_log.domain.geo import (
    compute_framed_mercator_bounds,
    format_duration,
    lonlat_to_mercator,
)
from cairn_log.renderers.map_clustering import (
    cluster_pins_screen_space,
    estimate_badge_half_size_px,
    merge_cluster_wedges,
    place_unit_pin_badges,
)
from cairn_log.renderers.map_contours import (
    draw_dem_contours,
    draw_dynamic_contour_labels,
)
from cairn_log.renderers.map_decorations import (
    BORDER_HEX,
    CAMP_PIN_HEX,
    CARD_BG_HEX,
    END_PIN_HEX,
    OVERVIEW_UNIT_PALETTE,
    START_PIN_HEX,
    TEXT_MUTED_HEX,
    TEXT_PRIMARY_HEX,
    draw_elevation_panel,
    draw_named_waypoints,
    draw_offline_grid_fallback,
    draw_scale_bar_and_north_arrow,
    save_figure_jpeg,
)
from cairn_log.services.dem import fetch_cached_dem_grid
from cairn_log.services.gnis import fetch_gnis_features
from cairn_log.services.tiles import (
    BasemapPreset,
    fetch_basemap_image,
    preset_supports_usgs_contours,
)


@dataclass
class _MapCanvasContext:
    """Initialized Matplotlib figure, map/elevation axes, Mercator bounds, and index contours."""

    fig: Any
    ax_map: Any
    ax_ele: Any | None
    panel_w_px: int
    panel_h_px: int
    bounds: tuple[float, float, float, float]
    contour_polylines: list[tuple[int, list[tuple[float, float]]]]


def prepare_unit_for_mapping(
    unit: dict[str, Any],
    date_str: str,
    desc: StoryUnitDescription | None,
    cfg: CairnConfig,
) -> dict[str, Any]:
    """Align unit items with culled ``output/<date>/<unit>/`` files, indices, and 3-tier bearings."""
    unit_id = unit["unit_id"]
    items = list(unit.get("items") or [])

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
    prepared_items: list[dict[str, Any]] = []

    for pos, it in enumerate(items, start=1):
        entry = media_lookup.get(it["filename"].lower())
        display_idx = entry.index if (entry and entry.index is not None) else pos
        caption = entry.description if entry else None

        lat, lon, coord_src = effective_coords(it)
        is_excluded_pin = bool(it.get("is_gps_status")) and not cfg.maps.include_gps_status_pins
        bearings = (
            []
            if is_excluded_pin
            else resolve_item_bearings(it, caption, parse_captions=cfg.maps.parse_caption_directions)
        )
        prepared_items.append({
            **it,
            "display_idx": display_idx,
            "caption": caption,
            "pin_lat": lat,
            "pin_lon": lon,
            "pin_coord_src": coord_src,
            "exclude_pin": is_excluded_pin,
            "bearings": bearings,
        })

    if not prepared_items:
        mile_s = float(unit.get("mile_start", 0.0))
        mile_e = float(unit.get("mile_end", mile_s))
        mile_span = max(0.0, mile_e - mile_s)
        return {
            **unit,
            "title": desc.title if (desc and desc.title) else None,
            "prepared_items": [],
            "plottable_items": [],
            "kept_count": 0,
            "mile_start": mile_s,
            "mile_end": mile_e,
            "mile_span": mile_span,
            "is_stationary": (mile_span < 0.02) or (unit.get("phase_str") in {"PRE", "POST"}),
        }

    first, last = prepared_items[0], prepared_items[-1]
    mile_start = float(first.get("cum_mi", 0.0))
    mile_end = float(last.get("cum_mi", 0.0))
    mile_span = max(0.0, mile_end - mile_start)
    is_stationary = (mile_span < 0.02) or (unit.get("phase_str") in {"PRE", "POST"})

    return {
        **unit,
        "title": desc.title if (desc and desc.title) else None,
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


def _init_map_card_canvas(
    frame_lonlat_pts: list[tuple[float, float]],
    preset: BasemapPreset,
    cfg: CairnConfig,
    *,
    with_elevation: bool,
    pad_frac: float,
    min_span_mi: float,
    is_overview: bool,
    offline: bool,
) -> _MapCanvasContext:
    """Create the dark-slate Matplotlib card, fetch DEM/tiles, and draw basemap + 3DEP contours."""
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib.gridspec import GridSpec
    import matplotlib.pyplot as plt

    mp = cfg.maps
    fig = plt.figure(figsize=(mp.width_px / mp.dpi, mp.height_px / mp.dpi), dpi=mp.dpi, facecolor=CARD_BG_HEX)
    try:
        if with_elevation:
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

        bounds = compute_framed_mercator_bounds(
            frame_lonlat_pts,
            aspect_w_over_h=panel_w_px / panel_h_px,
            pad_frac=pad_frac,
            min_span_mi=min_span_mi,
        )

        use_dem = (
            preset_supports_usgs_contours(preset)
            and mp.contour_source == "3dep_dem"
            and mp.contour_mode != "off"
            and mp.contour_opacity > 0.0
        )
        dem_ft = fetch_cached_dem_grid(bounds, panel_w_px, panel_h_px, mp.tile_cache_dir, offline=offline) if use_dem else None

        basemap_img, had_tiles = fetch_basemap_image(
            preset,
            bounds,
            panel_w_px,
            panel_h_px,
            mp.tile_cache_dir,
            offline=offline,
            is_overview=is_overview,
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
            draw_offline_grid_fallback(ax_map, bounds)

        contour_polylines = (
            draw_dem_contours(ax_map, dem_ft, bounds, panel_w_px, panel_h_px, cfg, is_overview=is_overview)
            if dem_ft is not None
            else []
        )
        return _MapCanvasContext(
            fig=fig,
            ax_map=ax_map,
            ax_ele=ax_ele,
            panel_w_px=panel_w_px,
            panel_h_px=panel_h_px,
            bounds=bounds,
            contour_polylines=contour_polylines,
        )
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        plt.close(fig)
        raise

def _finalize_map_axes_and_overlays(
    ctx: _MapCanvasContext,
    waypoints: list[dict[str, Any]],
    preset: BasemapPreset,
    cfg: CairnConfig,
    *,
    avoid_boxes_px: list[tuple[float, float, float, float]],
    track_pts_px: list[tuple[float, float]],
    max_wpt_labels: int,
    is_overview: bool,
    offline: bool,
) -> None:
    """Render GNIS/waypoint labels, contour elevation labels, HUD scale/North arrow, and axis borders."""
    mp = cfg.maps
    gnis_feats = fetch_gnis_features(ctx.bounds, mp.tile_cache_dir, offline=offline) if mp.show_gnis_features else []
    wpt_boxes = draw_named_waypoints(
        ctx.ax_map,
        waypoints,
        ctx.bounds,
        panel_w_px=ctx.panel_w_px,
        panel_h_px=ctx.panel_h_px,
        gnis_features=gnis_feats,
        avoid_boxes_px=avoid_boxes_px,
        max_labels=max_wpt_labels,
    )
    if ctx.contour_polylines:
        draw_dynamic_contour_labels(
            ctx.ax_map,
            ctx.contour_polylines,
            ctx.bounds,
            panel_w_px=ctx.panel_w_px,
            panel_h_px=ctx.panel_h_px,
            avoid_boxes_px=avoid_boxes_px + wpt_boxes,
            track_pts_px=track_pts_px,
            cfg=cfg,
            is_overview=is_overview,
        )
    draw_scale_bar_and_north_arrow(ctx.ax_map, ctx.bounds, preset.attribution)

    xmin, xmax, ymin, ymax = ctx.bounds
    ctx.ax_map.set_xlim(xmin, xmax)
    ctx.ax_map.set_ylim(ymin, ymax)
    ctx.ax_map.set_aspect("equal", adjustable="box")
    ctx.ax_map.set_xticks([])
    ctx.ax_map.set_yticks([])
    for spine in ctx.ax_map.spines.values():
        spine.set_color(BORDER_HEX)


def render_day_overview_map(
    day_plan: dict[str, Any],
    prepared_units: list[dict[str, Any]],
    waypoints: list[dict[str, Any]],
    preset: BasemapPreset,
    out_path: Path,
    cfg: CairnConfig,
    *,
    offline: bool = False,
) -> None:
    """Render ``DayXX_overview_map.jpg`` showing the full day's route and unit Start/Stop pins."""
    from matplotlib.lines import Line2D
    import matplotlib.pyplot as plt

    gpx = day_plan["gpx"]
    pts = gpx["points"]
    if not pts:
        return

    mp = cfg.maps
    tz_lbl = cfg.trip.tz_label_for(day_plan["date_str"])
    ctx = _init_map_card_canvas(
        [(p["lon"], p["lat"]) for p in pts],
        preset,
        cfg,
        with_elevation=mp.include_elevation_profile,
        pad_frac=0.14,
        min_span_mi=max(0.5, mp.min_unit_span_mi),
        is_overview=True,
        offline=offline,
    )
    try:
        xmin, xmax, ymin, ymax = ctx.bounds
        span_x, span_y = xmax - xmin, ymax - ymin
        ax_map = ctx.ax_map
        is_breadcrumb = is_breadcrumb_gpx(gpx)

        tx, ty = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in pts))
        if is_breadcrumb:
            ax_map.plot(tx, ty, color="#0F172A", linewidth=3.4, alpha=0.65, linestyle=(0, (3.0, 3.0)), zorder=3)
            ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=1.6, alpha=0.82, linestyle=(0, (3.0, 3.0)), zorder=4)
        else:
            ax_map.plot(tx, ty, color="#0F172A", linewidth=4.8, alpha=0.85, solid_capstyle="round", zorder=3)
            ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=2.2, alpha=0.9, solid_capstyle="round", zorder=4)

        label_anchors: list[tuple[float, float]] = [(tx[0], ty[0]), (tx[-1], ty[-1])]
        for idx, u in enumerate(prepared_units):
            if u["is_offsite"]:
                continue
            color = OVERVIEW_UNIT_PALETTE[idx % len(OVERVIEW_UNIT_PALETTE)]
            unit_num = f"{idx + 1:02d}"
            u_slice = slice_gpx_points_for_unit(gpx, u)
            if len(u_slice) >= 2:
                ux, uy = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in u_slice))
                if is_breadcrumb:
                    ax_map.plot(ux, uy, color="#0F172A", linewidth=4.8, alpha=0.78, linestyle=(0, (5.0, 3.5)), zorder=6)
                    ax_map.plot(ux, uy, color=color, linewidth=2.6, alpha=0.95, linestyle=(0, (5.0, 3.5)), zorder=7)
                else:
                    ax_map.plot(ux, uy, color="#0F172A", linewidth=6.2, alpha=0.88, solid_capstyle="round", zorder=6)
                    ax_map.plot(ux, uy, color=color, linewidth=3.4, alpha=0.98, solid_capstyle="round", zorder=7)
                sx, sy = ux[0], uy[0]
                ax_map.scatter([ux[-1]], [uy[-1]], marker="D", s=34, facecolor=color, edgecolor="#0F172A", linewidth=1.1, zorder=15)
            else:
                lat, lon, _ = u["start_coords"]
                if lat is None or lon is None:
                    continue
                sx, sy = lonlat_to_mercator(lon, lat)

            ox, oy = sx, sy
            for attempt in range(8):
                if not any(abs(ox - ax0) < span_x * 0.032 and abs(oy - ay0) < span_y * 0.042 for ax0, ay0 in label_anchors):
                    break
                ang = math.radians(45.0 * attempt + 30.0)
                ox = sx + math.cos(ang) * span_x * 0.030 * (1 + attempt // 4)
                oy = sy + math.sin(ang) * span_y * 0.042 * (1 + attempt // 4)
            label_anchors.append((ox, oy))
            if ox != sx or oy != sy:
                ax_map.plot([sx, ox], [sy, oy], color="#FFFFFF", linewidth=1.0, alpha=0.85, zorder=16)

            ax_map.scatter([sx], [sy], marker="s" if u["is_stationary"] else "o", s=28, facecolor=color, edgecolor="#0F172A", linewidth=1.0, zorder=16)
            ax_map.text(
                ox,
                oy,
                unit_num,
                color="#0F172A",
                fontsize=8.2,
                fontweight="bold",
                ha="center",
                va="center",
                bbox={"boxstyle": "round,pad=0.22" if u["is_stationary"] else "circle,pad=0.26", "facecolor": color, "edgecolor": "#0F172A", "linewidth": 1.3},
                zorder=18,
            )

        ax_map.scatter([tx[0]], [ty[0]], s=90, facecolor=START_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
        ax_map.scatter([tx[-1]], [ty[-1]], s=90, facecolor=END_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)

        ov_avoid = [
            (
                (ax0 - xmin) / span_x * ctx.panel_w_px - 18.0,
                (ymax - ay0) / span_y * ctx.panel_h_px - 18.0,
                (ax0 - xmin) / span_x * ctx.panel_w_px + 18.0,
                (ymax - ay0) / span_y * ctx.panel_h_px + 18.0,
            )
            for ax0, ay0 in label_anchors
        ]
        ov_trk_px = [((mx0 - xmin) / span_x * ctx.panel_w_px, (ymax - my0) / span_y * ctx.panel_h_px) for mx0, my0 in zip(tx, ty)]
        _finalize_map_axes_and_overlays(
            ctx,
            waypoints,
            preset,
            cfg,
            avoid_boxes_px=ov_avoid,
            track_pts_px=ov_trk_px,
            max_wpt_labels=16,
            is_overview=True,
            offline=offline,
        )

        net_ele = float(gpx["end_ele_ft"]) - float(gpx["start_ele_ft"])
        total_items = sum(u["kept_count"] for u in prepared_units)
        ctx.fig.text(0.04, 0.968, f"Day {day_plan['day_num']:02d} Overview — {gpx['route_title']}", color=TEXT_PRIMARY_HEX, fontsize=14.5, fontweight="bold", ha="left", va="top")
        ctx.fig.text(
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

        ov_handles = [
            Line2D([0], [0], marker="o", color="none", markerfacecolor=START_PIN_HEX, markeredgecolor="#FFFFFF", markersize=7.5, label="Day Start"),
            Line2D([0], [0], marker="o", color="none", markerfacecolor=END_PIN_HEX, markeredgecolor="#FFFFFF", markersize=7.5, label="Day End"),
            Line2D([0], [0], marker="o", color="none", markerfacecolor=OVERVIEW_UNIT_PALETTE[0], markeredgecolor="#0F172A", markersize=7.5, label="Unit Start"),
            Line2D([0], [0], marker="D", color="none", markerfacecolor=OVERVIEW_UNIT_PALETTE[0], markeredgecolor="#0F172A", markersize=6.5, label="Unit Stop"),
        ]
        if any(u["is_stationary"] and not u["is_offsite"] for u in prepared_units):
            ov_handles.append(Line2D([0], [0], marker="s", color="none", markerfacecolor=CAMP_PIN_HEX, markeredgecolor="#0F172A", markersize=7.0, label="Camp / Night Unit"))
        ctx.fig.legend(handles=ov_handles, loc="center left", bbox_to_anchor=(0.036, 0.874), ncol=len(ov_handles), frameon=False, fontsize=8.3, labelcolor="#CBD5E1")

        if ctx.ax_ele is not None:
            draw_elevation_panel(ctx.ax_ele, gpx, cfg, overview_units=prepared_units)

        save_figure_jpeg(ctx.fig, out_path, mp.dpi, mp.jpeg_quality)
    finally:
        plt.close(ctx.fig)


def render_unit_map(
    day_plan: dict[str, Any],
    unit: dict[str, Any],
    waypoints: list[dict[str, Any]],
    preset: BasemapPreset,
    out_path: Path,
    cfg: CairnConfig,
    *,
    offline: bool = False,
) -> tuple[int, int]:
    """Render zoomed ``DayXX_YY_map.jpg`` and return ``(num_clusters, num_wedges)``."""
    from matplotlib.lines import Line2D
    from matplotlib.patches import Circle, Patch, Wedge
    import matplotlib.pyplot as plt

    gpx = day_plan["gpx"]
    pts = gpx["points"]
    mp = cfg.maps
    tz_lbl = cfg.trip.tz_label_for(day_plan["date_str"])

    u_slice = slice_gpx_points_for_unit(gpx, unit)
    plottable = unit["plottable_items"]
    frame_pts: list[tuple[float, float]] = [(p["lon"], p["lat"]) for p in u_slice]
    frame_pts.extend((it["pin_lon"], it["pin_lat"]) for it in plottable)
    if not frame_pts:
        lat, lon, _ = unit["start_coords"]
        if lat is not None and lon is not None:
            frame_pts.append((lon, lat))
        elif pts:
            frame_pts.extend((p["lon"], p["lat"]) for p in pts)

    ctx = _init_map_card_canvas(
        frame_pts,
        preset,
        cfg,
        with_elevation=(mp.include_elevation_profile and not unit["is_offsite"]),
        pad_frac=0.24,
        min_span_mi=mp.min_unit_span_mi,
        is_overview=False,
        offline=offline,
    )
    try:
        xmin, xmax, ymin, ymax = ctx.bounds
        span_x, span_y = xmax - xmin, ymax - ymin
        ax_map = ctx.ax_map
        is_breadcrumb = is_breadcrumb_gpx(gpx)

        context_pts_px: list[tuple[float, float]] = []
        if pts and not unit["is_offsite"]:
            tx, ty = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in pts))
            ax_map.plot(tx, ty, color="#0F172A", linewidth=4.4, alpha=0.68, solid_capstyle="round", zorder=3)
            ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=1.9, alpha=0.78, linestyle="--", zorder=4)
            context_pts_px = [
                ((mx0 - xmin) / span_x * ctx.panel_w_px, (ymax - my0) / span_y * ctx.panel_h_px)
                for mx0, my0 in zip(tx, ty)
                if xmin <= mx0 <= xmax and ymin <= my0 <= ymax
            ]

        start_px: tuple[float, float] | None = None
        end_px: tuple[float, float] | None = None
        track_pts_px: list[tuple[float, float]] = []

        if len(u_slice) >= 2:
            ux, uy = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in u_slice))
            ls_u: Any = (0, (5.5, 3.5)) if is_breadcrumb else "-"
            ax_map.plot(ux, uy, color="#0F172A", linewidth=6.8, alpha=0.88, linestyle=ls_u, zorder=6)
            ax_map.plot(ux, uy, color=mp.track_highlight_color, linewidth=3.8, alpha=0.98, linestyle=ls_u, zorder=7)
            ax_map.scatter([ux[0]], [uy[0]], s=96, facecolor=START_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
            ax_map.scatter([ux[-1]], [uy[-1]], s=96, facecolor=END_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
            start_px = ((ux[0] - xmin) / span_x * ctx.panel_w_px, (ymax - uy[0]) / span_y * ctx.panel_h_px)
            end_px = ((ux[-1] - xmin) / span_x * ctx.panel_w_px, (ymax - uy[-1]) / span_y * ctx.panel_h_px)
            track_pts_px = [((mx0 - xmin) / span_x * ctx.panel_w_px, (ymax - my0) / span_y * ctx.panel_h_px) for mx0, my0 in zip(ux, uy)]
        elif unit["is_stationary"] and not unit["is_offsite"]:
            lat, lon, _ = unit["start_coords"]
            if lat is not None and lon is not None:
                cx, cy = lonlat_to_mercator(lon, lat)
                ax_map.scatter([cx], [cy], s=180, facecolor="none", edgecolor=CAMP_PIN_HEX, linewidth=2.6, zorder=8)
            track_pts_px = context_pts_px

        clusters = cluster_pins_screen_space(plottable, ctx.bounds, ctx.panel_w_px, ctx.panel_h_px, mp.pin_cluster_px)
        cluster_wedges = [merge_cluster_wedges(cl.bearings) for cl in clusters]
        placements = place_unit_pin_badges(clusters, cluster_wedges, ctx.bounds, ctx.panel_w_px, ctx.panel_h_px, start_px, end_px, track_pts_px)

        mpp_x = span_x / ctx.panel_w_px
        wedge_r = 46.0 * mpp_x
        halo_r = 34.0 * mpp_x
        total_wedges = 0

        for cl, (wedges, is_halo), (bx, by, displaced, on_endpoint) in zip(clusters, cluster_wedges, placements):
            if is_halo:
                total_wedges += 1
                ax_map.add_patch(Circle((cl.mx, cl.my), radius=halo_r, facecolor=mp.wedge_color, edgecolor="#0F172A", alpha=0.32, linewidth=1.1, linestyle="--", zorder=13))
            else:
                for center_deg, sweep_deg in wedges:
                    total_wedges += 1
                    math_c = (90.0 - center_deg) % 360.0
                    hw = sweep_deg / 2.0
                    ax_map.add_patch(Wedge((cl.mx, cl.my), r=wedge_r, theta1=math_c - hw, theta2=math_c + hw, facecolor=mp.wedge_color, edgecolor="#0F172A", alpha=0.44, linewidth=1.1, zorder=13))
                    if sweep_deg <= 75.0:
                        rad_ang = math.radians(math_c)
                        ax_map.plot([cl.mx, cl.mx + math.cos(rad_ang) * wedge_r * 0.96], [cl.my, cl.my + math.sin(rad_ang) * wedge_r * 0.96], color="#FEF08A", linewidth=1.5, alpha=0.92, zorder=14)

            pin_fill = mp.pin_video_color if cl.has_video else mp.pin_photo_color
            if displaced:
                ax_map.plot([cl.mx, bx], [cl.my, by], color="#0F172A", linewidth=2.6, alpha=0.85, zorder=17)
                ax_map.plot([cl.mx, bx], [cl.my, by], color="#FFFFFF", linewidth=1.2, alpha=0.95, zorder=18)
                if not on_endpoint:
                    ax_map.scatter([cl.mx], [cl.my], s=54, facecolor=pin_fill, edgecolor="#FFFFFF", linewidth=1.4, zorder=19)

            lbl = cl.label
            is_single = len(cl.indices) == 1 and len(lbl) <= 2
            box_style = "circle,pad=0.28" if is_single else "round,pad=0.26,rounding_size=0.45"
            ax_map.text(bx, by, lbl, color="#FFFFFF", fontsize=8.2 if len(lbl) <= 4 else 7.4, fontweight="bold", ha="center", va="center", bbox={"boxstyle": box_style, "facecolor": pin_fill, "edgecolor": "#FFFFFF", "linewidth": 1.4}, zorder=20)

        unit_avoid: list[tuple[float, float, float, float]] = []
        if start_px is not None:
            unit_avoid.append((start_px[0] - 15.0, start_px[1] - 15.0, start_px[0] + 15.0, start_px[1] + 15.0))
        if end_px is not None:
            unit_avoid.append((end_px[0] - 15.0, end_px[1] - 15.0, end_px[0] + 15.0, end_px[1] + 15.0))
        for cl, (bx, by, _, _) in zip(clusters, placements):
            unit_avoid.append((cl.px - 12.0, cl.py - 12.0, cl.px + 12.0, cl.py + 12.0))
            bpx, bpy = (bx - xmin) / span_x * ctx.panel_w_px, (ymax - by) / span_y * ctx.panel_h_px
            hw_i, hh_i = estimate_badge_half_size_px(cl.label, len(cl.indices) == 1 and len(cl.label) <= 2)
            unit_avoid.append((bpx - hw_i - 4.0, bpy - hh_i - 4.0, bpx + hw_i + 4.0, bpy + hh_i + 4.0))

        _finalize_map_axes_and_overlays(
            ctx,
            waypoints,
            preset,
            cfg,
            avoid_boxes_px=unit_avoid,
            track_pts_px=track_pts_px,
            max_wpt_labels=10,
            is_overview=False,
            offline=offline,
        )

        title_txt = f"{unit['unit_id']} — {unit['title']}" if unit["title"] else f"{unit['unit_id']} — {gpx['route_title']}"
        if len(title_txt) > 84:
            title_txt = title_txt[:81] + "..."
        mile_str = f"Off-site (~{unit['max_offsite_mi']:.1f} mi from track)" if unit["is_offsite"] else (
            f"{unit['mile_start']:.2f}–{unit['mile_end']:.2f} mi" if unit["mile_span"] >= 0.01 else f"{unit['mile_start']:.2f} mi ({unit['phase_str']})"
        )
        ele_str = ""
        if unit.get("ele_start") is not None and unit.get("ele_end") is not None:
            ele_str = f"  |  {unit['ele_start']:,.0f} → {unit['ele_end']:,.0f} ft" if abs(unit["ele_end"] - unit["ele_start"]) >= 15 else f"  |  {unit['ele_start']:,.0f} ft"

        ctx.fig.text(0.04, 0.968, title_txt, color=TEXT_PRIMARY_HEX, fontsize=14.0, fontweight="bold", ha="left", va="top")
        ctx.fig.text(0.04, 0.924, f"{day_plan['date_str']}  |  {unit['time_start']:%H:%M}–{unit['time_end']:%H:%M} {tz_lbl} ({unit['duration_str']})  |  {unit['kept_count']} items  |  Mile {mile_str}{ele_str}", color=TEXT_MUTED_HEX, fontsize=9.2, ha="left", va="top")

        unit_handles: list[Any] = [
            Line2D([0], [0], marker="o", color="none", markerfacecolor=mp.pin_photo_color, markeredgecolor="#FFFFFF", markersize=7.5, label="Photo Pin"),
        ]
        if len(u_slice) >= 2:
            unit_handles.insert(0, Line2D([0], [0], color=mp.track_highlight_color, linewidth=3.0, label="Unit Track"))
        if any(cl.has_video for cl in clusters):
            unit_handles.append(Line2D([0], [0], marker="o", color="none", markerfacecolor=mp.pin_video_color, markeredgecolor="#FFFFFF", markersize=7.5, label="Incl. Video"))
        if total_wedges > 0:
            unit_handles.append(Patch(facecolor=mp.wedge_color, edgecolor="#0F172A", alpha=0.80, label="Camera View"))
        ctx.fig.legend(handles=unit_handles, loc="center left", bbox_to_anchor=(0.036, 0.874), ncol=len(unit_handles), frameon=False, fontsize=8.3, labelcolor="#CBD5E1")

        if ctx.ax_ele is not None:
            draw_elevation_panel(ctx.ax_ele, gpx, cfg, highlight_unit=unit)

        save_figure_jpeg(ctx.fig, out_path, mp.dpi, mp.jpeg_quality)
    finally:
        plt.close(ctx.fig)
    return len(clusters), total_wedges
