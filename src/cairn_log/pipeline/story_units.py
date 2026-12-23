"""
cairn-log :: Story-Unit Exporter, Contact Sheets & Manifest Stage (`cairn units`)
=================================================================================

Non-destructively partitions each day's photos and videos into cohesive
``<= 24``-item story units (via global dynamic programming or deterministic
``story_units.manual_splits`` overrides), copies kept media into
``output/<date>/DayXX_YY/``, renders optional numbered contact sheets, and
writes a telemetry-rich ``output/<date>/_review/manifest.md`` incorporating
GPX stats, nearest waypoints, optional ``field_notes.md``, weather, and
biometrics/CGM blocks.

Runnable via ``cairn units`` or ``python -m cairn_log.pipeline.story_units``.
"""

from __future__ import annotations

import argparse
import math
import shutil
import sys
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.field_notes import (
    DayFieldNotesPlan,
    assign_day_notes_to_units,
    format_field_note_markdown,
    load_field_notes,
)
from cairn_log.core.geo import format_duration, haversine_m, m_to_mi
from cairn_log.core.gpx_io import (
    format_gpx_provenance,
    interpolate_gpx,
    load_gpx_dir_resolved,
    load_optional_waypoints,
    nearest_waypoint,
)
from cairn_log.core.media_io import HEIF_ENABLED, extract_media_item
from cairn_log.core.photo_sources import (
    find_filename_collisions,
    format_source_summary,
    in_date_range,
    scan_media_files,
)
from cairn_log.core.biometrics import (
    TripBiometricsReport,
    analyze_trip_biometrics,
    format_manifest_biometrics_section,
)
from cairn_log.core.energy import (
    TripEnergyReport,
    analyze_trip_energy,
    format_manifest_energy_section,
)
from cairn_log.core.weather import (
    TripWeatherReport,
    analyze_trip_weather,
    format_manifest_weather_section,
)

CELL_CAPTION_H = 38
CELL_PAD = 14
HEADER_H = 88

COLOR_BG = (22, 24, 28)
COLOR_HEADER_BG = (34, 38, 46)
COLOR_CELL_BG = (32, 35, 42)
COLOR_CELL_BORDER = (62, 68, 80)
COLOR_VIDEO_BG = (36, 48, 66)
COLOR_TEXT_PRIMARY = (242, 244, 248)
COLOR_TEXT_MUTED = (182, 190, 204)
COLOR_ACCENT = (110, 195, 255)


# =============================================================================
# DP Story-Unit Partitioning Engine
# =============================================================================

def gap_metrics(a: dict, b: dict, cfg: CairnConfig) -> dict:
    """Score the narrative boundary strength between consecutive items ``a`` and ``b``.

    Combines elapsed time, trail distance (or EXIF GPS displacement when off-track),
    phase transitions (``PRE``/``TRAIL``/``POST``), and a large-gap flag
    configured via ``cfg.story_units``.
    """
    su = cfg.story_units
    dt_min = max(0.0, (b["ts"] - a["ts"]) / 60.0)
    phase_change = a["phase"] != b["phase"]

    if a["phase"] == "TRAIL" and b["phase"] == "TRAIL":
        dist_mi = abs(b["cum_mi"] - a["cum_mi"])
        dist_src = "trail"
    else:
        lat1 = a["exif_lat"] if a["exif_lat"] is not None else a["lat"]
        lon1 = a["exif_lon"] if a["exif_lon"] is not None else a["lon"]
        lat2 = b["exif_lat"] if b["exif_lat"] is not None else b["lat"]
        lon2 = b["exif_lon"] if b["exif_lon"] is not None else b["lon"]
        if None not in (lat1, lon1, lat2, lon2):
            dist_mi = m_to_mi(haversine_m(lat1, lon1, lat2, lon2))
            dist_src = "gps"
        else:
            dist_mi = 0.0
            dist_src = "none"

    is_large_gap = (dt_min >= su.large_gap_min) or (dist_mi >= su.large_gap_mi)

    time_score = math.log1p(dt_min) * 1.4
    dist_score = min(dist_mi, 1.5) * 4.0
    phase_bonus = su.phase_change_bonus if phase_change else 0.0
    large_bonus = su.large_gap_bonus if is_large_gap else 0.0
    cut_reward = time_score + dist_score + phase_bonus + large_bonus

    return {
        "dt_min": dt_min,
        "dist_mi": dist_mi,
        "dist_src": dist_src,
        "phase_change": phase_change,
        "phase_label": f"{a['phase']}->{b['phase']}" if phase_change else a["phase"],
        "is_large_gap": is_large_gap,
        "cut_reward": cut_reward,
    }


def unit_size_penalty(length: int, isolated_by_large_gap: bool, cfg: CairnConfig) -> float:
    """Return the DP cost penalty for a candidate story unit of ``length`` items.

    Sizes 12–``max_items_per_unit`` sit in the preferred sweet spot; sizes down
    to ``min_unit_size`` incur a gentle penalty; smaller sizes down to
    ``large_gap_min_unit_size`` are permitted ONLY when bounded on both sides
    by a large gap (or day boundary).
    """
    su = cfg.story_units
    if length >= 12:
        return 0.08 * (su.max_items_per_unit - length)
    if length >= su.min_unit_size:
        return 0.96 + 0.65 * (12 - length)
    if isolated_by_large_gap:
        return 4.5 + 1.0 * (su.min_unit_size - length)
    return 1e6


