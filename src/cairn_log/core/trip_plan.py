"""
cairn-log :: Unified Trip Media Discovery & DP Story-Unit Segmentation Engine
=============================================================================

Centralizes localized media discovery, day/story-unit alignment, dynamic-programming
story-unit partitioning, ``manual_splits`` override partitioning, and
``output/<date>/DayXX_YY/`` disk folder synchronization so downstream stages never
import each other sideways.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.bearings import resolve_item_bearings
from cairn_log.core.descriptions import StoryUnitDescription
from cairn_log.core.gpx_alignment import load_optional_waypoints
from cairn_log.core.gpx_io import interpolate_gpx, load_gpx_dir_resolved
from cairn_log.core.media_io import extract_media_item
from cairn_log.core.photo_sources import (
    DiscoveredMediaFile,
    MediaScanResult,
    find_filename_collisions,
    flatten_exclude_specs,
    in_date_range,
    match_exclude_pattern,
    scan_media_files,
)
from cairn_log.domain.constants import UNIT_FOLDER_RE
from cairn_log.domain.geo import FT_PER_MI, format_duration, haversine_m, m_to_ft, m_to_mi


@dataclass(frozen=True)
class LocalizedMediaScan:
    """Localized, date-filtered media items grouped by ``YYYY-MM-DD`` local date."""

    scan: MediaScanResult
    items_by_date: dict[str, list[dict[str, Any]]]
    unreadable_files: list[str]
    reassigned_midnight_count: int


def scan_localized_media(photos_path: Path, cfg: CairnConfig) -> LocalizedMediaScan:
    """Scan ``photos_path``, extract timestamps/EXIF, localize to ``cfg.trip.tz``, and group by date."""
    raw_scan = scan_media_files(photos_path, cfg, allow_date_scoped=False)
    by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    kept_media: list[DiscoveredMediaFile] = []
    extra_excluded: list[Path] = []
    extra_matched: set[str] = set()
    unreadable: list[str] = []
    reassigned = 0

    for df in raw_scan.media_files:
        item = extract_media_item(df.path, df.parent_folder_name, cfg)
        if item is None or item["time_utc"] is None:
            unreadable.append(df.path.name)
            continue
        item["ts"] = float(item["time_utc"].timestamp())
        item["time_local"] = item["time_utc"].astimezone(cfg.trip.tz)
        local_date = item["time_local"].strftime("%Y-%m-%d")
        hit_pat = match_exclude_pattern(df.path.name, local_date, cfg.media.exclude_files, allow_date_scoped=True)
        if hit_pat is not None:
            extra_excluded.append(df.path)
            extra_matched.add(hit_pat.lower())
            continue
        kept_media.append(df)
        item["local_date"] = local_date
        item["folder_date"] = df.folder_date
        if not in_date_range(local_date, raw_scan.plan.date_range):
            continue
        if df.folder_date and df.folder_date != local_date:
            reassigned += 1
        by_date[local_date].append(item)

    if extra_excluded or isinstance(cfg.media.exclude_files, dict):
        still_unmatched: list[str] = []
        seen_unmatched: set[str] = set()
        already_matched = {
            pat.lower()
            for _, pat in flatten_exclude_specs(cfg.media.exclude_files)
            if pat not in raw_scan.unmatched_exclude_patterns
        } | extra_matched
        for _, pat in flatten_exclude_specs(cfg.media.exclude_files):
            if pat.lower() not in already_matched and pat not in seen_unmatched:
                still_unmatched.append(pat)
                seen_unmatched.add(pat)
        resolved_scan = MediaScanResult(
            plan=raw_scan.plan,
            media_files=kept_media,
            excluded_files=[*raw_scan.excluded_files, *extra_excluded],
            unmatched_exclude_patterns=still_unmatched,
        )
    else:
        resolved_scan = raw_scan

    ordered = {
        d_str: sorted(items, key=lambda x: (float(x["ts"]), str(x["filename"])))
        for d_str, items in sorted(by_date.items())
    }
    return LocalizedMediaScan(
        scan=resolved_scan,
        items_by_date=ordered,
        unreadable_files=unreadable,
        reassigned_midnight_count=reassigned,
    )


def effective_coords(item: dict[str, Any]) -> tuple[float | None, float | None, str]:
    """Return ``(lat, lon, 'EXIF' | 'GPX' | 'none')`` preferring EXIF GPS over interpolated GPX."""
    if item.get("exif_lat") is not None and item.get("exif_lon") is not None:
        return float(item["exif_lat"]), float(item["exif_lon"]), "EXIF"
    if item.get("gpx_lat") is not None and item.get("gpx_lon") is not None:
        return float(item["gpx_lat"]), float(item["gpx_lon"]), "GPX"
    return None, None, "none"


def gap_metrics(prev_item: dict[str, Any], next_item: dict[str, Any], cfg: CairnConfig) -> dict[str, Any]:
    """Compute time, trail/spatial distance, elevation, and boundary reward between adjacent frames."""
    su = cfg.story_units
    dt_sec = max(0.0, float(next_item["ts"] - prev_item["ts"]))
    dt_min = dt_sec / 60.0

    phase_prev = prev_item.get("phase")
    phase_next = next_item.get("phase")
    phase_changed = phase_prev != phase_next

    lat1, lon1, _ = effective_coords(prev_item)
    lat2, lon2, _ = effective_coords(next_item)
    cum_delta_mi = abs(float(next_item.get("cum_mi", 0.0)) - float(prev_item.get("cum_mi", 0.0)))

    if phase_prev == "TRACK" and phase_next == "TRACK":
        dist_mi = cum_delta_mi
        if lat1 is not None and lon1 is not None and lat2 is not None and lon2 is not None:
            dist_ft = m_to_ft(haversine_m(lat1, lon1, lat2, lon2))
        else:
            dist_ft = dist_mi * FT_PER_MI
    elif lat1 is not None and lon1 is not None and lat2 is not None and lon2 is not None:
        d_m = haversine_m(lat1, lon1, lat2, lon2)
        dist_ft = m_to_ft(d_m)
        dist_mi = max(m_to_mi(d_m), cum_delta_mi)
    else:
        dist_mi = cum_delta_mi
        dist_ft = dist_mi * FT_PER_MI

    e1 = prev_item.get("ele_ft")
    e2 = next_item.get("ele_ft")
    de_ft = abs(float(e2) - float(e1)) if (e1 is not None and e2 is not None) else 0.0

    is_burst = (
        su.burst_merge_seconds > 0.0
        and dt_sec <= su.burst_merge_seconds
        and dist_ft <= su.burst_merge_feet
        and not phase_changed
    )
    is_hard_break = (
        (dt_min >= su.hard_break_minutes)
        or (dist_mi >= su.hard_break_miles)
        or (de_ft >= su.hard_break_ele_ft)
    )
    score = (
        su.w_time * math.log1p(dt_min)
        + su.w_dist * min(dist_mi, 1.5)
        + su.w_ele * (de_ft / max(10.0, su.hard_break_ele_ft))
        + (su.w_phase if phase_changed else 0.0)
        + (14.0 if is_hard_break else 0.0)
    )
    return {
        "dt_sec": dt_sec,
        "dt_min": dt_min,
        "dist_ft": dist_ft,
        "dist_mi": dist_mi,
        "de_ft": de_ft,
        "phase_changed": phase_changed,
        "is_burst": is_burst,
        "is_hard_break": is_hard_break,
        "boundary_score": score,
    }


def _partition_items_dp(items: list[dict[str, Any]], cfg: CairnConfig) -> list[list[dict[str, Any]]]:
    """Partition day items into optimal ``<= max_items_per_unit`` story units via dynamic programming."""
    n = len(items)
    if n == 0:
        return []
    su = cfg.story_units
    max_sz = max(1, su.max_items_per_unit)
    min_sz = min(max_sz, max(1, su.target_min_items))
    iso_min_sz = min(min_sz, max(1, min_sz // 2))
    ideal_low = min(max_sz, max(min_sz, su.target_ideal_low))
    ideal_high = min(max_sz, max(ideal_low, su.target_ideal_high))

    gaps = [gap_metrics(items[i], items[i + 1], cfg) for i in range(n - 1)]

    def _size_cost(sz: int) -> float:
        """Compute soft penalty for deviating below ``target_ideal_high`` and ``target_ideal_low``."""
        if sz >= ideal_low:
            return 0.08 * max(0, ideal_high - sz)
        if sz >= min_sz:
            return 0.08 * (ideal_high - ideal_low) + 0.65 * (ideal_low - sz)
        base_under = 0.08 * (ideal_high - ideal_low) + 0.65 * (ideal_low - min_sz)
        return max(4.5, base_under) + 1.0 * (min_sz - sz)

    unit_base_cost = 10.5
    inf = float("inf")
    dp = [inf] * (n + 1)
    prev_idx = [-1] * (n + 1)
    dp[0] = 0.0

    for end in range(1, n + 1):
        lo_start = max(0, end - max_sz)
        right_is_large = (end == n) or gaps[end - 1]["is_hard_break"]
        for start in range(lo_start, end):
            if dp[start] == inf:
                continue
            sz = end - start
            left_is_large = (start == 0) or gaps[start - 1]["is_hard_break"]
            is_isolated = left_is_large and right_is_large
            is_whole_day = start == 0 and end == n
            if sz < min_sz and not (is_isolated and sz >= iso_min_sz) and not is_whole_day:
                continue

            cost = unit_base_cost + _size_cost(sz)
            if start > 0:
                bnd = gaps[start - 1]
                if bnd["is_burst"]:
                    cost += 25.0
                else:
                    cost -= su.boundary_reward_scale * bnd["boundary_score"]
            cand = dp[start] + cost
            if cand < dp[end]:
                dp[end] = cand
                prev_idx[end] = start

    if dp[n] == inf:
        dp = [inf] * (n + 1)
        prev_idx = [0] * (n + 1)
        dp[0] = 0.0
        for end in range(1, n + 1):
            for start in range(max(0, end - max_sz), end):
                if dp[start] == inf:
                    continue
                cost = unit_base_cost + _size_cost(end - start)
                if start > 0:
                    bnd = gaps[start - 1]
                    cost += 25.0 if bnd["is_burst"] else (-su.boundary_reward_scale * bnd["boundary_score"])
                if dp[start] + cost < dp[end]:
                    dp[end] = dp[start] + cost
                    prev_idx[end] = start

    groups: list[list[dict[str, Any]]] = []
    cur = n
    while cur > 0:
        st = prev_idx[cur]
        groups.append(items[st:cur])
        cur = st
    groups.reverse()
    return groups


def _partition_items_manual(
    items: list[dict[str, Any]],
    anchor_filenames: tuple[str, ...],
) -> tuple[list[list[dict[str, Any]]], list[str]]:
    """Split ``items`` immediately before each anchor filename in ``anchor_filenames``."""
    anchor_set = {fn.strip().lower() for fn in anchor_filenames if fn.strip()}
    present = {it["filename"].lower() for it in items}
    missing = [fn for fn in anchor_filenames if fn.strip().lower() not in present]

    groups: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        if idx > 0 and it["filename"].lower() in anchor_set and cur:
            groups.append(cur)
            cur = [it]
        else:
            cur.append(it)
    if cur:
        groups.append(cur)
    return groups, missing


def compute_unit_summary(
    unit_id: str,
    unit_items: list[dict[str, Any]],
    incoming_gap: dict[str, Any] | None,
    gpx: dict[str, Any],
    waypoints: list[dict[str, Any]],
    cfg: CairnConfig,
) -> dict[str, Any]:
    """Compute spatial, elevation, phase, offsite, and nearest-waypoint metadata for a story unit."""
    first, last = unit_items[0], unit_items[-1]
    photos_cnt = sum(1 for it in unit_items if it["kind"] == "photo")
    videos_cnt = sum(1 for it in unit_items if it["kind"] == "video")
    gps_status_cnt = sum(1 for it in unit_items if it.get("is_gps_status"))

    phases = {it.get("phase", "TRACK") for it in unit_items}
    phase_str = next(iter(phases)) if len(phases) == 1 else "+".join(sorted(phases))

    max_offsite_ft = 0.0
    for it in unit_items:
        if it.get("exif_lat") is not None and it.get("gpx_lat") is not None:
            err_ft = m_to_ft(haversine_m(it["exif_lat"], it["exif_lon"], it["gpx_lat"], it["gpx_lon"]))
            max_offsite_ft = max(max_offsite_ft, err_ft)
    max_offsite_mi = max_offsite_ft / FT_PER_MI
    is_offsite = max_offsite_mi >= cfg.story_units.offsite_distance_miles

    start_coords = effective_coords(first)
    end_coords = effective_coords(last)

    nearest_wpt: str | None = None
    if waypoints and start_coords[0] is not None and start_coords[1] is not None:
        best_ft = cfg.story_units.waypoint_match_feet
        for w in waypoints:
            for it in (first, last):
                lat_i, lon_i, _ = effective_coords(it)
                if lat_i is None or lon_i is None:
                    continue
                d_ft = m_to_ft(haversine_m(lat_i, lon_i, w["lat"], w["lon"]))
                if d_ft <= best_ft:
                    best_ft = d_ft
                    nearest_wpt = f"{w['name']} ({d_ft:,.0f} ft)"

    ele_start = first.get("ele_ft") if first.get("ele_ft") is not None else first.get("exif_ele_ft")
    ele_end = last.get("ele_ft") if last.get("ele_ft") is not None else last.get("exif_ele_ft")
    day_start_ele = gpx.get("start_ele_ft")
    net_ele_end = (ele_end - day_start_ele) if (ele_end is not None and day_start_ele is not None) else None

    return {
        "unit_id": unit_id,
        "items": unit_items,
        "count": len(unit_items),
        "photos_count": photos_cnt,
        "videos_count": videos_cnt,
        "gps_status_count": gps_status_cnt,
        "incoming_gap": incoming_gap,
        "phase_str": phase_str,
        "is_offsite": is_offsite,
        "max_offsite_mi": max_offsite_mi,
        "start_coords": start_coords,
        "end_coords": end_coords,
        "nearest_waypoint": nearest_wpt,
        "ts_start": first["ts"],
        "ts_end": last["ts"],
        "time_start": first["time_local"],
        "time_end": last["time_local"],
        "duration_str": format_duration(last["ts"] - first["ts"]),
        "mile_start": float(first.get("cum_mi", 0.0)),
        "mile_end": float(last.get("cum_mi", 0.0)),
        "ele_start": ele_start,
        "ele_end": ele_end,
        "net_ele_end": net_ele_end,
    }


def build_trip_plan(cfg: CairnConfig) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Align all configured trip media against resolved daily GPX tracks and partition into story units."""
    gpx_days = load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not gpx_days:
        raise FileNotFoundError(
            f"No GPX tracks found in {cfg.paths.gpx_dir}. Run 'cairn synth' or place GPX files in gpx/."
        )
    gpx_by_date = {g["date_local"]: g for g in gpx_days}

    localized = scan_localized_media(cfg.paths.photos_dir, cfg)
    shared_wpts = load_optional_waypoints(cfg.paths.waypoints_csv)

    by_date: dict[str, list[dict[str, Any]]] = {}
    unmatched_dates: dict[str, int] = {}
    for local_date, items in localized.items_by_date.items():
        if local_date in gpx_by_date:
            by_date[local_date] = [dict(it) for it in items]
        else:
            unmatched_dates[local_date] = len(items)

    collisions = find_filename_collisions(by_date)
    day_plans: list[dict[str, Any]] = []

    for day_num, date_str in enumerate(sorted(gpx_by_date.keys()), start=1):
        gpx = gpx_by_date[date_str]
        items = by_date.get(date_str, [])
        if not items:
            continue

        start_ele = gpx.get("start_ele_ft")
        for it in items:
            it.update(interpolate_gpx(gpx, it["ts"]))
            it["net_ele_ft"] = (
                (it["ele_ft"] - start_ele)
                if (it.get("ele_ft") is not None and start_ele is not None)
                else None
            )

        manual_anchors = cfg.story_units.manual_splits.get(date_str)
        missing_anchors: list[str] = []
        if manual_anchors:
            groups, missing_anchors = _partition_items_manual(items, manual_anchors)
            split_source = "manual"
        else:
            groups = _partition_items_dp(items, cfg)
            split_source = "dp"

        day_wpts = shared_wpts + list(gpx.get("waypoints") or [])
        units: list[dict[str, Any]] = []
        prev_last: dict[str, Any] | None = None
        for u_idx, grp in enumerate(groups, start=1):
            unit_id = f"Day{day_num:02d}_{u_idx:02d}"
            in_gap = gap_metrics(prev_last, grp[0], cfg) if prev_last is not None else None
            units.append(compute_unit_summary(unit_id, grp, in_gap, gpx, day_wpts, cfg))
            prev_last = grp[-1]

        day_plans.append(
            {
                "day_num": day_num,
                "day_id": f"Day{day_num:02d}",
                "date_str": date_str,
                "gpx": gpx,
                "items": items,
                "units": units,
                "split_source": split_source,
                "missing_manual_anchors": missing_anchors,
            }
        )

    diagnostics = {
        "scan": localized.scan,
        "reassigned_midnight_count": localized.reassigned_midnight_count,
        "unmatched_photo_dates": unmatched_dates,
        "unreadable_files": localized.unreadable_files,
        "collisions": collisions,
    }
    return day_plans, diagnostics


