"""
cairn-log :: Screen-Space Pin Clustering, FOV Wedge Merging & Callout Placement
===============================================================================

Groups colocated photo and video anchors in pixel space, merges overlapping
camera bearings across the 0°/360° North seam into clean directional wedges or
360° panoramic halos, and places displaced callout badges with non-crossing
leader lines.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from cairn_log.core.bearings import BearingSample
from cairn_log.renderers.map_decorations import build_hud_avoid_boxes_px
from cairn_log.domain.geo import (
    angular_diff_deg,
    boxes_overlap,
    lonlat_to_mercator,
    point_to_box_dist_px,
    segments_intersect,
)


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
    plottable_items: list[dict[str, Any]],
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
        mx, my = lonlat_to_mercator(it["pin_lon"], it["pin_lat"])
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

        target.indices.append(int(it["display_idx"]))
        target.mx_list.append(mx)
        target.my_list.append(my)
        target.px_list.append(px)
        target.py_list.append(py)
        if it.get("kind") == "video":
            target.has_video = True
        target.bearings.extend(it.get("bearings") or [])

    return clusters


def merge_cluster_wedges(
    bearings: list[BearingSample],
    *,
    close_merge_deg: float = 30.0,
    arc_merge_deg: float = 45.0,
) -> tuple[list[tuple[float, float]], bool]:
    """Merge a cluster's camera bearings into ``(wedges, is_full_halo)``."""
    if not bearings:
        return [], False

    raw_intervals: list[tuple[float, float]] = []
    for b in bearings:
        if b.sweep_deg >= 359.0:
            return [], True
        half = max(18.0, min(180.0, b.sweep_deg / 2.0))
        a = (b.bearing_deg - half) % 360.0
        c = (b.bearing_deg + half) % 360.0
        if a <= c:
            raw_intervals.append((a, c))
        else:
            raw_intervals.append((a, 360.0))
            raw_intervals.append((0.0, c))

    def _merge_with_gap(intervals: list[tuple[float, float]], gap_tol: float) -> list[tuple[float, float]]:
        """Merge sorted circular bearing intervals separated by at most ``gap_tol`` degrees."""
        if not intervals:
            return []
        srt = sorted(intervals, key=lambda t: t[0])
        merged: list[list[float]] = [[srt[0][0], srt[0][1]]]
        for s, e in srt[1:]:
            if s <= merged[-1][1] + gap_tol:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        if len(merged) > 1 and (merged[0][0] + 360.0) - merged[-1][1] <= gap_tol:
            _, first_e = merged.pop(0)
            merged[-1][1] = max(merged[-1][1], first_e + 360.0)
        return [(a, b) for a, b in merged]

    merged = _merge_with_gap(raw_intervals, gap_tol=max(0.0, close_merge_deg - 24.0))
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


def estimate_badge_half_size_px(label: str, is_single: bool) -> tuple[float, float]:
    """Estimate rendered screen half-width and half-height (px) of a numbered pin badge."""
    if is_single:
        return 14.0, 14.0
    return max(16.0, 4.8 * len(label) + 9.0), 12.5