def partition_story_units_dp(
    items: list[dict],
    cfg: CairnConfig | None = None,
) -> list[tuple[list[dict], dict | None]]:
    """Globally partition chronological day items into optimal story units.

    Uses O(N * ``max_items_per_unit``) dynamic programming where ``dp[end]``
    stores the minimum cumulative cost to partition ``items[0:end]``.

    Returns:
        List of ``(unit_items, incoming_gap)`` tuples in chronological order,
        where ``incoming_gap`` is ``None`` for the first unit of the day.
    """
    cfg = cfg or load_config()
    su = cfg.story_units

    n = len(items)
    if n == 0:
        return []
    if n < su.min_unit_size:
        return [(items, None)]

    # Precompute boundary metrics between every adjacent pair (items[i-1], items[i])
    gaps: list[dict | None] = [None] * n
    for i in range(1, n):
        gaps[i] = gap_metrics(items[i - 1], items[i], cfg)

    inf = float("inf")
    dp = [inf] * (n + 1)
    prev_cut = [-1] * (n + 1)
    dp[0] = 0.0

    for end in range(1, n + 1):
        start_lo = max(0, end - su.max_items_per_unit)
        for start in range(start_lo, end):
            if dp[start] == inf:
                continue
            length = end - start

            # Large-gap isolation allows small standalone groups (e.g., 3 night shots)
            left_large = (start == 0) or gaps[start]["is_large_gap"]
            right_large = (end == n) or gaps[end]["is_large_gap"]
            isolated = left_large and right_large

            if length < su.min_unit_size:
                if not (isolated and length >= su.large_gap_min_unit_size):
                    continue

            cut_reward = gaps[start]["cut_reward"] if start > 0 else 0.0
            seg_cost = su.unit_base_cost + unit_size_penalty(length, isolated, cfg) - cut_reward
            total_cost = dp[start] + seg_cost

            if total_cost < dp[end]:
                dp[end] = total_cost
                prev_cut[end] = start

    # Backtrack through prev_cut to recover the optimal unit boundaries
    bounds = []
    cur = n
    while cur > 0:
        st = prev_cut[cur]
        bounds.append((st, cur))
        cur = st
    bounds.reverse()

    return [(items[st:en], gaps[st] if st > 0 else None) for st, en in bounds]


def resolve_manual_splits_for_day(
    day_num: int,
    date_str: str,
    cfg: CairnConfig,
) -> list[str] | None:
    """Return configured manual unit-start filenames for ``(day_num, date_str)``, or ``None``."""
    splits = cfg.story_units.manual_splits
    if not splits:
        return None
    if date_str in splits:
        return splits[date_str]

    by_lower = {k.strip().lower(): v for k, v in splits.items()}
    for candidate in (
        date_str.lower(),
        str(day_num),
        f"{day_num:02d}",
        f"day{day_num}",
        f"day{day_num:02d}",
    ):
        if candidate in by_lower:
            return by_lower[candidate]
    return None


def partition_story_units_manual(
    items: list[dict],
    start_filenames: list[str],
    cfg: CairnConfig,
    day_label: str = "",
) -> list[tuple[list[dict], dict | None]]:
    """Partition a day's chronological items at explicit unit-start filenames.

    Unit 01 always begins at index 0 (whether or not the day's first filename
    is listed). Missing filenames raise a clear ``ValueError`` so typos are
    caught immediately rather than silently shifting splits.
    """
    if not items:
        return []

    idx_by_name = {it["filename"].lower(): idx for idx, it in enumerate(items)}
    cut_indices: set[int] = {0}
    missing: list[str] = []

    for fn in start_filenames:
        clean = Path(str(fn).strip()).name
        idx = idx_by_name.get(clean.lower())
        if idx is None:
            missing.append(clean)
        else:
            cut_indices.add(idx)

    if missing:
        prefix = f"{day_label}: " if day_label else ""
        raise ValueError(
            f"{prefix}story_units.manual_splits filename(s) not found in day's media: "
            f"{', '.join(missing)}"
        )

    cuts = sorted(cut_indices)
    units: list[tuple[list[dict], dict | None]] = []
    max_items = cfg.story_units.max_items_per_unit

    for i, st in enumerate(cuts):
        en = cuts[i + 1] if i + 1 < len(cuts) else len(items)
        u_items = items[st:en]
        if len(u_items) > max_items:
            prefix = f"{day_label} " if day_label else ""
            print(
                f"  [WARN] {prefix}manual unit #{i + 1:02d} has {len(u_items)} items "
                f"(exceeds max_items_per_unit={max_items}; honoring manual override)."
            )
        if st == 0:
            in_gap = None
        else:
            in_gap = {**gap_metrics(items[st - 1], items[st], cfg), "is_manual": True}
        units.append((u_items, in_gap))

    return units


def format_gap_reason(gap: dict | None) -> str:
    """Format an incoming split gap into a compact human-readable label."""
    if gap is None:
        return "start of day"
    parts = []
    if gap.get("is_manual"):
        parts.append("[MANUAL]")
    if gap["is_large_gap"]:
        parts.append("[LARGE]")
    if gap["phase_change"]:
        parts.append(gap["phase_label"])
    parts.append(format_duration(gap["dt_min"] * 60.0))
    if gap["dist_mi"] >= 0.02:
        parts.append(f"{gap['dist_mi']:.2f} mi")
    return ", ".join(parts)


# =============================================================================
# Unit Statistics & Coordinate Helpers
# =============================================================================

def effective_coords(item: dict) -> tuple[float | None, float | None, str]:
    """Return ``(lat, lon, source)`` preferring EXIF GPS for off-track PRE/POST items.

    During active hiking (``TRAIL``), interpolated GPX coordinates are authoritative
    (and cover non-geotagged screenshots/videos). During ``PRE``/``POST``, actual
    EXIF GPS reveals whether you stayed at camp or drove miles away from the rim.
    """
    if item["phase"] != "TRAIL" and item["exif_lat"] is not None:
        return item["exif_lat"], item["exif_lon"], "EXIF"
    if item["lat"] is not None:
        return item["lat"], item["lon"], "GPX"
    if item["exif_lat"] is not None:
        return item["exif_lat"], item["exif_lon"], "EXIF"
    return None, None, "none"