def sync_day_units_from_output_folders(
    day_plan: dict[str, Any],
    shared_waypoints: list[dict[str, Any]],
    cfg: CairnConfig,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Rebuild a day's story units from existing ``output/<date>/DayXX_YY/`` folders on disk."""
    date_str = day_plan["date_str"]
    day_out_dir = cfg.paths.output_dir / date_str
    if not day_out_dir.is_dir():
        return day_plan["units"], False, False

    unit_dirs: list[tuple[int, int, Path]] = []
    for child in day_out_dir.iterdir():
        if child.is_dir():
            m = UNIT_FOLDER_RE.match(child.name)
            if m:
                unit_dirs.append((int(m.group(1)), int(m.group(2)), child))
    if not unit_dirs:
        return day_plan["units"], False, False

    unit_dirs.sort(key=lambda t: (t[0], t[1]))
    gpx = day_plan["gpx"]
    day_wpts = list(shared_waypoints) + list(gpx.get("waypoints") or [])
    start_ele = gpx.get("start_ele_ft")
    aligned_by_name = {
        it["filename"].lower(): it
        for u in day_plan["units"]
        for it in u["items"]
    }

    disk_units: list[dict[str, Any]] = []
    prev_last: dict[str, Any] | None = None
    for _, _, unit_dir in unit_dirs:
        u_items: list[dict[str, Any]] = []
        for p in sorted(unit_dir.iterdir()):
            if not p.is_file() or p.name.endswith("_original"):
                continue
            if p.suffix.lower() not in cfg.media.all_media_exts:
                continue
            if cfg.media.exclude_files and match_exclude_pattern(p.name, date_str, cfg.media.exclude_files):
                continue
            base_it = aligned_by_name.get(p.name.lower())
            if base_it is not None:
                it: dict[str, Any] | None = {**base_it, "path": p}
            else:
                it = extract_media_item(p, unit_dir.name, cfg)
                if it is None or it["time_utc"] is None:
                    continue
                it["ts"] = it["time_utc"].timestamp()
                it["time_local"] = it["time_utc"].astimezone(cfg.trip.tz)
                it["local_date"] = it["time_local"].strftime("%Y-%m-%d")
                it.update(interpolate_gpx(gpx, it["ts"]))
                it["net_ele_ft"] = (
                    (it["ele_ft"] - start_ele)
                    if (it.get("ele_ft") is not None and start_ele is not None)
                    else None
                )
            u_items.append(it)

        if not u_items:
            continue
        u_items.sort(key=lambda x: (x["ts"], x["filename"]))
        in_gap = gap_metrics(prev_last, u_items[0], cfg) if prev_last is not None else None
        disk_units.append(compute_unit_summary(unit_dir.name, u_items, in_gap, gpx, day_wpts, cfg))
        prev_last = u_items[-1]

    if not disk_units:
        return day_plan["units"], False, False

    def _signature(units: list[dict[str, Any]]) -> list[tuple[str, tuple[str, ...]]]:
        """Build a deterministic ``(unit_id, sorted_filenames)`` split signature."""
        return [
            (u["unit_id"].lower(), tuple(sorted(it["filename"].lower() for it in u["items"])))
            for u in units
        ]

    return disk_units, True, (_signature(disk_units) != _signature(day_plan["units"]))


def sync_day_plan_with_output(
    day_plan: dict[str, Any],
    shared_waypoints: list[dict[str, Any]],
    cfg: CairnConfig,
) -> tuple[dict[str, Any], bool, bool]:
    """Return ``(updated_day_plan, found_disk, changed)`` with ``units``, ``items``, and ``split_source`` refreshed."""
    disk_units, found_disk, changed = sync_day_units_from_output_folders(day_plan, shared_waypoints, cfg)
    if not found_disk or not disk_units:
        return day_plan, False, False
    refreshed_items = [it for u in disk_units for it in u["items"]]
    split_src = "disk" if changed else str(day_plan.get("split_source", "dp"))
    updated = {
        **day_plan,
        "units": disk_units,
        "items": refreshed_items,
        "split_source": split_src,
    }
    return updated, True, changed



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


__all__ = [
    "LocalizedMediaScan",
    "build_trip_plan",
    "effective_coords",
    "prepare_unit_for_mapping",
    "scan_localized_media",
    "sync_day_plan_with_output",
]
