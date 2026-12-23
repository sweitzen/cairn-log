"""
cairn-log :: Annotated Topo Map Cards & onX GPX Pipeline Stage (`cairn maps`)
=============================================================================

Renders high-resolution topographic map cards and optional annotated onX GPX
files for each trip day and story unit:
  - ``DayXX_overview_map.jpg``: full-day basemap with labeled story-unit bands
    and paired elevation profile.
  - ``DayXX_YY_map.jpg``: zoomed unit map with highlighted track segment,
    screen-space clustered photo/video badges, 3-level camera viewing-direction
    wedges (EXIF bearing -> caption direction -> clean pin), USGS 3DEP vector
    contours, GNIS landform labels, and paired elevation profile.
  - Honors manual ``output/<date>/DayXX_YY/`` folders on disk by default.

Runnable via ``cairn maps`` or ``python -m cairn_log.pipeline.maps``.
"""

from __future__ import annotations

import argparse
import io
import math
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image

from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.descriptions import (
    StoryUnitDescription,
    discover_description_files,
    parse_description_file,
)
from cairn_log.core.geo import (
    FT_PER_M,
    FT_PER_MI,
    M_PER_MI,
    compute_framed_mercator_bounds,
    format_duration,
    lonlat_to_mercator,
    mercator_to_lonlat,
)
from cairn_log.core.gpx_io import (
    interpolate_gpx,
    is_breadcrumb_gpx,
    load_optional_waypoints,
    slice_gpx_points_for_unit,
)
from cairn_log.core.media_io import extract_media_item
from cairn_log.core.photo_sources import match_exclude_pattern
from cairn_log.pipeline.annotated_gpx import (
    archive_source_gpx,
    build_gpx_objects_for_day,
    write_annotated_gpx_file,
)
from cairn_log.pipeline.story_units import (
    build_trip_plan,
    compute_unit_summary,
    effective_coords,
    gap_metrics,
    select_target_days,
)
from cairn_log.terrain.dem import (
    draw_dem_contours,
    draw_dynamic_contour_labels,
    fetch_cached_dem_grid,
)
from cairn_log.terrain.gnis import fetch_gnis_features
from cairn_log.terrain.tiles import (
    BASEMAP_PRESETS,
    BasemapPreset,
    fetch_basemap_image,
    preset_supports_usgs_contours,
    resolve_basemap_preset,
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


# =============================================================================
# 3-Tier Camera Direction Lookup (EXIF -> Caption Regex -> None)
# =============================================================================

COMPASS_16_DEG: dict[str, float] = {
    "n": 0.0,
    "north": 0.0,
    "nne": 22.5,
    "north-northeast": 22.5,
    "north northeast": 22.5,
    "northnortheast": 22.5,
    "ne": 45.0,
    "northeast": 45.0,
    "north-east": 45.0,
    "ene": 67.5,
    "east-northeast": 67.5,
    "east northeast": 67.5,
    "eastnortheast": 67.5,
    "e": 90.0,
    "east": 90.0,
    "ese": 112.5,
    "east-southeast": 112.5,
    "east southeast": 112.5,
    "eastsoutheast": 112.5,
    "se": 135.0,
    "southeast": 135.0,
    "south-east": 135.0,
    "sse": 157.5,
    "south-southeast": 157.5,
    "south southeast": 157.5,
    "southsoutheast": 157.5,
    "s": 180.0,
    "south": 180.0,
    "ssw": 202.5,
    "south-southwest": 202.5,
    "south southwest": 202.5,
    "southsouthwest": 202.5,
    "sw": 225.0,
    "southwest": 225.0,
    "south-west": 225.0,
    "wsw": 247.5,
    "west-southwest": 247.5,
    "west southwest": 247.5,
    "westsouthwest": 247.5,
    "w": 270.0,
    "west": 270.0,
    "wnw": 292.5,
    "west-northwest": 292.5,
    "west northwest": 292.5,
    "westnorthwest": 292.5,
    "nw": 315.0,
    "northwest": 315.0,
    "north-west": 315.0,
    "nnw": 337.5,
    "north-northwest": 337.5,
    "north northwest": 337.5,
    "northnorthwest": 337.5,
}

# Order longest tokens first so "north-northwest" matches before "north"
_LONG_DIRS = (
    r"north[-\s]?northeast|east[-\s]?northeast|east[-\s]?southeast|south[-\s]?southeast|"
    r"south[-\s]?southwest|west[-\s]?southwest|west[-\s]?northwest|north[-\s]?northwest|"
    r"north[-\s]?east|south[-\s]?east|south[-\s]?west|north[-\s]?west|"
    r"north(?:ward|erly)?|south(?:ward|erly)?|east(?:ward|erly)?|west(?:ward|erly)?"
)
_ABBR_DIRS = r"NNE|ENE|ESE|SSE|SSW|WSW|WNW|NNW|NE|SE|SW|NW|N|E|S|W"
_DIR_TOKEN = rf"(?:(?:{_LONG_DIRS})|(?-i:{_ABBR_DIRS}))"

# Capitalized proper-noun suffixes that indicate a place name (e.g. "South Rim"), not a view bearing
_PROPER_NOUN_FOLLOW = (
    r"(?!\s+(?-i:Rim|Canyon|Fork|Trail|Camp|Spring|Creek|Point|Butte|Temple|Basin|"
    r"Gorge|Wall|Walls|Bench|Plateau|Kaibab|Bass|River|Rapid|Rapids|Ridge|Pass|Peak|"
    r"Mountain|Mesa|Side|Slope|Face|End|Entrance|Gate|Shore|Bank|Branch|Arm|Park))"
)

_VIEW_VERBS = (
    r"(?:looking|look|looks|facing|face|faces|viewing|view|views|gazing|gaze|"
    r"peering|peer|panning|pan|pans|sweeping|sweep|aimed|pointed|oriented|"
    r"glancing|angled|turned|turning|shot)"
)
_BRIDGE = (
    r"(?:\s+(?:back|down|up|out|across|over|toward|towards|to|into|along|slightly|"
    r"due|roughly|generally|directly|straight|steeply|almost|nearly|just|off|from|the|a|wide|panoramic)){0,4}"
)

# Pan/sweep range: e.g. "panning from WNW to NNE", "looking from southwest to northwest"
CAPTION_SWEEP_RE = re.compile(
    rf"\b{_VIEW_VERBS}{_BRIDGE}\s+from\s+(?P<d1>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}"
    rf"\s+(?:to|through|toward|towards|around\s+to)\s+(?P<d2>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}\b",
    re.IGNORECASE,
)

# Single viewing direction: e.g. "looking NNW", "facing east-southeast", "view southwest"
CAPTION_SINGLE_DIR_RE = re.compile(
    rf"\b{_VIEW_VERBS}{_BRIDGE}\s+(?P<dir>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}\b",
    re.IGNORECASE,
)

# Compact parenthetical notation: e.g. "(looking NW)" or "(view ENE)" handled above, plus "(NW view)"
CAPTION_ADJECTIVE_VIEW_RE = re.compile(
    rf"\b(?P<dir>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}(?:-facing)?\s+(?:view|vista|panorama|outlook|lookout|angle|perspective)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BearingSample:
    """Single camera viewing direction sample (center bearing + angular width)."""

    bearing_deg: float        # Degrees clockwise from North [0, 360)
    sweep_deg: float = 36.0   # Angular FOV/sweep width in degrees
    source: str = "EXIF"      # "EXIF" or "caption"


def _token_to_degrees(token: str) -> float | None:
    """Convert a compass direction word or abbreviation to degrees clockwise from North."""
    cleaned = re.sub(r"(?:ward|wards|erly)$", "", token.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return COMPASS_16_DEG.get(cleaned)


def extract_exif_bearing(photo_path: Path) -> BearingSample | None:
    """Tier 1: Read ``EXIF:GPSImgDirection`` (tag 17) from a photo if present."""
    try:
        with Image.open(photo_path) as img:
            exif = img.getexif()
            if not exif:
                return None
            gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
            if not gps_ifd:
                return None
            raw_dir = gps_ifd.get(17)  # GPSImgDirection
            if raw_dir is None:
                return None
            deg = float(raw_dir)
            if not math.isfinite(deg):
                return None
            return BearingSample(bearing_deg=deg % 360.0, sweep_deg=36.0, source="EXIF")
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def parse_caption_bearings(caption: str | None) -> list[BearingSample]:
    """Tier 2: Extract explicit viewing-direction bearings from a ``## Media`` caption.

    Requires explicit viewing verbs (``looking``, ``facing``, ``view``,
    ``panning``, etc.) and filters out capitalized place names (e.g.,
    ``South Rim``, ``North Rim``, ``West Fork``) to avoid false positives.
    """
    if not caption:
        return []

    samples: list[BearingSample] = []

    # 1. Check explicit pan/sweep ranges first ("panning from WNW to NNE")
    used_spans: list[tuple[int, int]] = []
    for m in CAPTION_SWEEP_RE.finditer(caption):
        d1 = _token_to_degrees(m.group("d1"))
        d2 = _token_to_degrees(m.group("d2"))
        if d1 is not None and d2 is not None:
            # Take shortest angular arc between d1 and d2
            delta = (d2 - d1 + 540.0) % 360.0 - 180.0
            center = (d1 + delta / 2.0) % 360.0
            sweep = max(36.0, min(220.0, abs(delta) + 24.0))
            samples.append(BearingSample(bearing_deg=center, sweep_deg=sweep, source="caption"))
            used_spans.append(m.span())

    def _overlaps(span: tuple[int, int]) -> bool:
        """Return ``True`` if ``span`` overlaps any previously claimed regex match."""
        return any(not (span[1] <= s0 or span[0] >= s1) for s0, s1 in used_spans)

    # 2. Check explicit single viewing directions ("looking NNW", "facing east-southeast")
    for pattern in (CAPTION_SINGLE_DIR_RE, CAPTION_ADJECTIVE_VIEW_RE):
        for m in pattern.finditer(caption):
            if _overlaps(m.span()):
                continue
            deg = _token_to_degrees(m.group("dir"))
            if deg is not None:
                samples.append(BearingSample(bearing_deg=deg, sweep_deg=36.0, source="caption"))
                used_spans.append(m.span())

    return samples


def resolve_item_bearings(
    item: dict,
    caption: str | None,
    parse_captions: bool = True,
) -> list[BearingSample]:
    """3-Tier bearing lookup: EXIF GPSImgDirection -> Caption viewing verb -> None."""
    # Tier 1: Native EXIF compass direction (photos only)
    if item["kind"] == "photo":
        exif_b = extract_exif_bearing(item["path"])
        if exif_b is not None:
            return [exif_b]

    # Tier 2: Explicit viewing direction parsed from DayXX_YY_descriptions.md
    if parse_captions and caption:
        cap_b = parse_caption_bearings(caption)
        if cap_b:
            return cap_b

    # Tier 3: Clean pin with no direction arrow
    return []


# =============================================================================
# Screen-Space Pin Clustering & Angular Wedge Merging
# =============================================================================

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
    plottable_items: list[dict],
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
        lat, lon = it["pin_lat"], it["pin_lon"]
        mx, my = lonlat_to_mercator(lon, lat)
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

        target.indices.append(it["display_idx"])
        target.mx_list.append(mx)
        target.my_list.append(my)
        target.px_list.append(px)
        target.py_list.append(py)
        if it["kind"] == "video":
            target.has_video = True
        target.bearings.extend(it["bearings"])

    return clusters


def merge_cluster_wedges(
    bearings: list[BearingSample],
    close_merge_deg: float = 30.0,
    arc_merge_deg: float = 45.0,
) -> tuple[list[tuple[float, float]], bool]:
    """Merge a cluster's camera bearings into clean non-cluttered directional wedges.

    Algorithm:
      1. Converts each ``BearingSample`` into a circular angular interval
         ``[start_deg, end_deg]`` in ``[0, 360)``.
      2. Merges overlapping intervals and intervals whose centers/edges lie
         within ``close_merge_deg`` (handling 350°/10° North wrap-around).
      3. When 4+ wedges remain or total coverage is broad, merges adjacent
         intervals separated by <= ``arc_merge_deg`` into continuous panoramic arcs.
      4. If merged coverage exceeds 300°, returns ``([], True)`` signaling a
         clean 360° panoramic halo.

    Returns:
        Tuple ``(wedges, is_full_halo)`` where each wedge is
        ``(center_compass_deg, sweep_width_deg)``.
    """
    if not bearings:
        return [], False

    # Represent each sample as an expanded angular interval on the circle [0, 360)
    raw_intervals: list[tuple[float, float]] = []
    for b in bearings:
        half = max(18.0, min(180.0, b.sweep_deg / 2.0))
        a = (b.bearing_deg - half) % 360.0
        c = (b.bearing_deg + half) % 360.0
        if b.sweep_deg >= 359.0:
            return [], True
        if a <= c:
            raw_intervals.append((a, c))
        else:
            # Wraps across 0°/360° North
            raw_intervals.append((a, 360.0))
            raw_intervals.append((0.0, c))

    def _merge_with_gap(intervals: list[tuple[float, float]], gap_tol: float) -> list[tuple[float, float]]:
        """Merge sorted bearing intervals separated by at most ``gap_tol`` degrees."""
        if not intervals:
            return []
        srt = sorted(intervals, key=lambda t: t[0])
        merged: list[list[float]] = [[srt[0][0], srt[0][1]]]
        for s, e in srt[1:]:
            if s <= merged[-1][1] + gap_tol:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        # Wrap-around merge between last interval and first interval across 360°/0°
        if len(merged) > 1 and (merged[0][0] + 360.0) - merged[-1][1] <= gap_tol:
            first_s, first_e = merged.pop(0)
            merged[-1][1] = max(merged[-1][1], first_e + 360.0)
        return [(a, b) for a, b in merged]

    # First merge close bearings (within ~12° edge gap ~= 30° center separation for 36° wedges)
    merged = _merge_with_gap(raw_intervals, gap_tol=max(0.0, close_merge_deg - 24.0))

    # If still cluttered (>3 wedges), merge neighboring quadrants into panoramic sweeps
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


# =============================================================================
# Description Loading & Culled-File Sync
# =============================================================================

def load_descriptions_by_unit(cfg: CairnConfig) -> dict[str, StoryUnitDescription]:
    """Load all ``data/descriptions/**/*.md`` files keyed by lowercased unit ID."""
    if not cfg.maps.use_descriptions or not cfg.paths.descriptions_dir.exists():
        return {}

    out: dict[str, StoryUnitDescription] = {}
    for md_path in discover_description_files(cfg.paths.descriptions_dir):
        try:
            desc = parse_description_file(md_path)
            out[desc.unit.lower()] = desc
        except Exception as exc:
            print(f"  [WARN] Could not parse description {md_path.name}: {exc}")
    return out


UNIT_FOLDER_RE = re.compile(r"^Day(\d+)_(\d+)$", re.IGNORECASE)


def sync_day_units_from_output_folders(
    day_plan: dict,
    shared_waypoints: list[dict],
    cfg: CairnConfig,
) -> tuple[list[dict], bool, bool]:
    """Rebuild a day's story units from existing ``output/<date>/DayXX_YY/`` folders.

    Reuses every media item's already-interpolated GPX telemetry from
    ``build_trip_plan(cfg)`` (falling back to on-the-fly extraction if an extra
    file was placed in a folder manually), then recomputes each unit's full
    summary via ``compute_unit_summary()``.

    Returns:
        Tuple ``(units, used_disk_folders, differed_from_plan)``.
    """
    date_str = day_plan["date_str"]
    day_out_dir = cfg.paths.output_dir / date_str
    if not day_out_dir.is_dir():
        return day_plan["units"], False, False

    unit_dirs: list[tuple[int, int, Path]] = []
    for child in day_out_dir.iterdir():
        if not child.is_dir():
            continue
        m = UNIT_FOLDER_RE.match(child.name)
        if m:
            unit_dirs.append((int(m.group(1)), int(m.group(2)), child))

    if not unit_dirs:
        return day_plan["units"], False, False

    unit_dirs.sort(key=lambda t: (t[0], t[1]))
    gpx = day_plan["gpx"]
    start_ele = gpx["start_ele_ft"]
    aligned_by_name = {
        it["filename"].lower(): it
        for u in day_plan["units"]
        for it in u["items"]
    }

    disk_units: list[dict] = []
    prev_last: dict | None = None

    for _, _, unit_dir in unit_dirs:
        u_items: list[dict] = []
        for p in sorted(unit_dir.iterdir()):
            if not p.is_file() or p.name.endswith("_original"):
                continue
            if p.suffix.lower() not in cfg.media.all_media_exts:
                continue
            if cfg.media.exclude_files and match_exclude_pattern(p.name, date_str, cfg.media.exclude_files):
                continue

            it = aligned_by_name.get(p.name.lower())
            if it is None:
                # Handle any media file dropped directly into DayXX_YY/ outside photo_sources
                it = extract_media_item(p, unit_dir.name, cfg)
                if it is None or it["time_utc"] is None:
                    print(f"  [WARN] {unit_dir.name}: Skipping unreadable file '{p.name}'.")
                    continue
                it["ts"] = it["time_utc"].timestamp()
                it["time_local"] = it["time_utc"].astimezone(cfg.trip.tz)
                it["local_date"] = it["time_local"].strftime("%Y-%m-%d")
                it.update(interpolate_gpx(gpx, it["ts"]))
                it["net_ele_ft"] = (
                    (it["ele_ft"] - start_ele)
                    if (it["ele_ft"] is not None and start_ele is not None)
                    else None
                )
            u_items.append(it)

        if not u_items:
            print(f"  [WARN] Skipping empty output folder: {unit_dir}")
            continue

        u_items.sort(key=lambda x: (x["ts"], x["filename"]))
        in_gap = gap_metrics(prev_last, u_items[0], cfg) if prev_last is not None else None
        disk_units.append(
            compute_unit_summary(unit_dir.name, u_items, in_gap, gpx, shared_waypoints, cfg)
        )
        prev_last = u_items[-1]

    if not disk_units:
        return day_plan["units"], False, False

    def _sig(units: list[dict]) -> list[tuple[str, tuple[str, ...]]]:
        """Compute a compact ``(unit_name, filenames)`` signature for split comparison."""
        return [
            (u["unit_id"].lower(), tuple(sorted(it["filename"].lower() for it in u["items"])))
            for u in units
        ]

    differed = _sig(disk_units) != _sig(day_plan["units"])
    return disk_units, True, differed


def prepare_unit_for_mapping(
    unit: dict,
    date_str: str,
    desc: StoryUnitDescription | None,
    cfg: CairnConfig,
) -> dict:
    """Align unit items with kept files in ``output/<date>/<unit>/``, indices, and bearings.

    Respects culled photos (if ``output/<date>/<unit>/`` already exists), preserves
    original ``manifest.md`` / description ``#NN`` indices before skipping
    ``*_GPS Status.jpg`` pins, and resolves 3-tier camera bearings.
    """
    unit_id = unit["unit_id"]
    items = list(unit["items"])

    # Filter out any photos manually culled from output/<date>/<unit>/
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
    prepared_items: list[dict] = []

    for pos, it in enumerate(items, start=1):
        entry = media_lookup.get(it["filename"].lower())
        display_idx = entry.index if (entry and entry.index is not None) else pos
        caption = entry.description if entry else None

        lat, lon, coord_src = effective_coords(it)
        is_excluded_pin = it["is_gps_status"] and not cfg.maps.include_gps_status_pins
        bearings = (
            []
            if is_excluded_pin
            else resolve_item_bearings(
                it,
                caption=caption,
                parse_captions=cfg.maps.parse_caption_directions,
            )
        )

        prepared_items.append(
            {
                **it,
                "display_idx": display_idx,
                "pin_lat": lat,
                "pin_lon": lon,
                "pin_coord_src": coord_src,
                "exclude_pin": is_excluded_pin,
                "bearings": bearings,
            }
        )

    title = desc.title if (desc and desc.title) else None
    first, last = prepared_items[0], prepared_items[-1]
    mile_start = first["cum_mi"]
    mile_end = last["cum_mi"]
    mile_span = max(0.0, mile_end - mile_start)
    is_stationary = (mile_span < 0.02) or (unit["phase_str"] in {"PRE", "POST"})

    return {
        **unit,
        "title": title,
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




# =============================================================================
# Matplotlib Cartographic Rendering Helpers
# =============================================================================

def _compute_smoothed_elevation_series(gpx: dict, window: int) -> tuple[list[float], list[float]]:
    """Return parallel ``(miles, smooth_ele_ft)`` arrays for the day elevation profile."""
    pts = gpx["points"]
    raw_eles = [p["ele_ft"] for p in pts]
    half = max(1, window) // 2
    miles: list[float] = []
    eles: list[float] = []
    for i, p in enumerate(pts):
        lo = max(0, i - half)
        hi = min(len(pts), i + half + 1)
        vals = [e for e in raw_eles[lo:hi] if e is not None]
        if vals:
            miles.append(p["cum_mi"])
            eles.append(sum(vals) / len(vals))
    return miles, eles


def _draw_scale_bar_and_north_arrow(
    ax: Any,
    bounds: tuple[float, float, float, float],
    attribution: str,
) -> None:
    """Draw a crisp ground-accurate scale bar, North arrow, and subtle attribution."""
    import matplotlib.patheffects as pe
    from matplotlib.patches import FancyBboxPatch

    xmin, xmax, ymin, ymax = bounds
    span_x = xmax - xmin
    span_y = ymax - ymin

    _, mid_lat = mercator_to_lonlat(0.5 * (xmin + xmax), 0.5 * (ymin + ymax))
    cos_lat = max(0.2, math.cos(math.radians(mid_lat)))
    ground_width_mi = (span_x * cos_lat) / M_PER_MI

    # Pick a clean human-readable scale bar length (~18% of map width)
    target_mi = ground_width_mi * 0.18
    nice_mi = [0.05, 0.1, 0.2, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0]
    if target_mi < 0.15:
        target_ft = target_mi * FT_PER_MI
        nice_ft = [100, 200, 250, 500, 750, 1000]
        bar_ft = min(nice_ft, key=lambda v: abs(v - target_ft))
        bar_merc_m = (bar_ft / FT_PER_M) / cos_lat
        bar_label = f"{bar_ft:,} ft"
    else:
        bar_mi = min(nice_mi, key=lambda v: abs(v - target_mi))
        bar_merc_m = (bar_mi * M_PER_MI) / cos_lat
        bar_label = f"{bar_mi:g} mi"

    # Scale bar in bottom-left corner with subtle translucent backing
    pad_x = span_x * 0.028
    pad_y = span_y * 0.045
    bx0 = xmin + pad_x
    by0 = ymin + pad_y
    box_w = bar_merc_m + span_x * 0.025
    box_h = span_y * 0.068

    ax.add_patch(
        FancyBboxPatch(
            (bx0 - span_x * 0.012, by0 - span_y * 0.018),
            box_w,
            box_h,
            boxstyle="round,pad=0.0,rounding_size=" + str(span_y * 0.008),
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
    ax.text(
        bx0 + bar_merc_m / 2.0,
        by0 + span_y * 0.014,
        bar_label,
        color="#FFFFFF",
        fontsize=8.5,
        fontweight="bold",
        ha="center",
        va="bottom",
        zorder=26,
    )

    # North arrow in top-right corner
    nx = xmax - span_x * 0.036
    ny = ymax - span_y * 0.078
    arrow_len = span_y * 0.055
    ax.add_patch(
        FancyBboxPatch(
            (nx - span_x * 0.022, ny - span_y * 0.030),
            span_x * 0.044,
            span_y * 0.095,
            boxstyle="round,pad=0.0,rounding_size=" + str(span_y * 0.008),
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
    ax.text(
        nx,
        ny + arrow_len * 0.76,
        "N",
        color="#FFFFFF",
        fontsize=9,
        fontweight="bold",
        ha="center",
        va="bottom",
        zorder=26,
    )

    # Compact basemap attribution in bottom-right corner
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


def _draw_named_waypoints(
    ax: Any,
    waypoints: list[dict],
    bounds: tuple[float, float, float, float],
    panel_w_px: int = 1450,
    panel_h_px: int = 800,
    gnis_features: list[dict] | None = None,
    avoid_boxes_px: list[tuple[float, float, float, float]] | None = None,
    max_labels: int = 14,
) -> list[tuple[float, float, float, float]]:
    """Plot prominent user waypoints and USGS GNIS geographic feature names with collision avoidance.

    User waypoints (``data/waypoints.csv`` and GPX ``<wpt>``) always take top
    priority, followed by GNIS summits/buttes/points, springs/rapids/falls,
    valleys/basins/ridges, and historic camps. Every label avoids overlapping
    HUD corners, Start/Stop dots, placed photo pin badges, and other labels.
    """
    import matplotlib.patheffects as pe

    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)

    # Combine user waypoints (priority 0) with GNIS features (priority 1..4)
    candidates: list[dict] = []
    for w in waypoints:
        name = str(w.get("name") or "").strip()
        if name:
            candidates.append(
                {
                    "name": name,
                    "lat": w["lat"],
                    "lon": w["lon"],
                    "category": "waypoint",
                    "priority": 0,
                }
            )
    for gf in (gnis_features or []):
        candidates.append(gf)

    candidates.sort(key=lambda item: (item["priority"], item["name"].lower()))

    # Protect HUD corners + any caller-supplied photo-badge/endpoint boxes
    occupied: list[tuple[float, float, float, float]] = [
        (0.0, panel_h_px - 92.0, min(panel_w_px * 0.30, 350.0), float(panel_h_px)),
        (panel_w_px - 102.0, 0.0, float(panel_w_px), 112.0),
        (panel_w_px - 440.0, panel_h_px - 36.0, float(panel_w_px), float(panel_h_px)),
    ]
    if avoid_boxes_px:
        occupied.extend(avoid_boxes_px)

    margin_x = 18.0
    margin_y = 14.0
    seen: set[str] = set()
    placed_boxes: list[tuple[float, float, float, float]] = []
    placed_count = 0

    for feat in candidates:
        if placed_count >= max_labels:
            break
        name = feat["name"]
        key = name.lower()
        if key in seen:
            continue

        mx, my = lonlat_to_mercator(feat["lon"], feat["lat"])
        if not (xmin <= mx <= xmax and ymin <= my <= ymax):
            continue

        px = (mx - xmin) / span_x * panel_w_px
        py = (ymax - my) / span_y * panel_h_px
        if not (margin_x <= px <= panel_w_px - margin_x and margin_y <= py <= panel_h_px - margin_y):
            continue

        cat = feat.get("category", "landform")
        is_water = cat in {"water", "stream"}
        has_marker = cat in {"waypoint", "peak", "water", "cultural"}
        font_sz = 8.4 if cat in {"waypoint", "peak"} else 7.8
        est_hw = max(24.0, len(name) * (font_sz * 0.40) + 6.0)
        est_hh = font_sz * 0.85 + 3.0

        # Candidate label anchor offsets in screen pixels (dx, dy, ha, va)
        if has_marker:
            offsets = [
                (0.0, -(est_hh + 7.0), "center", "bottom"),
                (0.0, +(est_hh + 7.0), "center", "top"),
                (+(est_hw + 9.0), 0.0, "left", "center"),
                (-(est_hw + 9.0), 0.0, "right", "center"),
            ]
        else:
            offsets = [
                (0.0, 0.0, "center", "center"),
                (0.0, -(est_hh + 6.0), "center", "bottom"),
                (0.0, +(est_hh + 6.0), "center", "top"),
            ]

        chosen = None
        for dx, dy, ha, va in offsets:
            lx = px + dx
            ly = py + dy
            if ha == "left":
                bx0, bx1 = lx, lx + 2.0 * est_hw
            elif ha == "right":
                bx0, bx1 = lx - 2.0 * est_hw, lx
            else:
                bx0, bx1 = lx - est_hw, lx + est_hw

            if va == "bottom":
                by0, by1 = ly - 2.0 * est_hh, ly
            elif va == "top":
                by0, by1 = ly, ly + 2.0 * est_hh
            else:
                by0, by1 = ly - est_hh, ly + est_hh

            box = (bx0, by0, bx1, by1)
            if bx0 < margin_x or bx1 > panel_w_px - margin_x or by0 < margin_y or by1 > panel_h_px - margin_y:
                continue
            if any(_boxes_overlap(box, ob, pad=4.0) for ob in occupied):
                continue
            chosen = (lx, ly, ha, va, box)
            break

        if chosen is None:
            continue

        lx, ly, ha, va, box = chosen
        seen.add(key)
        occupied.append(box)
        placed_boxes.append(box)
        if has_marker:
            m_box = (px - 7.0, py - 7.0, px + 7.0, py + 7.0)
            occupied.append(m_box)
            placed_boxes.append(m_box)
        placed_count += 1

        # Project text pixel position back into Web Mercator data coordinates
        text_mx = xmin + (lx / panel_w_px) * span_x
        text_my = ymax - (ly / panel_h_px) * span_y

        if cat == "waypoint":
            ax.scatter([mx], [my], marker="^", s=44, facecolor="#F8FAFC", edgecolor="#0F172A", linewidth=1.1, zorder=11)
            txt_color = "#FFFFFF"
            font_style = "normal"
        elif cat == "peak":
            ax.scatter([mx], [my], marker="^", s=38, facecolor="#FEF08A", edgecolor="#0F172A", linewidth=1.1, zorder=11)
            txt_color = "#F8FAFC"
            font_style = "normal"
        elif is_water:
            if cat == "water":
                ax.scatter([mx], [my], marker="o", s=26, facecolor="#38BDF8", edgecolor="#0F172A", linewidth=1.0, zorder=11)
            txt_color = "#7DD3FC"
            font_style = "italic"
        elif cat == "cultural":
            ax.scatter([mx], [my], marker="D", s=26, facecolor="#FDE68A", edgecolor="#0F172A", linewidth=1.0, zorder=11)
            txt_color = "#FEF3C7"
            font_style = "normal"
        else:
            txt_color = "#F1F5F9"
            font_style = "italic"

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


def _draw_offline_grid_fallback(ax: Any, bounds: tuple[float, float, float, float]) -> None:
    """Draw a subtle dark cartographic grid when basemap tiles are unavailable."""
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




def _draw_elevation_panel(
    ax: Any,
    gpx: dict,
    cfg: CairnConfig,
    highlight_unit: dict | None = None,
    overview_units: list[dict] | None = None,
) -> None:
    """Render the paired full-day smoothed elevation profile strip."""
    import matplotlib.ticker as mticker

    miles, eles = _compute_smoothed_elevation_series(gpx, cfg.telemetry.ele_smooth_window)
    ax.set_facecolor(PANEL_BG_HEX)
    for spine in ax.spines.values():
        spine.set_color(BORDER_HEX)
        spine.set_linewidth(0.9)

    if not miles or not eles:
        ax.text(0.5, 0.5, "No GPX elevation data", color=TEXT_MUTED_HEX, ha="center", va="center", transform=ax.transAxes)
        return

    ymin = min(eles)
    ymax = max(eles)
    yrange = max(120.0, ymax - ymin)
    y_lo = ymin - yrange * 0.14
    y_hi = ymax + yrange * 0.18

    is_breadcrumb = is_breadcrumb_gpx(gpx)
    ele_ls = (0, (4.0, 3.0)) if is_breadcrumb else "-"

    # Base full-day elevation curve & subtle fill
    ax.fill_between(miles, y_lo, eles, color="#64748B", alpha=0.14 if is_breadcrumb else 0.22, zorder=2)
    ax.plot(miles, eles, color="#94A3B8", linewidth=1.6, linestyle=ele_ls, zorder=3)
    if is_breadcrumb:
        ax.scatter(miles, eles, s=16, facecolor="#CBD5E1", edgecolor="#0F172A", linewidth=0.6, zorder=3.5)

    if overview_units is not None:
        # Shade each active story unit band with alternating colors matching the overview map
        for idx, u in enumerate(overview_units):
            color = OVERVIEW_UNIT_PALETTE[idx % len(OVERVIEW_UNIT_PALETTE)]
            unit_num = f"{idx + 1:02d}"
            if u["is_offsite"]:
                continue
            if u["is_stationary"]:
                m_pt = u["mile_start"]
                ax.axvline(m_pt, color=color, linestyle="--", linewidth=1.2, alpha=0.85, zorder=4)
                ax.text(
                    m_pt,
                    y_hi - yrange * 0.04,
                    unit_num,
                    color=color,
                    fontsize=7.2,
                    fontweight="bold",
                    ha="center",
                    va="top",
                    bbox={"facecolor": "#0F172A", "edgecolor": color, "alpha": 0.85, "pad": 1.2, "lw": 0.7},
                    zorder=7,
                )
            else:
                ms, me = u["mile_start"], u["mile_end"]
                ax.axvspan(ms, me, color=color, alpha=0.16, zorder=1)
                seg_m = [m for m in miles if ms <= m <= me]
                seg_e = [e for m, e in zip(miles, eles) if ms <= m <= me]
                if len(seg_m) >= 2:
                    ax.plot(seg_m, seg_e, color=color, linewidth=2.4 if is_breadcrumb else 2.6, linestyle=ele_ls, zorder=5)
                ax.text(
                    0.5 * (ms + me),
                    y_hi - yrange * 0.04,
                    unit_num,
                    color=color,
                    fontsize=7.4,
                    fontweight="bold",
                    ha="center",
                    va="top",
                    bbox={"facecolor": "#0F172A", "edgecolor": color, "alpha": 0.85, "pad": 1.2, "lw": 0.7},
                    zorder=7,
                )

    elif highlight_unit is not None and not highlight_unit["is_offsite"]:
        hl_color = cfg.maps.track_highlight_color
        if highlight_unit["is_stationary"]:
            m_pt = highlight_unit["mile_start"]
            e_pt = highlight_unit["ele_start"] if highlight_unit["ele_start"] is not None else eles[-1]
            ax.axvline(m_pt, color=hl_color, linestyle="--", linewidth=1.6, zorder=4)
            ax.scatter([m_pt], [e_pt], s=55, facecolor=hl_color, edgecolor="#FFFFFF", linewidth=1.4, zorder=6)
            ax.text(
                m_pt,
                y_hi - yrange * 0.05,
                f" {highlight_unit['unit_id']} ({highlight_unit['phase_str']})",
                color=hl_color,
                fontsize=8.0,
                fontweight="bold",
                ha="right" if m_pt > miles[-1] * 0.75 else "left",
                va="top",
                zorder=7,
            )
        else:
            ms, me = highlight_unit["mile_start"], highlight_unit["mile_end"]
            ax.axvspan(ms, me, color=hl_color, alpha=0.22, zorder=1)
            seg_m = [m for m in miles if ms <= m <= me]
            seg_e = [e for m, e in zip(miles, eles) if ms <= m <= me]
            if len(seg_m) >= 2:
                ax.fill_between(seg_m, y_lo, seg_e, color=hl_color, alpha=0.18 if is_breadcrumb else 0.25, zorder=3)
                ax.plot(seg_m, seg_e, color=hl_color, linewidth=2.6 if is_breadcrumb else 3.0, linestyle=ele_ls, zorder=5)
                ax.scatter(
                    [seg_m[0], seg_m[-1]],
                    [seg_e[0], seg_e[-1]],
                    s=34,
                    facecolor=[START_PIN_HEX, END_PIN_HEX],
                    edgecolor="#FFFFFF",
                    linewidth=1.0,
                    zorder=6,
                )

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
        f"{ele_prefix}  (Total {gpx['total_mi']:.2f} mi  |  "
        f"+{gpx['total_gain_ft']:,.0f} / -{gpx['total_loss_ft']:,.0f} ft smoothed)",
        color=TEXT_MUTED_HEX,
        fontsize=8.5,
        loc="left",
        pad=4,
    )


def _save_figure_jpeg(fig: Any, out_path: Path, dpi: int, jpeg_quality: int) -> None:
    """Render a Matplotlib figure to an optimized JPEG via Pillow."""
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, facecolor=fig.get_facecolor())
    buf.seek(0)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(buf) as im:
        im.convert("RGB").save(out_path, format="JPEG", quality=jpeg_quality, optimize=True)


# =============================================================================
# Map Card Renderers (Day Overview + Zoomed Story Unit)
# =============================================================================

def render_day_overview_map(
    day_plan: dict,
    prepared_units: list[dict],
    waypoints: list[dict],
    preset: BasemapPreset,
    out_path: Path,
    cfg: CairnConfig,
    offline: bool = False,
) -> None:
    """Render ``DayXX_overview_map.jpg`` showing the full day's route & unit Start/Stop pins."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.patheffects as pe
    import matplotlib.pyplot as plt
    from matplotlib.gridspec import GridSpec

    gpx = day_plan["gpx"]
    pts = gpx["points"]
    if not pts:
        return

    mp = cfg.maps
    tz_lbl = cfg.trip.tz_label
    fig_w_in = mp.width_px / mp.dpi
    fig_h_in = mp.height_px / mp.dpi

    fig = plt.figure(figsize=(fig_w_in, fig_h_in), dpi=mp.dpi, facecolor=CARD_BG_HEX)
    if mp.include_elevation_profile:
        gs = GridSpec(2, 1, figure=fig, height_ratios=[0.74, 0.26], hspace=0.15, left=0.06, right=0.98, top=0.840, bottom=0.06)
        ax_map = fig.add_subplot(gs[0])
        ax_ele = fig.add_subplot(gs[1])
    else:
        gs = GridSpec(1, 1, figure=fig, left=0.04, right=0.98, top=0.840, bottom=0.04)
        ax_map = fig.add_subplot(gs[0])
        ax_ele = None

    # Determine map panel pixel geometry for exact Web Mercator aspect ratio
    pos = ax_map.get_position()
    panel_w_px = max(300, int(round(pos.width * mp.width_px)))
    panel_h_px = max(200, int(round(pos.height * mp.height_px)))

    track_lonlat = [(p["lon"], p["lat"]) for p in pts]
    bounds = compute_framed_mercator_bounds(
        track_lonlat,
        aspect_w_over_h=panel_w_px / panel_h_px,
        pad_frac=0.14,
        min_span_mi=max(0.5, mp.min_unit_span_mi),
    )

    use_dem_contours = (
        preset_supports_usgs_contours(preset)
        and mp.contour_source == "3dep_dem"
        and mp.contour_mode != "off"
        and mp.contour_opacity > 0.0
    )
    dem_ft = (
        fetch_cached_dem_grid(bounds, panel_w_px, panel_h_px, mp.tile_cache_dir, offline=offline)
        if use_dem_contours
        else None
    )

    basemap_img, had_tiles = fetch_basemap_image(
        preset,
        bounds,
        panel_w_px,
        panel_h_px,
        mp.tile_cache_dir,
        offline=offline,
        is_overview=True,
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
        _draw_offline_grid_fallback(ax_map, bounds)

    contour_polylines = (
        draw_dem_contours(ax_map, dem_ft, bounds, panel_w_px, panel_h_px, cfg, is_overview=True)
        if dem_ft is not None
        else []
    )

    is_breadcrumb = is_breadcrumb_gpx(gpx)

    # Full-day context track (dark casing + bright muted line; dotted in breadcrumb mode)
    tx, ty = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in pts))
    if is_breadcrumb:
        ax_map.plot(tx, ty, color="#0F172A", linewidth=3.4, alpha=0.65, linestyle=(0, (3.0, 3.0)), zorder=3)
        ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=1.6, alpha=0.82, linestyle=(0, (3.0, 3.0)), zorder=4)
    else:
        ax_map.plot(tx, ty, color="#0F172A", linewidth=4.8, alpha=0.85, solid_capstyle="round", zorder=3)
        ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=2.2, alpha=0.9, solid_capstyle="round", zorder=4)

    # Overlay each story unit's track segment & simple Start/Stop annotations.
    # Pre-seed Day Start and Day End so unit badge '01' offsets cleanly beside the green Start dot.
    span_x = xmax - xmin
    span_y = ymax - ymin
    label_anchors: list[tuple[float, float]] = [(tx[0], ty[0]), (tx[-1], ty[-1])]

    for idx, u in enumerate(prepared_units):
        color = OVERVIEW_UNIT_PALETTE[idx % len(OVERVIEW_UNIT_PALETTE)]
        unit_num = f"{idx + 1:02d}"

        if u["is_offsite"]:
            continue

        u_slice = slice_gpx_points_for_unit(gpx, u)
        if len(u_slice) >= 2:
            ux, uy = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in u_slice))
            if is_breadcrumb:
                ax_map.plot(ux, uy, color="#0F172A", linewidth=4.8, alpha=0.78, linestyle=(0, (5.0, 3.5)), zorder=6)
                ax_map.plot(ux, uy, color=color, linewidth=2.6, alpha=0.95, linestyle=(0, (5.0, 3.5)), zorder=7)
                ax_map.scatter(ux, uy, s=18, facecolor=color, edgecolor="#0F172A", linewidth=0.8, zorder=8)
            else:
                ax_map.plot(ux, uy, color="#0F172A", linewidth=6.2, alpha=0.88, solid_capstyle="round", zorder=6)
                ax_map.plot(ux, uy, color=color, linewidth=3.4, alpha=0.98, solid_capstyle="round", zorder=7)
            sx, sy = ux[0], uy[0]
            ex, ey = ux[-1], uy[-1]
            # Subtle Stop tick diamond
            ax_map.scatter([ex], [ey], marker="D", s=34, facecolor=color, edgecolor="#0F172A", linewidth=1.1, zorder=15)
        else:
            lat, lon, _ = u["start_coords"]
            if lat is None or lon is None:
                continue
            sx, sy = lonlat_to_mercator(lon, lat)

        # Deconflict overlapping numbered badges (e.g., stationary camp units near trail end)
        ox, oy = sx, sy
        for attempt in range(8):
            if not any(abs(ox - ax0) < span_x * 0.032 and abs(oy - ay0) < span_y * 0.042 for ax0, ay0 in label_anchors):
                break
            ang = math.radians(45.0 * attempt + 30.0)
            rad_x = span_x * 0.030 * (1 + attempt // 4)
            rad_y = span_y * 0.042 * (1 + attempt // 4)
            ox = sx + math.cos(ang) * rad_x
            oy = sy + math.sin(ang) * rad_y
        label_anchors.append((ox, oy))

        if ox != sx or oy != sy:
            ax_map.plot([sx, ox], [sy, oy], color="#FFFFFF", linewidth=1.0, alpha=0.85, zorder=16)

        badge_shape = "s" if u["is_stationary"] else "o"
        ax_map.scatter([sx], [sy], marker=badge_shape, s=28, facecolor=color, edgecolor="#0F172A", linewidth=1.0, zorder=16)
        ax_map.text(
            ox,
            oy,
            unit_num,
            color="#0F172A",
            fontsize=8.2,
            fontweight="bold",
            ha="center",
            va="center",
            bbox={"boxstyle": "circle,pad=0.26" if not u["is_stationary"] else "round,pad=0.22", "facecolor": color, "edgecolor": "#0F172A", "linewidth": 1.3},
            zorder=18,
        )

    # Prominent Day Start & Day End indicators
    ax_map.scatter([tx[0]], [ty[0]], s=90, facecolor=START_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
    ax_map.scatter([tx[-1]], [ty[-1]], s=90, facecolor=END_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)

    gnis_feats = fetch_gnis_features(bounds, mp.tile_cache_dir, offline=offline) if mp.show_gnis_features else []
    ov_avoid: list[tuple[float, float, float, float]] = [
        ((ax0 - xmin) / span_x * panel_w_px - 18.0, (ymax - ay0) / span_y * panel_h_px - 18.0,
         (ax0 - xmin) / span_x * panel_w_px + 18.0, (ymax - ay0) / span_y * panel_h_px + 18.0)
        for ax0, ay0 in label_anchors
    ]
    wpt_boxes = _draw_named_waypoints(
        ax_map,
        waypoints,
        bounds,
        panel_w_px=panel_w_px,
        panel_h_px=panel_h_px,
        gnis_features=gnis_feats,
        avoid_boxes_px=ov_avoid,
        max_labels=16,
    )
    if contour_polylines:
        ov_track_px = [
            ((mx0 - xmin) / span_x * panel_w_px, (ymax - my0) / span_y * panel_h_px)
            for mx0, my0 in zip(tx, ty)
        ]
        draw_dynamic_contour_labels(
            ax_map,
            contour_polylines,
            bounds,
            panel_w_px=panel_w_px,
            panel_h_px=panel_h_px,
            avoid_boxes_px=ov_avoid + wpt_boxes,
            track_pts_px=ov_track_px,
            cfg=cfg,
            is_overview=True,
        )
    _draw_scale_bar_and_north_arrow(ax_map, bounds, preset.attribution)

    ax_map.set_xlim(xmin, xmax)
    ax_map.set_ylim(ymin, ymax)
    ax_map.set_aspect("equal", adjustable="box")
    ax_map.set_xticks([])
    ax_map.set_yticks([])
    for spine in ax_map.spines.values():
        spine.set_color(BORDER_HEX)
        spine.set_linewidth(1.0)

    # Top Header Banner
    net_ele = (
        gpx["end_ele_ft"] - gpx["start_ele_ft"]
        if (gpx["start_ele_ft"] is not None and gpx["end_ele_ft"] is not None)
        else 0.0
    )
    total_items = sum(u["kept_count"] for u in prepared_units)
    from matplotlib.lines import Line2D

    fig.text(
        0.04,
        0.968,
        f"Day {day_plan['day_num']:02d} Overview — {gpx['route_title']}",
        color=TEXT_PRIMARY_HEX,
        fontsize=14.5,
        fontweight="bold",
        ha="left",
        va="top",
    )
    fig.text(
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

    # Dedicated color-coded legend row cleanly below the subtitle (never overlaps telemetry)
    ov_handles = [
        Line2D([0], [0], marker="o", color="none", markerfacecolor=START_PIN_HEX, markeredgecolor="#FFFFFF", markeredgewidth=1.2, markersize=7.5, label="Day Start"),
        Line2D([0], [0], marker="o", color="none", markerfacecolor=END_PIN_HEX, markeredgecolor="#FFFFFF", markeredgewidth=1.2, markersize=7.5, label="Day End"),
        Line2D([0], [0], marker="o", color="none", markerfacecolor=OVERVIEW_UNIT_PALETTE[0], markeredgecolor="#0F172A", markeredgewidth=1.0, markersize=7.5, label="Unit Start"),
        Line2D([0], [0], marker="D", color="none", markerfacecolor=OVERVIEW_UNIT_PALETTE[0], markeredgecolor="#0F172A", markeredgewidth=1.0, markersize=6.5, label="Unit Stop"),
    ]
    if any(u["is_stationary"] and not u["is_offsite"] for u in prepared_units):
        ov_handles.append(
            Line2D([0], [0], marker="s", color="none", markerfacecolor=CAMP_PIN_HEX, markeredgecolor="#0F172A", markeredgewidth=1.0, markersize=7.0, label="Camp / Night Unit")
        )
    if is_breadcrumb:
        ov_handles.append(
            Line2D([0], [0], color=OVERVIEW_UNIT_PALETTE[0], linewidth=2.4, linestyle=(0, (4.5, 3.0)), label="Photo Breadcrumb (Point-to-Point)")
        )
    fig.legend(
        handles=ov_handles,
        loc="center left",
        bbox_to_anchor=(0.036, 0.874),
        ncol=len(ov_handles),
        frameon=False,
        fontsize=8.3,
        labelcolor="#CBD5E1",
        handletextpad=0.45,
        columnspacing=1.4,
        borderaxespad=0.0,
    )

    if ax_ele is not None:
        _draw_elevation_panel(ax_ele, gpx, cfg, overview_units=prepared_units)

    _save_figure_jpeg(fig, out_path, mp.dpi, mp.jpeg_quality)
    plt.close(fig)


def _estimate_badge_half_size_px(label: str, is_single: bool) -> tuple[float, float]:
    """Estimate rendered screen half-width and half-height (px) of a numbered pin badge."""
    if is_single:
        return 14.0, 14.0
    half_w = max(16.0, 4.8 * len(label) + 9.0)
    return half_w, 12.5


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


def _angular_diff_deg(a: float, b: float) -> float:
    """Return shortest angular distance in degrees ``[0, 180]`` between two bearings."""
    d = abs((a - b) % 360.0)
    return 360.0 - d if d > 180.0 else d


def _point_to_box_dist_px(px: float, py: float, box: tuple[float, float, float, float]) -> float:
    """Return Euclidean pixel distance from point ``(px, py)`` to axis-aligned ``box``."""
    dx = max(box[0] - px, 0.0, px - box[2])
    dy = max(box[1] - py, 0.0, py - box[3])
    return math.hypot(dx, dy)


def _segments_intersect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
) -> bool:
    """Return ``True`` if 2D line segments ``p1-p2`` and ``q1-q2`` strictly cross."""
    def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        """Compute 2D cross-product orientation of three points."""
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    o1 = _orient(p1, p2, q1)
    o2 = _orient(p1, p2, q2)
    o3 = _orient(q1, q2, p1)
    o4 = _orient(q1, q2, p2)
    return (o1 * o2 < 0.0) and (o3 * o4 < 0.0)


def _place_unit_pin_badges(
    clusters: list[PinCluster],
    cluster_wedges: list[tuple[list[tuple[float, float]], bool]],
    bounds: tuple[float, float, float, float],
    panel_w_px: int,
    panel_h_px: int,
    start_px: tuple[float, float] | None,
    end_px: tuple[float, float] | None,
    track_pts_px: list[tuple[float, float]],
) -> list[tuple[float, float, bool, bool]]:
    """Compute displaced, collision-free badge placements ``(badge_mx, badge_my, displaced, on_endpoint)``.

    Displaces **every** numbered photo/video badge off its GPS anchor point with
    a crisp leader line so the active trail line, green Start dot, red Stop dot,
    blue/purple anchor dots, and yellow camera view wedges all remain completely
    unobstructed on every zoomed story-unit map.
    """
    xmin, xmax, ymin, ymax = bounds
    span_x = max(1e-6, xmax - xmin)
    span_y = max(1e-6, ymax - ymin)

    # Pre-seed ALL anchor dots (Start, Stop, and every cluster GPS point) so no
    # displaced badge can ever land on top of another photo's on-track anchor dot.
    obstacles: list[tuple[float, float, float, float]] = []
    if start_px is not None:
        obstacles.append((start_px[0] - 13.0, start_px[1] - 13.0, start_px[0] + 13.0, start_px[1] + 13.0))
    if end_px is not None:
        obstacles.append((end_px[0] - 13.0, end_px[1] - 13.0, end_px[0] + 13.0, end_px[1] + 13.0))
    for cl in clusters:
        obstacles.append((cl.px - 9.5, cl.py - 9.5, cl.px + 9.5, cl.py + 9.5))

    # Avoid HUD boxes: bottom-left scale bar, top-right North arrow, bottom-right attribution
    hud_boxes = [
        (0.0, panel_h_px - 88.0, min(panel_w_px * 0.30, 340.0), float(panel_h_px)),
        (panel_w_px - 96.0, 0.0, float(panel_w_px), 106.0),
        (panel_w_px - 420.0, panel_h_px - 34.0, float(panel_w_px), float(panel_h_px)),
    ]

    if len(track_pts_px) > 100:
        step = max(1, len(track_pts_px) // 100)
        sampled_track = track_pts_px[::step]
    else:
        sampled_track = track_pts_px

    def _px_to_merc(px: float, py: float) -> tuple[float, float]:
        """Convert figure pixel coordinates into Web Mercator ``(x, y)`` meters."""
        mx = xmin + (px / panel_w_px) * span_x
        my = ymax - (py / panel_h_px) * span_y
        return mx, my

    placements: list[tuple[float, float, bool, bool]] = []
    placed_leaders: list[tuple[tuple[float, float], tuple[float, float]]] = []
    margin_x = 24.0
    margin_y = 20.0

    for cl, (wedges, _is_halo) in zip(clusters, cluster_wedges):
        lbl = cl.label
        is_single = len(cl.indices) == 1 and len(lbl) <= 2
        hw, hh = _estimate_badge_half_size_px(lbl, is_single)

        on_endpoint = False
        if start_px is not None and math.hypot(cl.px - start_px[0], cl.py - start_px[1]) <= 14.0:
            on_endpoint = True
        if end_px is not None and math.hypot(cl.px - end_px[0], cl.py - end_px[1]) <= 14.0:
            on_endpoint = True

        # Search 16 compass angles x 3 rings for the cleanest displaced callout position
        best_score = float("inf")
        best_px = (cl.px, cl.py)
        base_r = max(34.0, hw + 17.0)
        radii = (base_r, base_r + 18.0, base_r + 38.0)

        for r_idx, rad in enumerate(radii):
            for k in range(16):
                compass_deg = k * 22.5
                ang_rad = math.radians(compass_deg)
                # Screen coordinates: +x = East (+sin), -y = North (-cos)
                cx = cl.px + math.sin(ang_rad) * rad
                cy = cl.py - math.cos(ang_rad) * rad
                cand_box = (cx - hw, cy - hh, cx + hw, cy + hh)

                score = r_idx * 6.0  # Mild preference for tight, readable leader lines

                if (
                    cand_box[0] < margin_x
                    or cand_box[2] > panel_w_px - margin_x
                    or cand_box[1] < margin_y
                    or cand_box[3] > panel_h_px - margin_y
                ):
                    score += 5000.0

                for ob in obstacles:
                    if _boxes_overlap(cand_box, ob, pad=4.0):
                        score += 2000.0
                for hb in hud_boxes:
                    if _boxes_overlap(cand_box, hb, pad=3.0):
                        score += 1200.0

                # Prevent crossing leader lines between nearby switchback callouts
                cand_seg = ((cl.px, cl.py), (cx, cy))
                for l_start, l_end in placed_leaders:
                    if _segments_intersect(cand_seg[0], cand_seg[1], l_start, l_end):
                        score += 650.0

                # Step cleanly off the trail polyline (measured to full badge box edges)
                if sampled_track:
                    min_edge_d = min(_point_to_box_dist_px(tx0, ty0, cand_box) for tx0, ty0 in sampled_track)
                    if min_edge_d < 12.0:
                        score += (12.0 - min_edge_d) * 14.0

                # Prefer stepping behind/away from this cluster's own yellow camera view wedges
                for w_center, w_sweep in wedges:
                    ang_sep = _angular_diff_deg(compass_deg, w_center)
                    if ang_sep < (w_sweep / 2.0 + 20.0):
                        score += 55.0

                if score < best_score:
                    best_score = score
                    best_px = (cx, cy)

        bx, by = _px_to_merc(best_px[0], best_px[1])
        placed_box = (best_px[0] - hw, best_px[1] - hh, best_px[0] + hw, best_px[1] + hh)
        obstacles.append(placed_box)
        placed_leaders.append(((cl.px, cl.py), best_px))
        placements.append((bx, by, True, on_endpoint))

    return placements


def render_unit_map(
    day_plan: dict,
    unit: dict,
    waypoints: list[dict],
    preset: BasemapPreset,
    out_path: Path,
    cfg: CairnConfig,
    offline: bool = False,
) -> tuple[int, int]:
    """Render zoomed ``DayXX_YY_map.jpg`` with clustered pins and 3-tier FOV wedges.

    Returns:
        Tuple ``(num_clusters, num_wedges)`` for console reporting.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.gridspec import GridSpec
    from matplotlib.patches import Circle, Wedge

    gpx = day_plan["gpx"]
    pts = gpx["points"]
    mp = cfg.maps
    tz_lbl = cfg.trip.tz_label

    fig_w_in = mp.width_px / mp.dpi
    fig_h_in = mp.height_px / mp.dpi

    fig = plt.figure(figsize=(fig_w_in, fig_h_in), dpi=mp.dpi, facecolor=CARD_BG_HEX)
    if mp.include_elevation_profile and not unit["is_offsite"]:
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

    u_slice = slice_gpx_points_for_unit(gpx, unit)
    plottable = unit["plottable_items"]

    # Gather framing coordinates: active unit track slice + plotted pin locations
    frame_pts: list[tuple[float, float]] = [(p["lon"], p["lat"]) for p in u_slice]
    frame_pts.extend((it["pin_lon"], it["pin_lat"]) for it in plottable)
    if not frame_pts:
        lat, lon, _ = unit["start_coords"]
        if lat is not None and lon is not None:
            frame_pts.append((lon, lat))
        elif pts:
            frame_pts.extend((p["lon"], p["lat"]) for p in pts)

    bounds = compute_framed_mercator_bounds(
        frame_pts,
        aspect_w_over_h=panel_w_px / panel_h_px,
        pad_frac=0.24,
        min_span_mi=mp.min_unit_span_mi,
    )

    use_dem_contours = (
        preset_supports_usgs_contours(preset)
        and mp.contour_source == "3dep_dem"
        and mp.contour_mode != "off"
        and mp.contour_opacity > 0.0
    )
    dem_ft = (
        fetch_cached_dem_grid(bounds, panel_w_px, panel_h_px, mp.tile_cache_dir, offline=offline)
        if use_dem_contours
        else None
    )

    basemap_img, had_tiles = fetch_basemap_image(
        preset,
        bounds,
        panel_w_px,
        panel_h_px,
        mp.tile_cache_dir,
        offline=offline,
        is_overview=False,
        contour_mode=mp.contour_mode,
        contour_color=mp.contour_color,
        contour_casing=mp.contour_casing,
        contour_casing_opacity=mp.contour_casing_opacity,
        contour_opacity=mp.contour_opacity,
        contour_max_density=mp.contour_max_density,
        skip_raster_contours=(dem_ft is not None),
    )
    xmin, xmax, ymin, ymax = bounds
    span_x = xmax - xmin
    span_y = ymax - ymin

    if had_tiles:
        ax_map.imshow(basemap_img, extent=(xmin, xmax, ymin, ymax), origin="upper", interpolation="bilinear", zorder=0)
    else:
        _draw_offline_grid_fallback(ax_map, bounds)

    contour_polylines = (
        draw_dem_contours(ax_map, dem_ft, bounds, panel_w_px, panel_h_px, cfg, is_overview=False)
        if dem_ft is not None
        else []
    )

    is_breadcrumb = is_breadcrumb_gpx(gpx)

    # 1. Muted full-day context track beneath the zoomed view
    context_pts_px: list[tuple[float, float]] = []
    if pts and not unit["is_offsite"]:
        tx, ty = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in pts))
        if is_breadcrumb:
            ax_map.plot(tx, ty, color="#0F172A", linewidth=3.4, alpha=0.55, linestyle=(0, (2.0, 3.5)), zorder=3)
            ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=1.6, alpha=0.70, linestyle=(0, (2.0, 3.5)), zorder=4)
        else:
            ax_map.plot(tx, ty, color="#0F172A", linewidth=4.6, alpha=0.70, solid_capstyle="round", zorder=3)
            ax_map.plot(tx, ty, color=mp.track_context_color, linewidth=2.0, alpha=0.80, linestyle="--", zorder=4)
        context_pts_px = [
            ((mx0 - xmin) / span_x * panel_w_px, (ymax - my0) / span_y * panel_h_px)
            for mx0, my0 in zip(tx, ty)
            if xmin <= mx0 <= xmax and ymin <= my0 <= ymax
        ]

    # 2. Highlighted active story-unit track segment + prominent Start/Stop dots
    start_px: tuple[float, float] | None = None
    end_px: tuple[float, float] | None = None
    track_pts_px: list[tuple[float, float]] = []

    if len(u_slice) >= 2:
        ux, uy = zip(*(lonlat_to_mercator(p["lon"], p["lat"]) for p in u_slice))
        if is_breadcrumb:
            ax_map.plot(ux, uy, color="#0F172A", linewidth=5.4, alpha=0.82, linestyle=(0, (5.5, 3.5)), zorder=6)
            ax_map.plot(ux, uy, color=mp.track_highlight_color, linewidth=3.0, alpha=0.96, linestyle=(0, (5.5, 3.5)), zorder=7)
        else:
            ax_map.plot(ux, uy, color="#0F172A", linewidth=7.2, alpha=0.90, solid_capstyle="round", zorder=6)
            ax_map.plot(ux, uy, color=mp.track_highlight_color, linewidth=4.0, alpha=0.98, solid_capstyle="round", zorder=7)
        # Prominent Start/Stop markers sitting cleanly on the track ends above the camera wedges
        ax_map.scatter([ux[0]], [uy[0]], s=96, facecolor=START_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
        ax_map.scatter([ux[-1]], [uy[-1]], s=96, facecolor=END_PIN_HEX, edgecolor="#FFFFFF", linewidth=1.8, zorder=19)
        start_px = ((ux[0] - xmin) / span_x * panel_w_px, (ymax - uy[0]) / span_y * panel_h_px)
        end_px = ((ux[-1] - xmin) / span_x * panel_w_px, (ymax - uy[-1]) / span_y * panel_h_px)
        track_pts_px = [
            ((mx0 - xmin) / span_x * panel_w_px, (ymax - my0) / span_y * panel_h_px)
            for mx0, my0 in zip(ux, uy)
        ]
    elif unit["is_stationary"] and not unit["is_offsite"]:
        lat, lon, _ = unit["start_coords"]
        if lat is not None and lon is not None:
            cx, cy = lonlat_to_mercator(lon, lat)
            ax_map.scatter([cx], [cy], s=180, facecolor="none", edgecolor=CAMP_PIN_HEX, linewidth=2.6, zorder=8)
        track_pts_px = context_pts_px

    # 3. Screen-space clustered photo/video pins + angularly merged camera-facing FOV wedges
    clusters = cluster_pins_screen_space(plottable, bounds, panel_w_px, panel_h_px, mp.pin_cluster_px)
    cluster_wedges = [merge_cluster_wedges(cl.bearings) for cl in clusters]
    badge_placements = _place_unit_pin_badges(
        clusters=clusters,
        cluster_wedges=cluster_wedges,
        bounds=bounds,
        panel_w_px=panel_w_px,
        panel_h_px=panel_h_px,
        start_px=start_px,
        end_px=end_px,
        track_pts_px=track_pts_px,
    )

    mpp_x = span_x / panel_w_px
    wedge_radius_m = 46.0 * mpp_x
    halo_radius_m = 34.0 * mpp_x
    total_wedges = 0

    for cl, (wedges, is_halo), (bx, by, displaced, on_endpoint) in zip(clusters, cluster_wedges, badge_placements):
        # Camera view wedges stay strictly anchored at the true GPS point (cl.mx, cl.my)
        if is_halo:
            total_wedges += 1
            ax_map.add_patch(
                Circle(
                    (cl.mx, cl.my),
                    radius=halo_radius_m,
                    facecolor=mp.wedge_color,
                    edgecolor="#0F172A",
                    alpha=0.32,
                    linewidth=1.1,
                    linestyle="--",
                    zorder=13,
                )
            )
        else:
            for center_deg, sweep_deg in wedges:
                total_wedges += 1
                math_center = (90.0 - center_deg) % 360.0
                hw = sweep_deg / 2.0
                ax_map.add_patch(
                    Wedge(
                        (cl.mx, cl.my),
                        r=wedge_radius_m,
                        theta1=math_center - hw,
                        theta2=math_center + hw,
                        facecolor=mp.wedge_color,
                        edgecolor="#0F172A",
                        alpha=0.44,
                        linewidth=1.1,
                        zorder=13,
                    )
                )
                if sweep_deg <= 75.0:
                    rad_ang = math.radians(math_center)
                    tip_x = cl.mx + math.cos(rad_ang) * wedge_radius_m * 0.96
                    tip_y = cl.my + math.sin(rad_ang) * wedge_radius_m * 0.96
                    ax_map.plot(
                        [cl.mx, tip_x],
                        [cl.my, tip_y],
                        color="#FEF08A",
                        linewidth=1.5,
                        alpha=0.92,
                        zorder=14,
                    )

        # Draw crisp dark-cased white leader line & on-track anchor dot for every displaced badge
        pin_fill = mp.pin_video_color if cl.has_video else mp.pin_photo_color
        if displaced:
            ax_map.plot([cl.mx, bx], [cl.my, by], color="#0F172A", linewidth=2.6, alpha=0.85, zorder=17)
            ax_map.plot([cl.mx, bx], [cl.my, by], color="#FFFFFF", linewidth=1.2, alpha=0.95, zorder=18)
            if not on_endpoint:
                ax_map.scatter([cl.mx], [cl.my], s=54, facecolor=pin_fill, edgecolor="#FFFFFF", linewidth=1.4, zorder=19)

        # Draw compact numbered badge at its collision-free position (bx, by)
        lbl = cl.label
        is_single = len(cl.indices) == 1 and len(lbl) <= 2
        box_style = "circle,pad=0.28" if is_single else "round,pad=0.26,rounding_size=0.45"
        ax_map.text(
            bx,
            by,
            lbl,
            color="#FFFFFF",
            fontsize=8.2 if len(lbl) <= 4 else 7.4,
            fontweight="bold",
            ha="center",
            va="center",
            bbox={"boxstyle": box_style, "facecolor": pin_fill, "edgecolor": "#FFFFFF", "linewidth": 1.4},
            zorder=20,
        )

    gnis_feats = fetch_gnis_features(bounds, mp.tile_cache_dir, offline=offline) if mp.show_gnis_features else []
    unit_avoid: list[tuple[float, float, float, float]] = []
    if start_px is not None:
        unit_avoid.append((start_px[0] - 15.0, start_px[1] - 15.0, start_px[0] + 15.0, start_px[1] + 15.0))
    if end_px is not None:
        unit_avoid.append((end_px[0] - 15.0, end_px[1] - 15.0, end_px[0] + 15.0, end_px[1] + 15.0))
    for cl, (bx, by, _disp, _on_ep) in zip(clusters, badge_placements):
        unit_avoid.append((cl.px - 12.0, cl.py - 12.0, cl.px + 12.0, cl.py + 12.0))
        bpx = (bx - xmin) / span_x * panel_w_px
        bpy = (ymax - by) / span_y * panel_h_px
        lbl_i = cl.label
        hw_i, hh_i = _estimate_badge_half_size_px(lbl_i, len(cl.indices) == 1 and len(lbl_i) <= 2)
        unit_avoid.append((bpx - hw_i - 4.0, bpy - hh_i - 4.0, bpx + hw_i + 4.0, bpy + hh_i + 4.0))
    wpt_boxes = _draw_named_waypoints(
        ax_map,
        waypoints,
        bounds,
        panel_w_px=panel_w_px,
        panel_h_px=panel_h_px,
        gnis_features=gnis_feats,
        avoid_boxes_px=unit_avoid,
        max_labels=10,
    )
    if contour_polylines:
        draw_dynamic_contour_labels(
            ax_map,
            contour_polylines,
            bounds,
            panel_w_px=panel_w_px,
            panel_h_px=panel_h_px,
            avoid_boxes_px=unit_avoid + wpt_boxes,
            track_pts_px=track_pts_px,
            cfg=cfg,
            is_overview=False,
        )
    _draw_scale_bar_and_north_arrow(ax_map, bounds, preset.attribution)

    ax_map.set_xlim(xmin, xmax)
    ax_map.set_ylim(ymin, ymax)
    ax_map.set_aspect("equal", adjustable="box")
    ax_map.set_xticks([])
    ax_map.set_yticks([])
    for spine in ax_map.spines.values():
        spine.set_color(BORDER_HEX)
        spine.set_linewidth(1.0)

    # Top Header Banner
    title_text = f"{unit['unit_id']} — {unit['title']}" if unit["title"] else f"{unit['unit_id']} — {gpx['route_title']}"
    if len(title_text) > 84:
        title_text = title_text[:81] + "..."

    mile_str = (
        f"{unit['mile_start']:.2f}–{unit['mile_end']:.2f} mi"
        if unit["mile_span"] >= 0.01
        else f"{unit['mile_start']:.2f} mi ({unit['phase_str']})"
    )
    if unit["is_offsite"]:
        mile_str = f"Off-site (~{unit['max_offsite_mi']:.1f} mi from track)"

    ele_str = ""
    if unit["ele_start"] is not None and unit["ele_end"] is not None:
        if abs(unit["ele_end"] - unit["ele_start"]) >= 15:
            ele_str = f"  |  {unit['ele_start']:,.0f} → {unit['ele_end']:,.0f} ft"
        else:
            ele_str = f"  |  {unit['ele_start']:,.0f} ft"
        if unit["net_ele_end"] is not None:
            ele_str += f" (net {unit['net_ele_end']:+,.0f} ft)"

    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    fig.text(0.04, 0.968, title_text, color=TEXT_PRIMARY_HEX, fontsize=14.0, fontweight="bold", ha="left", va="top")
    fig.text(
        0.04,
        0.924,
        f"{day_plan['date_str']}  |  {unit['time_start']:%H:%M}–{unit['time_end']:%H:%M} {tz_lbl} ({unit['duration_str']})  |  "
        f"{unit['kept_count']} items  |  Mile {mile_str}{ele_str}",
        color=TEXT_MUTED_HEX,
        fontsize=9.2,
        ha="left",
        va="top",
    )

    # Dedicated color-coded legend row cleanly below the subtitle (never overlaps telemetry)
    unit_handles: list[Any] = []
    if len(u_slice) >= 2:
        if is_breadcrumb:
            unit_handles.append(Line2D([0], [0], color=mp.track_highlight_color, linewidth=2.6, linestyle=(0, (5.0, 3.0)), label="Photo Path (Breadcrumb)"))
        else:
            unit_handles.append(Line2D([0], [0], color=mp.track_highlight_color, linewidth=3.2, label="Unit Track"))
        unit_handles.append(Line2D([0], [0], marker="o", color="none", markerfacecolor=START_PIN_HEX, markeredgecolor="#FFFFFF", markeredgewidth=1.2, markersize=7.5, label="Unit Start"))
        unit_handles.append(Line2D([0], [0], marker="o", color="none", markerfacecolor=END_PIN_HEX, markeredgecolor="#FFFFFF", markeredgewidth=1.2, markersize=7.5, label="Unit Stop"))
    unit_handles.append(
        Line2D([0], [0], marker="o", color="none", markerfacecolor=mp.pin_photo_color, markeredgecolor="#FFFFFF", markeredgewidth=1.1, markersize=7.5, label="Photo Pin")
    )
    if any(cl.has_video for cl in clusters):
        unit_handles.append(
            Line2D([0], [0], marker="o", color="none", markerfacecolor=mp.pin_video_color, markeredgecolor="#FFFFFF", markeredgewidth=1.1, markersize=7.5, label="Incl. Video")
        )
    if total_wedges > 0:
        unit_handles.append(
            Patch(facecolor=mp.wedge_color, edgecolor="#0F172A", alpha=0.80, linewidth=0.9, label="Camera View")
        )
    fig.legend(
        handles=unit_handles,
        loc="center left",
        bbox_to_anchor=(0.036, 0.874),
        ncol=len(unit_handles),
        frameon=False,
        fontsize=8.3,
        labelcolor="#CBD5E1",
        handletextpad=0.45,
        columnspacing=1.4,
        borderaxespad=0.0,
    )

    if ax_ele is not None:
        _draw_elevation_panel(ax_ele, gpx, cfg, highlight_unit=unit)

    _save_figure_jpeg(fig, out_path, mp.dpi, mp.jpeg_quality)
    plt.close(fig)
    return len(clusters), total_wedges




# =============================================================================
# CLI & Orchestration Entry Point
# =============================================================================

def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``maps`` subcommand arguments onto ``parser``."""
    parser.add_argument("--day", nargs="+", help="Day number(s) (e.g., 1 2) or ISO date(s) (e.g., 2026-11-22).")
    parser.add_argument("--unit", nargs="+", help="Specific story-unit ID(s) to render (e.g., Day01_01 Day01_03).")
    parser.add_argument("--all", action="store_true", help="Export all discovered trip days.")
    parser.add_argument("--basemap", type=str, default=None, help=f"Override maps.basemap ({', '.join(BASEMAP_PRESETS.keys())}).")
    parser.add_argument("--contours", choices=("auto", "index", "full", "off"), default=None, help="Override maps.contour_mode.")
    parser.add_argument("--contour-color", type=str, default=None, help="Override maps.contour_color ('#BAE6FD', '#F1F5F9', 'original').")
    parser.add_argument("--contour-source", choices=("3dep_dem", "usgs_raster"), default=None, help="Override maps.contour_source.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--gpx-only", action="store_true", help="Export annotated GPX files only (no matplotlib/tiles).")
    mode_group.add_argument("--maps-only", action="store_true", help="Render map JPEGs only (skip annotated GPX).")
    parser.add_argument("--gpx", action="store_true", help="Also export per-day annotated GPX files for onX Backcountry.")
    parser.add_argument("--combine-gpx", action="store_true", help="Also export combined output/trip_annotated.gpx.")
    parser.add_argument("--no-overview", action="store_true", help="Skip rendering DayXX_overview_map.jpg.")
    parser.add_argument("--no-elevation", action="store_true", help="Omit the bottom elevation profile strip.")
    parser.add_argument("--no-directions", action="store_true", help="Disable Tier 2 caption-parsed camera directions.")
    parser.add_argument("--no-features", action="store_true", help="Disable USGS GNIS geographic feature name labels.")
    arch_group = parser.add_mutually_exclusive_group()
    arch_group.add_argument("--archive-gpx", dest="archive_gpx", action="store_true", default=None, help="Copy each day's source .gpx into _maps/ (off by default).")
    arch_group.add_argument("--no-archive-gpx", dest="archive_gpx", action="store_false", help="Skip copying each day's source .gpx into _maps/.")
    parser.add_argument("--no-sync-output", action="store_true", help="Ignore existing output/<date>/DayXX_YY/ folders.")
    parser.add_argument("--offline", action="store_true", help="Use cached tiles only (never make network requests).")
    parser.add_argument("--dry-run", action="store_true", help="Preview planned outputs without writing files.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI options for annotated map & GPX export."""
    parser = argparse.ArgumentParser(
        description="Render annotated topo map cards and optional onX Backcountry GPX files."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Render annotated map cards and export optional onX Backcountry GPX files."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))

    # Apply per-run CLI overrides onto effective runtime flags
    do_maps = not args.gpx_only
    do_gpx = False if args.maps_only else (args.gpx or args.gpx_only or args.combine_gpx or cfg.annotated_gpx.enabled)
    do_combine_gpx = False if args.maps_only else (args.combine_gpx or (do_gpx and cfg.annotated_gpx.combine_trip_file))
    do_overview = False if (args.no_overview or args.unit) else cfg.maps.include_day_overview
    do_archive_gpx = cfg.maps.archive_source_gpx if args.archive_gpx is None else args.archive_gpx
    do_sync_output = False if args.no_sync_output else cfg.maps.sync_units_from_output

    if (
        args.no_elevation
        or args.no_directions
        or args.no_features
        or args.contours is not None
        or args.contour_color is not None
        or args.contour_source is not None
    ):
        # Build a lightweight copy of cfg.maps with CLI toggles applied
        from dataclasses import replace

        cfg = replace(
            cfg,
            maps=replace(
                cfg.maps,
                show_gnis_features=False if args.no_features else cfg.maps.show_gnis_features,
                contour_source=args.contour_source if args.contour_source is not None else cfg.maps.contour_source,
                contour_mode=args.contours if args.contours is not None else cfg.maps.contour_mode,
                contour_color=args.contour_color if args.contour_color is not None else cfg.maps.contour_color,
                include_elevation_profile=False if args.no_elevation else cfg.maps.include_elevation_profile,
                parse_caption_directions=False if args.no_directions else cfg.maps.parse_caption_directions,
            ),
        )

    preset = resolve_basemap_preset(args.basemap or cfg.maps.basemap)

    if do_maps and not args.dry_run:
        try:
            import matplotlib  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "Map card rendering requires matplotlib. Install it with:\n"
                "  pip install matplotlib\n"
                "(Tip: Run with --gpx-only or --dry-run anytime without matplotlib.)"
            ) from exc

    print("=" * 96)
    print(
        f"CAIRN-LOG :: ANNOTATED MAP & GPX EXPORTER  "
        f"(basemap={preset.name}, contours={cfg.maps.contour_mode}, maps={do_maps}, "
        f"gpx={do_gpx}, archive_gpx={do_archive_gpx}, dry_run={args.dry_run})"
    )
    print("=" * 96)

    day_plans, _ = build_trip_plan(cfg)

    # Load shared waypoints first so disk-synced unit summaries get nearest-waypoint data
    shared_waypoints = load_optional_waypoints(cfg.paths.waypoints_csv)
    for dp in day_plans:
        shared_waypoints.extend(dp["gpx"]["waypoints"])

    # Sync units from existing output/<date>/DayXX_YY/ folders BEFORE --unit filtering
    if do_sync_output:
        for dp in day_plans:
            planned_count = len(dp["units"])
            synced_units, used_disk, differed = sync_day_units_from_output_folders(
                dp, shared_waypoints, cfg
            )
            if used_disk:
                dp["planned_unit_count"] = planned_count
                dp["units"] = synced_units
                dp["synced_from_output"] = True
                dp["synced_differs_from_plan"] = differed

    # Resolve target days (--unit overrides day selection by locating matching days)
    want_units = {u.strip().lower() for u in (args.unit or [])}
    if want_units:
        targets = [
            dp for dp in day_plans
            if any(u["unit_id"].lower() in want_units for u in dp["units"])
        ]
    else:
        targets = select_target_days(day_plans, args.day, args.all, cfg)

    if not targets:
        print("No matching days or story units found.")
        return 1

    # Load descriptions (for polished titles + Tier 2 viewing directions)
    descriptions = load_descriptions_by_unit(cfg)

    combined_tracks: list[Any] = []
    combined_waypoints: list[Any] = []
    maps_written = 0
    gpx_written = 0
    source_gpx_archived = 0

    for dp in targets:
        day_num = dp["day_num"]
        date_str = dp["date_str"]
        maps_subdir = cfg.maps.output_subdir
        out_dir = (cfg.paths.output_dir / date_str / maps_subdir) if maps_subdir else (cfg.paths.output_dir / date_str)

        prepared_all = [
            prepare_unit_for_mapping(u, date_str, descriptions.get(u["unit_id"].lower()), cfg)
            for u in dp["units"]
        ]
        prepared_selected = (
            [u for u in prepared_all if u["unit_id"].lower() in want_units]
            if want_units
            else prepared_all
        )

        unit_src_note = ""
        if dp.get("synced_differs_from_plan"):
            plan_kind = "manual" if dp.get("split_source") == "manual" else "DP"
            unit_src_note = (
                f"; synced from output\\{date_str} "
                f"(planned: {dp['planned_unit_count']} {plan_kind})"
            )
        elif dp.get("split_source") == "manual":
            unit_src_note = "; manual splits"

        print(
            f"\nDAY {day_num:02d} ({date_str}) — {dp['gpx']['route_title']}\n"
            f"  Units      : {len(prepared_selected)} selected (of {len(prepared_all)}{unit_src_note})\n"
            f"  Output dir : {out_dir}"
        )

        # 1. Full-day overview map
        if do_maps and do_overview:
            ov_path = out_dir / f"Day{day_num:02d}_overview_map.jpg"
            if args.dry_run:
                print(f"  [DRY-RUN] overview -> {ov_path}")
            else:
                render_day_overview_map(
                    dp, prepared_all, shared_waypoints, preset, ov_path, cfg, offline=args.offline
                )
                maps_written += 1
                print(f"  [OK] Overview map -> {ov_path.name}")

        # 2. Zoomed per-unit map cards
        if do_maps:
            for u in prepared_selected:
                u_path = out_dir / f"{u['unit_id']}_map.jpg"
                n_pins = len(u["plottable_items"])
                n_dir = sum(1 for it in u["plottable_items"] if it["bearings"])
                if args.dry_run:
                    print(
                        f"  [DRY-RUN] {u['unit_id']} -> {u_path.name} "
                        f"({n_pins} pin items, {n_dir} w/ view direction"
                        f"{', stationary' if u['is_stationary'] else ''})"
                    )
                else:
                    n_cl, n_wg = render_unit_map(
                        dp, u, shared_waypoints, preset, u_path, cfg, offline=args.offline
                    )
                    maps_written += 1
                    print(
                        f"  [OK] {u['unit_id']} -> {u_path.name}  "
                        f"[{n_pins} items -> {n_cl} pin badge(s), {n_wg} view wedge(s)]"
                    )

        # 3. Per-day annotated GPX for onX Backcountry
        if do_gpx:
            day_trks, day_wpts = build_gpx_objects_for_day(dp, prepared_selected, cfg)
            combined_tracks.extend(day_trks)
            combined_waypoints.extend(day_wpts)
            gpx_path = out_dir / f"Day{day_num:02d}_{date_str}_annotated.gpx"
            if args.dry_run:
                print(
                    f"  [DRY-RUN] annotated GPX -> {gpx_path.name} "
                    f"({len(day_trks)} tracks, {len(day_wpts)} waypoints)"
                )
            else:
                write_annotated_gpx_file(
                    day_trks, day_wpts, gpx_path, name=f"Day {day_num:02d} ({date_str}) — {dp['gpx']['route_title']}"
                )
                gpx_written += 1
                print(
                    f"  [OK] Annotated GPX -> {gpx_path.name}  "
                    f"({len(day_trks)} tracks, {len(day_wpts)} waypoints)"
                )

        # 4. Optional opt-in copy of original source GPX track into _maps/
        if do_archive_gpx:
            src_gpx_path: Path = dp["gpx"]["path"]
            archive_dest = out_dir / src_gpx_path.name
            if args.dry_run:
                print(f"  [DRY-RUN] archive source GPX -> {archive_dest.name}")
            else:
                archived = archive_source_gpx(src_gpx_path, out_dir)
                source_gpx_archived += 1
                print(f"  [OK] Archived source GPX -> {archived.name}")

    # 4. Optional combined multi-day master GPX
    if do_combine_gpx and (combined_tracks or combined_waypoints):
        master_path = cfg.paths.output_dir / "trip_annotated.gpx"
        if args.dry_run:
            print(
                f"\n[DRY-RUN] combined GPX -> {master_path} "
                f"({len(combined_tracks)} tracks, {len(combined_waypoints)} waypoints)"
            )
        else:
            write_annotated_gpx_file(
                combined_tracks, combined_waypoints, master_path, name="cairn-log Trip Annotated Tracks"
            )
            gpx_written += 1
            print(
                f"\n[OK] Combined trip GPX -> {master_path}  "
                f"({len(combined_tracks)} tracks, {len(combined_waypoints)} waypoints)"
            )

    if (not args.dry_run) and (maps_written > 0 or gpx_written > 0 or source_gpx_archived > 0):
        snap = save_resolved_config(cfg, command_name="maps")
        print(f"  [OK] config snap -> {snap}")

    print("\n" + "=" * 96)
    if args.dry_run:
        print("SUMMARY: Dry-run complete (zero files written).")
    else:
        archive_note = f", {source_gpx_archived} source GPX file(s) archived" if do_archive_gpx else ""
        print(
            f"SUMMARY: {maps_written} map card(s) rendered, "
            f"{gpx_written} annotated GPX file(s) written{archive_note}."
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.maps``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())