def compute_unit_summary(
    unit_id: str,
    u_items: list[dict],
    in_gap: dict | None,
    gpx: dict,
    waypoints: list[dict],
    cfg: CairnConfig,
) -> dict:
    """Compute all narrative and geospatial statistics for a single story unit."""
    n_photos = sum(1 for x in u_items if x["kind"] == "photo")
    n_videos = sum(1 for x in u_items if x["kind"] == "video")
    n_gps_status = sum(1 for x in u_items if x["is_gps_status"])

    # Deduplicated sequence of trail phases present in this unit (e.g., PRE+TRAIL)
    phases: list[str] = []
    for x in u_items:
        if not phases or phases[-1] != x["phase"]:
            phases.append(x["phase"])

    # Detect whether any PRE/POST item was shot >= off_site_threshold_mi away
    max_offsite_mi = 0.0
    for x in u_items:
        if x["phase"] != "TRAIL" and x["exif_lat"] is not None:
            d = m_to_mi(haversine_m(x["exif_lat"], x["exif_lon"], x["lat"], x["lon"]))
            if d > max_offsite_mi:
                max_offsite_mi = d
    is_offsite = max_offsite_mi >= cfg.telemetry.off_site_threshold_mi

    first, mid, last = u_items[0], u_items[len(u_items) // 2], u_items[-1]
    start_coords = effective_coords(first)
    mid_coords = effective_coords(mid)
    end_coords = effective_coords(last)

    # Elevation range inside the unit (prefers EXIF elevation for off-site shots)
    eles = []
    for x in u_items:
        e = x["exif_ele_ft"] if (is_offsite and x["exif_ele_ft"] is not None) else x["ele_ft"]
        if e is not None:
            eles.append(e)

    ele_start = eles[0] if eles else None
    ele_end = eles[-1] if eles else None
    ele_min = min(eles) if eles else None
    ele_max = max(eles) if eles else None

    return {
        "unit_id": unit_id,
        "contact_sheet_name": f"{unit_id}_contact_sheet.jpg",
        "items": u_items,
        "count": len(u_items),
        "n_photos": n_photos,
        "n_videos": n_videos,
        "n_gps_status": n_gps_status,
        "phase_str": "+".join(phases),
        "split_reason": format_gap_reason(in_gap),
        "time_start": first["time_local"],
        "time_end": last["time_local"],
        "duration_str": format_duration(last["ts"] - first["ts"]),
        "mile_start": first["cum_mi"],
        "mile_end": last["cum_mi"],
        "mile_span": max(0.0, last["cum_mi"] - first["cum_mi"]),
        "is_offsite": is_offsite,
        "max_offsite_mi": max_offsite_mi,
        "ele_start": ele_start,
        "ele_end": ele_end,
        "ele_min": ele_min,
        "ele_max": ele_max,
        "net_ele_start": first["net_ele_ft"],
        "net_ele_end": last["net_ele_ft"],
        "cum_gain_start": first["cum_gain_ft"],
        "cum_gain_end": last["cum_gain_ft"],
        "cum_loss_start": first["cum_loss_ft"],
        "cum_loss_end": last["cum_loss_ft"],
        "start_coords": start_coords,
        "mid_coords": mid_coords,
        "end_coords": end_coords,
        "nearest_wpt_start": nearest_waypoint(start_coords[0], start_coords[1], waypoints),
        "nearest_wpt_end": nearest_waypoint(end_coords[0], end_coords[1], waypoints),
        "gpx_total_mi": gpx["total_mi"],
    }


# =============================================================================
# Contact Sheet Renderer (Pillow)
# =============================================================================

def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a crisp TrueType font across Windows, macOS, and Linux with safe fallback."""
    candidates = (
        [
            "segoeuib.ttf",
            "arialbd.ttf",
            "DejaVuSans-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "segoeui.ttf",
            "arial.ttf",
            "DejaVuSans.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size=size)
        except OSError:
            continue
    # Pillow >= 10 supports sized default font; older versions ignore size kwarg
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def draw_video_placeholder(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    item: dict,
    tz_label: str,
    font_title: ImageFont.ImageFont,
    font_sub: ImageFont.ImageFont,
) -> None:
    """Render a high-contrast placeholder card inside a contact-sheet tile for .mp4 clips."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    cx, cy = x0 + w // 2, y0 + h // 2 - 24

    # Card fill
    draw.rectangle([x0, y0, x1, y1], fill=COLOR_VIDEO_BG)

    # Play button circle + triangle icon
    r = 44
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=COLOR_ACCENT, width=4)
    tri = [(cx - 14, cy - 22), (cx - 14, cy + 22), (cx + 24, cy)]
    draw.polygon(tri, fill=COLOR_ACCENT)

    # Text labels centered below the play icon
    label_top = "VIDEO CLIP (MP4)"
    label_file = item["filename"]
    label_time = f"{item['time_local']:%H:%M:%S} {tz_label}  |  mi {item['cum_mi']:.2f} ({item['phase']})"

    draw.text((cx, cy + 62), label_top, fill=COLOR_TEXT_PRIMARY, font=font_title, anchor="mt")
    draw.text((cx, cy + 94), label_file, fill=COLOR_ACCENT, font=font_sub, anchor="mt")
    draw.text((cx, cy + 120), label_time, fill=COLOR_TEXT_MUTED, font=font_sub, anchor="mt")