def place_unit_pin_badges(
    clusters: list[PinCluster],
    cluster_wedges: list[tuple[list[tuple[float, float]], bool]],
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    start_px: tuple[float, float] | None,
    end_px: tuple[float, float] | None,
    track_pts_px: list[tuple[float, float]],
) -> list[tuple[float, float, bool, bool]]:
    """Compute displaced, collision-free badge placements ``(badge_mx, badge_my, displaced, on_endpoint)``."""
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)

    endpoint_boxes: list[tuple[float, float, float, float]] = []
    if start_px is not None:
        endpoint_boxes.append((start_px[0] - 13.0, start_px[1] - 13.0, start_px[0] + 13.0, start_px[1] + 13.0))
    if end_px is not None:
        endpoint_boxes.append((end_px[0] - 13.0, end_px[1] - 13.0, end_px[0] + 13.0, end_px[1] + 13.0))
    pin_boxes = [(cl.px - 9.5, cl.py - 9.5, cl.px + 9.5, cl.py + 9.5) for cl in clusters]
    placed_badge_boxes: list[tuple[float, float, float, float]] = []

    hud_boxes = build_hud_avoid_boxes_px(panel_w_px, panel_h_px)
    sampled_track = track_pts_px[:: max(1, len(track_pts_px) // 100)] if len(track_pts_px) > 100 else track_pts_px
    placements: list[tuple[float, float, bool, bool]] = []
    placed_leaders: list[tuple[tuple[float, float], tuple[float, float]]] = []
    margin_x, margin_y = 24.0, 20.0

    for cl_idx, (cl, (wedges, is_halo)) in enumerate(zip(clusters, cluster_wedges)):
        lbl = cl.label
        is_single = len(cl.indices) == 1 and len(lbl) <= 2
        hw, hh = estimate_badge_half_size_px(lbl, is_single)

        on_endpoint = bool(
            (start_px is not None and math.hypot(cl.px - start_px[0], cl.py - start_px[1]) <= 14.0)
            or (end_px is not None and math.hypot(cl.px - end_px[0], cl.py - end_px[1]) <= 14.0)
        )

        best_score = float("inf")
        best_px = (cl.px, cl.py)
        base_r = max(34.0, hw + 17.0)
        other_pin_boxes = [box for idx_p, box in enumerate(pin_boxes) if idx_p != cl_idx]
        active_obstacles = [*endpoint_boxes, *other_pin_boxes, *placed_badge_boxes]

        # Allow in-place centered badge when free of wedges/halo, endpoints, HUD, and nearby pins
        if not on_endpoint and not wedges and not is_halo:
            center_box = (cl.px - hw, cl.py - hh, cl.px + hw, cl.py + hh)
            in_bounds = (
                center_box[0] >= margin_x
                and center_box[2] <= panel_w_px - margin_x
                and center_box[1] >= margin_y
                and center_box[3] <= panel_h_px - margin_y
            )
            if (
                in_bounds
                and not any(boxes_overlap(center_box, ob, pad=4.0) for ob in active_obstacles)
                and not any(boxes_overlap(center_box, hb, pad=3.0) for hb in hud_boxes)
            ):
                best_score = 0.0
                best_px = (cl.px, cl.py)

        if best_score > 0.0:
            all_obstacles = [*endpoint_boxes, *pin_boxes, *placed_badge_boxes]
            for r_idx, rad in enumerate((base_r, base_r + 18.0, base_r + 38.0)):
                for k in range(16):
                    compass_deg = k * 22.5
                    ang_rad = math.radians(compass_deg)
                    cx = cl.px + math.sin(ang_rad) * rad
                    cy = cl.py - math.cos(ang_rad) * rad
                    cand_box = (cx - hw, cy - hh, cx + hw, cy + hh)

                    score = (r_idx + 1) * 6.0
                    if (
                        cand_box[0] < margin_x
                        or cand_box[2] > panel_w_px - margin_x
                        or cand_box[1] < margin_y
                        or cand_box[3] > panel_h_px - margin_y
                    ):
                        score += 5000.0
                    for ob in all_obstacles:
                        if boxes_overlap(cand_box, ob, pad=4.0):
                            score += 2000.0
                    for hb in hud_boxes:
                        if boxes_overlap(cand_box, hb, pad=3.0):
                            score += 1200.0
                    for l_start, l_end in placed_leaders:
                        if segments_intersect((cl.px, cl.py), (cx, cy), l_start, l_end):
                            score += 650.0
                    if sampled_track:
                        min_edge_d = min(point_to_box_dist_px(tx0, ty0, cand_box) for tx0, ty0 in sampled_track)
                        if min_edge_d < 12.0:
                            score += (12.0 - min_edge_d) * 14.0
                    for w_center, w_sweep in wedges:
                        if angular_diff_deg(compass_deg, w_center) < (w_sweep / 2.0 + 20.0):
                            score += 55.0

                    if score < best_score:
                        best_score = score
                        best_px = (cx, cy)

        displaced = math.hypot(best_px[0] - cl.px, best_px[1] - cl.py) > 2.0
        bx = xmin + (best_px[0] / panel_w_px) * span_x
        by = ymax - (best_px[1] / panel_h_px) * span_y
        placed_badge_boxes.append((best_px[0] - hw, best_px[1] - hh, best_px[0] + hw, best_px[1] + hh))
        if displaced:
            placed_leaders.append(((cl.px, cl.py), best_px))
        placements.append((bx, by, displaced, on_endpoint))

    return placements