def render_contact_sheet(
    summary: dict,
    out_path: Path,
    cfg: CairnConfig | None = None,
) -> None:
    """Render a numbered, EXIF-oriented contact sheet JPEG for one story unit.

    Images are scaled with aspect ratio preserved (letterboxed on a dark slate
    cell rather than center-cropped) so tall cliffs, panoramas, and ``GPS Status``
    screenshots never lose edges or coordinate readouts.
    """
    cfg = cfg or load_config()
    cs = cfg.contact_sheet
    tz_lbl = cfg.trip.tz_label

    items = summary["items"]
    n = len(items)
    cols = min(cs.cols, max(1, n))
    rows = math.ceil(n / cols)

    cell_w = cs.cell_img_w
    cell_h = cs.cell_img_h + CELL_CAPTION_H
    sheet_w = CELL_PAD + cols * (cell_w + CELL_PAD)
    sheet_h = HEADER_H + CELL_PAD + rows * (cell_h + CELL_PAD)

    canvas = Image.new("RGB", (sheet_w, sheet_h), COLOR_BG)
    draw = ImageDraw.Draw(canvas)

    font_hdr_title = load_font(26, bold=True)
    font_hdr_sub = load_font(18, bold=False)
    font_caption = load_font(16, bold=True)
    font_vid_title = load_font(22, bold=True)
    font_vid_sub = load_font(16, bold=False)

    # --- Top Summary Banner ---
    draw.rectangle([0, 0, sheet_w, HEADER_H], fill=COLOR_HEADER_BG)
    draw.line([(0, HEADER_H - 1), (sheet_w, HEADER_H - 1)], fill=COLOR_CELL_BORDER, width=2)

    cnt_parts = [f"{summary['n_photos']} photos"]
    if summary["n_videos"]:
        cnt_parts.append(f"{summary['n_videos']} videos")
    if summary["n_gps_status"]:
        cnt_parts.append(f"{summary['n_gps_status']} GPS Status")

    title_line = (
        f"{summary['unit_id']}   |   {summary['time_start']:%Y-%m-%d}   |   "
        f"{summary['time_start']:%H:%M}–{summary['time_end']:%H:%M} {tz_lbl} ({summary['duration_str']})   |   "
        f"{', '.join(cnt_parts)}"
    )

    mile_tag = (
        f"{summary['mile_start']:.2f}–{summary['mile_end']:.2f} mi"
        if summary["mile_span"] >= 0.01
        else f"{summary['mile_start']:.2f} mi"
    )
    if summary["is_offsite"]:
        mile_tag += f" (OFF-SITE ~{summary['max_offsite_mi']:.1f} mi from track)"

    ele_tag = "-"
    if summary["ele_start"] is not None and summary["ele_end"] is not None:
        if abs(summary["ele_end"] - summary["ele_start"]) >= 15:
            ele_tag = f"{summary['ele_start']:,.0f} -> {summary['ele_end']:,.0f} ft"
        else:
            ele_tag = f"{summary['ele_start']:,.0f} ft"
    net_tag = f"net {summary['net_ele_end']:+,.0f} ft" if summary["net_ele_end"] is not None else ""

    sub_line = (
        f"Phase: {summary['phase_str']}   |   Trail Mile: {mile_tag}   |   "
        f"Ele: {ele_tag} ({net_tag} from day start)"
    )

    draw.text((CELL_PAD + 4, 14), title_line, fill=COLOR_TEXT_PRIMARY, font=font_hdr_title)
    draw.text((CELL_PAD + 4, 50), sub_line, fill=COLOR_TEXT_MUTED, font=font_hdr_sub)

    # --- Render Each Media Tile ---
    for idx, item in enumerate(items):
        r, c = divmod(idx, cols)
        x0 = CELL_PAD + c * (cell_w + CELL_PAD)
        y0 = HEADER_H + CELL_PAD + r * (cell_h + CELL_PAD)
        img_box = (x0, y0, x0 + cs.cell_img_w, y0 + cs.cell_img_h)

        # Tile frame background & border
        draw.rectangle([x0, y0, x0 + cell_w, y0 + cell_h], fill=COLOR_CELL_BG, outline=COLOR_CELL_BORDER, width=1)

        if item["kind"] == "video":
            draw_video_placeholder(draw, img_box, item, tz_lbl, font_vid_title, font_vid_sub)
        else:
            try:
                with Image.open(item["path"]) as raw_img:
                    # Apply EXIF orientation so portrait phone shots stand upright
                    oriented = ImageOps.exif_transpose(raw_img)
                    rgb = oriented.convert("RGB")
                    # Preserve full frame aspect ratio inside (cell_img_w, cell_img_h)
                    rgb.thumbnail((cs.cell_img_w - 4, cs.cell_img_h - 4), Image.Resampling.LANCZOS)
                    px = x0 + (cs.cell_img_w - rgb.width) // 2
                    py = y0 + (cs.cell_img_h - rgb.height) // 2
                    canvas.paste(rgb, (px, py))
            except Exception as exc:
                draw.text(
                    (x0 + cs.cell_img_w // 2, y0 + cs.cell_img_h // 2),
                    f"[Read error: {exc}]",
                    fill=(255, 130, 130),
                    font=font_vid_sub,
                    anchor="mm",
                )

        # Caption bar directly beneath the thumbnail
        cap_y = y0 + cs.cell_img_h + 10
        ele_str = f"{item['ele_ft']:,.0f}ft" if item["ele_ft"] is not None else "-"
        tag_extra = " [VID]" if item["kind"] == "video" else (" [GPS]" if item["is_gps_status"] else "")
        phase_abbr = "" if item["phase"] == "TRAIL" else f" {item['phase']}"
        caption = (
            f"#{idx + 1:02d} | {item['time_local']:%H:%M} | "
            f"mi {item['cum_mi']:.2f} | {ele_str}{phase_abbr}{tag_extra}"
        )
        draw.text((x0 + 8, cap_y), caption, fill=COLOR_TEXT_PRIMARY, font=font_caption)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=cs.jpeg_quality, optimize=True)


# =============================================================================
# Day-Level Markdown Manifest Writer
# =============================================================================

def format_coords(coords: tuple[float | None, float | None, str]) -> str:
    """Format ``(lat, lon, source)`` for manifest output."""
    lat, lon, src = coords
    if lat is None or lon is None:
        return "N/A"
    return f"`{lat:.5f}, {lon:.5f}` ({src})"


def write_day_manifest(
    day_num: int,
    date_str: str,
    gpx: dict,
    unit_summaries: list[dict],
    reassigned_for_day: list[dict],
    manifest_path: Path,
    cfg: CairnConfig,
    include_sheets: bool = False,
    notes_plan: DayFieldNotesPlan | None = None,
    weather_report: TripWeatherReport | None = None,
    biometrics_report: TripBiometricsReport | None = None,
    energy_report: TripEnergyReport | None = None,
) -> None:
    """Write ``manifest.md`` summarizing the day and every story unit for LLM review."""
    tz_lbl = cfg.trip.tz_label
    ele_win = cfg.telemetry.ele_smooth_window
    ele_deadband = cfg.telemetry.ele_deadband_ft
    offsite_thresh = cfg.telemetry.off_site_threshold_mi

    total_photos = sum(u["n_photos"] for u in unit_summaries)
    total_videos = sum(u["n_videos"] for u in unit_summaries)
    net_day = (
        gpx["end_ele_ft"] - gpx["start_ele_ft"]
        if (gpx["start_ele_ft"] is not None and gpx["end_ele_ft"] is not None)
        else None
    )

    lines: list[str] = [
        f"# Day {day_num} ({date_str}) — {gpx['route_title']}",
        "",
        "## Day Overview",
        f"- **GPX Track:** `{gpx['name']}`"
        + (
            " *(photo-derived breadcrumb — point-to-point)*"
            if gpx.get("gpx_source_mode") == "breadcrumb"
            else (
                " *(photo-derived routed via OpenRouteService)*"
                if gpx.get("gpx_source_mode") == "routed"
                else (
                    f" *(multi-source spliced: {format_gpx_provenance(gpx)})*"
                    if gpx.get("spliced_sources")
                    else ""
                )
            )
        ),
        f"- **Active Track Window:** {gpx['start_local']:%H:%M:%S} – {gpx['end_local']:%H:%M:%S} {tz_lbl} "
        f"({format_duration((gpx['end_local'] - gpx['start_local']).total_seconds())})",
        f"- **Total Trail Distance:** {gpx['total_mi']:.2f} mi",
        f"- **Elevation Profile:** {gpx['start_ele_ft']:,.0f} ft → {gpx['end_ele_ft']:,.0f} ft "
        f"(net {net_day:+,.0f} ft; min {gpx['min_ele_ft']:,.0f} ft, max {gpx['max_ele_ft']:,.0f} ft)",
        f"- **Smoothed Cumulative Climb / Descent:** +{gpx['total_gain_ft']:,.0f} ft / -{gpx['total_loss_ft']:,.0f} ft "
        f"({ele_win}-pt average, {ele_deadband:.0f} ft deadband)",
        f"- **Media Exported:** {total_photos} photos + {total_videos} videos = {total_photos + total_videos} items "
        f"across **{len(unit_summaries)} story units**",
    ]

    if reassigned_for_day:
        lines.append(
            f"- **Midnight Rollover Reassignments:** {len(reassigned_for_day)} late-night item(s) pulled back "
            f"from the next calendar folder based on {tz_lbl} timestamp"
        )

    if notes_plan is not None and notes_plan.has_any:
        priv_part = (
            f" ({notes_plan.hidden_private_count} `[private]` note(s) omitted)"
            if notes_plan.hidden_private_count
            else ""
        )
        lines.append(
            f"- **Field Notes:** {notes_plan.visible_count} note(s) ingested from "
            f"`{notes_plan.source_path.name if notes_plan.source_path else 'field_notes.md'}`{priv_part}"
        )

    weather_unit_cues: dict[str, list[str]] = {}
    if weather_report is not None and cfg.weather.manifest_injection:
        w_lines, weather_unit_cues = format_manifest_weather_section(
            weather_report, day_num=day_num, date_str=date_str, units=unit_summaries
        )
        if w_lines:
            lines.extend(["", *w_lines])

    bio_unit_cues: dict[str, list[str]] = {}
    if biometrics_report is not None and cfg.biometrics.manifest_injection:
        b_lines, bio_unit_cues = format_manifest_biometrics_section(
            biometrics_report, day_num=day_num, date_str=date_str, units=unit_summaries
        )
        if b_lines:
            lines.extend(["", *b_lines])

    energy_unit_cues: dict[str, list[str]] = {}
    if energy_report is not None and cfg.energy.manifest_injection:
        e_lines, energy_unit_cues = format_manifest_energy_section(
            energy_report, day_num=day_num, date_str=date_str, units=unit_summaries
        )
        if e_lines:
            lines.extend(["", *e_lines])

    if notes_plan is not None and (notes_plan.trip_notes or notes_plan.day_notes):
        lines.extend(["", "## Field Notes"])
        if notes_plan.trip_notes:
            lines.append("### Trip-Wide Notes")
            for entry in notes_plan.trip_notes:
                lines.append(format_field_note_markdown(entry, tz_lbl))
        if notes_plan.day_notes:
            if notes_plan.trip_notes:
                lines.extend(["", f"### Day {day_num} ({date_str}) Notes"])
            for entry in notes_plan.day_notes:
                lines.append(format_field_note_markdown(entry, tz_lbl))

    # Compact day-level overview table across all story units
    if include_sheets:
        lines.extend(
            [
                "",
                "## Story Units Summary",
                f"| Unit | Contact Sheet | Items | Phase | Time ({tz_lbl}) | Trail Mile | Ele (ft) | Net From Day Start | Split Before Unit |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- |",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "## Story Units Summary",
                f"| Unit | Items | Phase | Time ({tz_lbl}) | Trail Mile | Ele (ft) | Net From Day Start | Split Before Unit |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- |",
            ]
        )

    for u in unit_summaries:
        cnt = f"{u['n_photos']}p+{u['n_videos']}v" if u["n_videos"] else f"{u['n_photos']}p"
        mile_s = (
            f"{u['mile_start']:.2f}–{u['mile_end']:.2f}"
            if u["mile_span"] >= 0.01
            else f"{u['mile_start']:.2f}"
        )
        if u["is_offsite"]:
            mile_s += "*"
        ele_s = (
            f"{u['ele_start']:,.0f}→{u['ele_end']:,.0f}"
            if (u["ele_start"] is not None and u["ele_end"] is not None and abs(u["ele_end"] - u["ele_start"]) >= 15)
            else (f"{u['ele_start']:,.0f}" if u["ele_start"] is not None else "-")
        )
        net_s = f"{u['net_ele_end']:+,.0f} ft" if u["net_ele_end"] is not None else "-"
        if include_sheets:
            lines.append(
                f"| **{u['unit_id']}** | `{u['contact_sheet_name']}` | {cnt} | {u['phase_str']} | "
                f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} | {mile_s} | {ele_s} | {net_s} | {u['split_reason']} |"
            )
        else:
            lines.append(
                f"| **{u['unit_id']}** | {cnt} | {u['phase_str']} | "
                f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} | {mile_s} | {ele_s} | {net_s} | {u['split_reason']} |"
            )

    lines.append("")
    lines.append(
        f"*An asterisk (`*`) in Trail Mile flags an off-site `PRE`/`POST` unit >= {offsite_thresh:.1f} mi "
        f"from the GPX trailhead/camp.*"
    )

    # Detailed per-unit sections for Gemini visual analysis & Facebook story drafting
    for u in unit_summaries:
        lines.extend(
            [
                "",
                "---",
                "",
                f"## {u['unit_id']} (`{u['contact_sheet_name']}`)" if include_sheets else f"## {u['unit_id']}",
                "",
                f"- **Items:** {u['n_photos']} photos, {u['n_videos']} videos"
                + (f" (includes {u['n_gps_status']} `GPS Status` screenshot(s))" if u["n_gps_status"] else ""),
                f"- **Phase & Breakpoint:** `{u['phase_str']}` (split before unit: {u['split_reason']})",
                f"- **Time Window:** {u['time_start']:%H:%M:%S} – {u['time_end']:%H:%M:%S} {tz_lbl} ({u['duration_str']})",
                f"- **Distance From Day Start:** {u['mile_start']:.2f} mi → {u['mile_end']:.2f} mi "
                f"(+{u['mile_span']:.2f} mi within unit; day total {u['gpx_total_mi']:.2f} mi)",
                f"- **Elevation in Unit:** {u['ele_start']:,.0f} ft → {u['ele_end']:,.0f} ft "
                f"(min {u['ele_min']:,.0f} ft, max {u['ele_max']:,.0f} ft)"
                if u["ele_start"] is not None
                else "- **Elevation in Unit:** N/A",
                f"- **Elevation Change From Day Start:** net {u['net_ele_start']:+,.0f} ft → {u['net_ele_end']:+,.0f} ft  |  "
                f"cumulative climb/descent at unit end: +{u['cum_gain_end']:,.0f} ft / -{u['cum_loss_end']:,.0f} ft"
                if u["net_ele_end"] is not None
                else "- **Elevation Change From Day Start:** N/A",
                f"- **GPS Coordinates:** Start {format_coords(u['start_coords'])}  |  "
                f"Mid {format_coords(u['mid_coords'])}  |  End {format_coords(u['end_coords'])}",
            ]
        )

        if u["is_offsite"]:
            lines.append(
                f"- **Off-Site Location Note:** Actual EXIF GPS is up to **{u['max_offsite_mi']:.1f} mi** from the "
                f"GPX endpoint; trail mileage remains anchored to the completed hike."
            )
        if u["nearest_wpt_start"] or u["nearest_wpt_end"]:
            w_parts = []
            if u["nearest_wpt_start"]:
                w_parts.append(f"start {u['nearest_wpt_start'][1]:.2f} mi from {u['nearest_wpt_start'][0]}")
            if u["nearest_wpt_end"]:
                w_parts.append(f"end {u['nearest_wpt_end'][1]:.2f} mi from {u['nearest_wpt_end'][0]}")
            lines.append(f"- **Nearest Named Waypoint:** {' ; '.join(w_parts)}")

        for w_cue in weather_unit_cues.get(u["unit_id"], []):
            lines.append(f"- **Weather Cue:** {w_cue}")
        for b_cue in bio_unit_cues.get(u["unit_id"], []):
            lines.append(f"- **Biometrics Cue:** {b_cue}")
        for e_cue in energy_unit_cues.get(u["unit_id"], []):
            lines.append(f"- **Energy Cue:** {e_cue}")

        u_notes = notes_plan.unit_notes.get(u["unit_id"], []) if notes_plan is not None else []
        if u_notes:
            lines.extend(["", "### Field Notes"])
            for entry in u_notes:
                lines.append(format_field_note_markdown(entry, tz_lbl))

        # Numbered item list matching #01..#NN on the contact sheet
        lines.extend(
            [
                "",
                f"| # | Kind | Filename | Time ({tz_lbl}) | Phase | Mile | Ele (ft) | Net/Day | Coords |",
                "| ---: | :--- | :--- | :--- | :--- | ---: | ---: | ---: | :--- |",
            ]
        )
        for idx, it in enumerate(u["items"], start=1):
            lat, lon, _ = effective_coords(it)
            coord_s = f"`{lat:.5f}, {lon:.5f}`" if lat is not None else "-"
            ele_s = f"{it['ele_ft']:,.0f}" if it["ele_ft"] is not None else "-"
            net_s = f"{it['net_ele_ft']:+,.0f}" if it["net_ele_ft"] is not None else "-"
            kind_s = "video" if it["kind"] == "video" else ("gps_status" if it["is_gps_status"] else "photo")
            lines.append(
                f"| #{idx:02d} | {kind_s} | `{it['filename']}` | {it['time_local']:%H:%M:%S} | "
                f"{it['phase']} | {it['cum_mi']:.2f} | {ele_s} | {net_s} | {coord_s} |"
            )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# =============================================================================
# Trip Discovery, Export Orchestration & CLI
# =============================================================================

def build_trip_plan(cfg: CairnConfig | None = None) -> tuple[list[dict], list[dict]]:
    """Load all GPX tracks and media across all days, returning the complete trip plan.

    Scanning all folders globally before filtering to requested day(s) ensures
    midnight-rollover photos (e.g., 23:35 local time stored in the next morning's
    folder) are always assigned to the right evening even when exporting a single day.

    Returns:
        Tuple ``(day_plans, global_reassigned)`` where ``day_plans`` is a
        chronological list of per-day plan dictionaries.
    """
    cfg = cfg or load_config()
    gpx_dir = cfg.paths.gpx_dir
    photos_root = cfg.paths.photos_dir
    local_tz = cfg.trip.tz

    if not gpx_dir.exists():
        raise FileNotFoundError(f"GPX directory not found: {gpx_dir.resolve()}")

    # 1. Load optional external waypoints, field notes & GPX tracks keyed by local date
    shared_waypoints = load_optional_waypoints(cfg.paths.waypoints_csv)
    field_notes_doc = load_field_notes(cfg.paths.field_notes, local_tz)
    if field_notes_doc is not None and field_notes_doc.total_count > 0:
        priv_s = f", {field_notes_doc.private_count} private" if field_notes_doc.private_count else ""
        print(
            f"Field notes  : {field_notes_doc.source_path} "
            f"({field_notes_doc.total_count} note(s) across {len(field_notes_doc.dates)} day(s){priv_s})"
        )
    gpx_by_date: dict[str, dict] = {}
    for g in load_gpx_dir_resolved(gpx_dir, cfg):
        if g["date_local"]:
            gpx_by_date[g["date_local"]] = g
            shared_waypoints.extend(g["waypoints"])

    weather_report: TripWeatherReport | None = None
    if cfg.weather.enabled and cfg.weather.manifest_injection and gpx_by_date:
        weather_report = analyze_trip_weather(cfg, gpx_tracks=list(gpx_by_date.values()))
        if weather_report is not None:
            s_names = ", ".join(f"{s.config.id.upper()}={s.config.name}" for s in weather_report.sources)
            cal_s = (
                f", cal {weather_report.calibration.median_dt_f:+.2f}°F/{weather_report.calibration.median_drh_pct:+.2f}%"
                if weather_report.calibration is not None
                else ""
            )
            print(f"Weather data : {len(weather_report.sources)} sensor(s) ({s_names}{cal_s})")

    biometrics_report: TripBiometricsReport | None = None
    if cfg.biometrics.enabled and cfg.biometrics.manifest_injection and gpx_by_date:
        biometrics_report = analyze_trip_biometrics(cfg, gpx_tracks=list(gpx_by_date.values()))
        if biometrics_report is not None:
            print(
                f"Biometrics   : {biometrics_report.total_trip_steps:,} steps "
                f"({biometrics_report.store.scope} | {', '.join(biometrics_report.sources_used)})"
            )

    energy_report: TripEnergyReport | None = None
    if cfg.energy.enabled and cfg.energy.manifest_injection and gpx_by_date:
        energy_report = analyze_trip_energy(
            cfg,
            gpx_tracks=list(gpx_by_date.values()),
            bio_report=biometrics_report,
            weather_report=weather_report,
        )
        if energy_report is not None:
            print(
                f"Energy       : pack {energy_report.pack_start_lb:.1f}->{energy_report.pack_end_lb:.1f} lb | "
                f"TDEE {energy_report.total_tdee_kcal:,.0f} vs intake {energy_report.total_intake_kcal:,.0f} kcal"
            )

    # 2. Discover media via unified photo_sources (data/photos/sources.yml or local folder)
    scan = scan_media_files(photos_root, cfg)
    date_range = scan.plan.date_range
    print(f"Photo source : {format_source_summary(scan)}")
    if scan.unmatched_exclude_patterns:
        print(
            f"[WARN] media.exclude_files pattern(s) matched 0 files: "
            f"{', '.join(scan.unmatched_exclude_patterns)}"
        )

    items_by_date: dict[str, list[dict]] = defaultdict(list)
    reassigned_by_date: dict[str, list[dict]] = defaultdict(list)
    global_reassigned: list[dict] = []
    skipped_date_range = 0

    for df in scan.media_files:
        item = extract_media_item(df.path, df.parent_folder_name, cfg)
        if item is None or item["time_utc"] is None:
            continue
        item["ts"] = item["time_utc"].timestamp()
        item["time_local"] = item["time_utc"].astimezone(local_tz)
        local_date = item["time_local"].strftime("%Y-%m-%d")
        item["local_date"] = local_date

        if not in_date_range(local_date, date_range):
            skipped_date_range += 1
            continue

        items_by_date[local_date].append(item)

        # Only flag midnight rollover when parent folder actually encodes a calendar date
        if df.folder_date and local_date != df.folder_date:
            reassigned_by_date[local_date].append(item)
            global_reassigned.append(item)

    if skipped_date_range:
        print(f"Date filter  : Skipped {skipped_date_range} media file(s) outside sources.yml date_range.")

    # Guard against silent file clobbering when multiple source folders share a filename on the same day
    collisions = find_filename_collisions(items_by_date)
    if collisions:
        lines = [
            "Filename collision detected across external photo source directories "
            "(exporting into a flat DayXX_YY/ folder would overwrite a file):"
        ]
        for c_date, dups in collisions.items():
            for fn, paths in dups:
                joined = ", ".join(str(p) for p in paths)
                lines.append(f"  - {c_date} :: '{fn}' -> {joined}")
        raise ValueError("\n".join(lines))

    # 3. Interpolate GPX telemetry and run DP partitioning for every trip day
    all_dates = sorted(set(items_by_date.keys()) | set(gpx_by_date.keys()))
    day_plans: list[dict] = []

    for day_num, date_str in enumerate(all_dates, start=1):
        gpx = gpx_by_date.get(date_str)
        items = sorted(items_by_date.get(date_str, []), key=lambda x: (x["ts"], x["filename"]))
        if not gpx or not items:
            continue

        start_ele = gpx["start_ele_ft"]
        for it in items:
            interp = interpolate_gpx(gpx, it["ts"])
            it.update(interp)
            it["net_ele_ft"] = (
                (it["ele_ft"] - start_ele)
                if (it["ele_ft"] is not None and start_ele is not None)
                else None
            )

        manual_starts = resolve_manual_splits_for_day(day_num, date_str, cfg)
        if manual_starts is not None:
            raw_units = partition_story_units_manual(
                items,
                manual_starts,
                cfg,
                day_label=f"Day {day_num:02d} ({date_str})",
            )
            split_source = "manual"
        else:
            raw_units = partition_story_units_dp(items, cfg)
            split_source = "dp"

        unit_summaries = []
        for u_idx, (u_items, in_gap) in enumerate(raw_units, start=1):
            unit_id = f"Day{day_num:02d}_{u_idx:02d}"
            unit_summaries.append(
                compute_unit_summary(unit_id, u_items, in_gap, gpx, shared_waypoints, cfg)
            )

        day_plans.append(
            {
                "day_num": day_num,
                "date_str": date_str,
                "gpx": gpx,
                "units": unit_summaries,
                "reassigned": reassigned_by_date.get(date_str, []),
                "split_source": split_source,
                "field_notes_doc": field_notes_doc,
                "weather_report": weather_report,
                "biometrics_report": biometrics_report,
                "energy_report": energy_report,
            }
        )

    return day_plans, global_reassigned


def select_target_days(
    day_plans: list[dict],
    day_args: list[str] | None,
    run_all: bool,
    cfg: CairnConfig | None = None,
) -> list[dict]:
    """Resolve CLI/config selectors (day numbers like '1' or dates like '2026-11-22')."""
    if run_all:
        return day_plans

    cfg = cfg or load_config()
    selectors = day_args if day_args else cfg.trip.default_days
    if selectors is None:
        return day_plans

    selected = []
    seen_dates = set()
    by_num = {str(dp["day_num"]): dp for dp in day_plans}
    by_date = {dp["date_str"]: dp for dp in day_plans}

    for sel in selectors:
        key = sel.strip().lstrip("0") or "0"
        match = by_date.get(sel.strip()) or by_num.get(key)
        if not match:
            available = ", ".join(f"{d['day_num']} ({d['date_str']})" for d in day_plans)
            raise ValueError(f"Unknown day selector '{sel}'. Available: {available}")
        if match["date_str"] not in seen_dates:
            selected.append(match)
            seen_dates.add(match["date_str"])
    return selected


def export_day(
    day_plan: dict,
    cfg: CairnConfig | None = None,
    dry_run: bool = False,
    skip_copy: bool = False,
    render_sheets: bool | None = None,
    include_private_notes: bool = False,
) -> None:
    """Export one day's story-unit subfolders, manifest.md, and optional contact sheets."""
    cfg = cfg or load_config()
    do_sheets = cfg.contact_sheet.enabled if render_sheets is None else render_sheets
    day_num = day_plan["day_num"]
    date_str = day_plan["date_str"]
    units = day_plan["units"]

    review_subdir = cfg.paths.review_subdir
    day_out_dir = cfg.paths.output_dir / date_str
    review_dir = day_out_dir / review_subdir if review_subdir else day_out_dir
    manifest_path = review_dir / "manifest.md"

    notes_plan = assign_day_notes_to_units(
        day_plan.get("field_notes_doc"),
        date_str=date_str,
        gpx=day_plan["gpx"],
        unit_summaries=units,
        cfg=cfg,
        include_private=include_private_notes,
    )

    total_items = sum(u["count"] for u in units)
    split_note = " — manual splits" if day_plan.get("split_source") == "manual" else ""
    print(
        f"\nDAY {day_num} ({date_str}) — {day_plan['gpx']['route_title']}\n"
        f"  Units      : {len(units)} story units ({total_items} items{split_note})\n"
        f"  Output dir : {day_out_dir}\n"
        f"  Review dir : {review_dir} (contact sheets: {'ON' if do_sheets else 'OFF'})"
    )
    if notes_plan.has_any:
        priv_s = f", {notes_plan.hidden_private_count} private omitted" if notes_plan.hidden_private_count else ""
        print(f"  Field notes: {notes_plan.visible_count} note(s) mapped into manifest.md{priv_s}")
    if notes_plan.unmatched_filenames:
        print(
            f"  [WARN] field_notes.md filename(s) not found in Day {day_num} media: "
            f"{', '.join(notes_plan.unmatched_filenames)}"
        )

    if dry_run:
        for u in units:
            sheet_note = f" | sheet: {review_dir / u['contact_sheet_name']}" if do_sheets else ""
            print(
                f"  [DRY-RUN] {u['unit_id']} -> {u['count']:2d} items | "
                f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} | "
                f"mi {u['mile_start']:.2f}–{u['mile_end']:.2f}{sheet_note}"
            )
        print(f"  [DRY-RUN] manifest -> {manifest_path}")
        return

    # Clean stale DayXX_YY folders and review artifacts for THIS day only before writing
    if day_out_dir.exists():
        if not skip_copy:
            prefix = f"Day{day_num:02d}_"
            for child in day_out_dir.iterdir():
                if child.is_dir() and child.name.startswith(prefix):
                    shutil.rmtree(child)
        if review_subdir and review_dir.exists():
            shutil.rmtree(review_dir)

    review_dir.mkdir(parents=True, exist_ok=True)

    # Process every story unit: copy raw files (unless --no-copy) & optionally build contact sheet
    for u in units:
        unit_dir = day_out_dir / u["unit_id"]
        if not skip_copy:
            unit_dir.mkdir(parents=True, exist_ok=True)
            for it in u["items"]:
                shutil.copy2(it["path"], unit_dir / it["filename"])

        if do_sheets:
            sheet_path = review_dir / u["contact_sheet_name"]
            render_contact_sheet(u, sheet_path, cfg)
            action = "sheet only" if skip_copy else f"copied {u['count']:2d} files + sheet"
            target_disp = f" -> {sheet_path.name}"
        else:
            action = "manifest only" if skip_copy else f"copied {u['count']:2d} files"
            target_disp = ""

        print(
            f"  [OK] {u['unit_id']} ({action}){target_disp}  "
            f"[{u['time_start']:%H:%M}–{u['time_end']:%H:%M}, mi {u['mile_start']:.2f}–{u['mile_end']:.2f}]"
        )

    # Write the consolidated day-level manifest.md into the review folder
    write_day_manifest(
        day_num=day_num,
        date_str=date_str,
        gpx=day_plan["gpx"],
        unit_summaries=units,
        reassigned_for_day=day_plan["reassigned"],
        manifest_path=manifest_path,
        cfg=cfg,
        include_sheets=do_sheets,
        notes_plan=notes_plan,
        weather_report=day_plan.get("weather_report"),
        biometrics_report=day_plan.get("biometrics_report"),
        energy_report=day_plan.get("energy_report"),
    )
    print(f"  [OK] manifest written -> {manifest_path}")


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``units`` subcommand arguments onto ``parser``."""
    parser.add_argument("--photos-dir", type=Path, default=None, help="Override paths.photos_dir.")
    parser.add_argument("--day", nargs="+", help="Day number(s) (e.g. 1 2) or ISO date(s) (e.g. 2026-11-22).")
    parser.add_argument("--all", action="store_true", help="Export all discovered trip days.")
    parser.add_argument("--dry-run", action="store_true", help="Print planned exports without writing any files.")
    parser.add_argument("--no-copy", action="store_true", help="Skip copying raw photos/videos; only write manifest/sheets.")
    sheets_group = parser.add_mutually_exclusive_group()
    sheets_group.add_argument("--sheets", dest="sheets", action="store_true", default=None, help="Generate contact sheets.")
    sheets_group.add_argument("--no-sheets", dest="sheets", action="store_false", help="Skip generating contact sheets.")
    parser.add_argument(
        "--include-private-notes",
        action="store_true",
        help="Include [private] entries from field_notes.md inside generated manifest.md (omitted by default).",
    )
    parser.add_argument(
        "--no-weather",
        action="store_true",
        help="Skip injecting thermo-hygrometer weather telemetry into manifest.md.",
    )
    parser.add_argument(
        "--no-biometrics",
        action="store_true",
        help="Skip injecting biometrics & step telemetry into manifest.md.",
    )
    parser.add_argument(
        "--no-energy",
        action="store_true",
        help="Skip injecting Looney LCDA energy & pack-weight telemetry into manifest.md.",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI options for story-unit export."""
    parser = argparse.ArgumentParser(
        description="Export cairn-log story-unit subfolders, day-level contact sheets, and manifest.md."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Execute story-unit partitioning and export."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
    if getattr(args, "photos_dir", None) is not None:
        cfg = replace(cfg, paths=replace(cfg.paths, photos_dir=args.photos_dir))
    if getattr(args, "no_weather", False):
        cfg = replace(cfg, weather=replace(cfg.weather, manifest_injection=False))
    if getattr(args, "no_biometrics", False):
        cfg = replace(cfg, biometrics=replace(cfg.biometrics, manifest_injection=False))
    if getattr(args, "no_energy", False):
        cfg = replace(cfg, energy=replace(cfg.energy, manifest_injection=False))
    do_sheets = cfg.contact_sheet.enabled if args.sheets is None else args.sheets

    print("=" * 92)
    print(
        f"CAIRN-LOG :: STORY-UNIT EXPORTER  "
        f"(TZ={cfg.trip.tz_label}, HEIC={'ON' if HEIF_ENABLED else 'OFF'}, "
        f"sheets={'ON' if do_sheets else 'OFF'}, dry_run={args.dry_run}, no_copy={args.no_copy})"
    )
    print("=" * 92)

    day_plans, global_reassigned = build_trip_plan(cfg)
    if global_reassigned:
        print(
            f"Global {cfg.trip.tz_label} re-bucketing fixed "
            f"{len(global_reassigned)} midnight-rollover item(s)."
        )

    targets = select_target_days(day_plans, args.day, args.all, cfg)
    if not targets:
        print("No matching days to export.")
        return 1

    for dp in targets:
        export_day(
            dp,
            cfg=cfg,
            dry_run=args.dry_run,
            skip_copy=args.no_copy,
            render_sheets=do_sheets,
            include_private_notes=bool(getattr(args, "include_private_notes", False)),
        )

    if not args.dry_run:
        snap = save_resolved_config(cfg, command_name="units")
        print(f"  [OK] config snap -> {snap}")

    print("\nDone.")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.story_units``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())