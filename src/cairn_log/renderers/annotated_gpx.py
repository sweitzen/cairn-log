"""
cairn-log :: Annotated onX Backcountry GPX 1.1 Exporter (`annotated_gpx.py`)
============================================================================

Builds per-day and combined multi-day annotated GPX 1.1 tracks and waypoints
with timestamped trackpoints and ``<onx:color>`` / ``<onx:icon>`` styling
extensions for onX Backcountry without mutating global ElementTree namespaces.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import shutil
from typing import Any
import xml.etree.ElementTree as ET

from cairn_log.config import CairnConfig
from cairn_log.core.gpx_io import slice_gpx_points_for_unit
from cairn_log.domain.geo import ft_to_m

ONX_NS = "https://www.onxmaps.com/gpx/1/0"


def _attach_onx_color(gpx_elem: Any, color: str, icon: str | None = None) -> None:
    """Attach an ``<onx:color>`` (and optional ``<onx:icon>``) XML extension element."""
    color_el = ET.Element(f"{{{ONX_NS}}}color")
    color_el.text = color
    gpx_elem.extensions.append(color_el)
    if icon:
        icon_el = ET.Element(f"{{{ONX_NS}}}icon")
        icon_el.text = icon
        gpx_elem.extensions.append(icon_el)


def _normalize_onx_xml_namespace(xml_text: str) -> str:
    """Normalize serialized ``ONX_NS`` extension tags into valid ``onx:*`` GPX 1.1 elements."""
    esc_ns = re.escape(ONX_NS)
    normalized = xml_text.replace(f"<{ONX_NS}:", "<onx:").replace(f"</{ONX_NS}:", "</onx:")
    prefixes = set(re.findall(rf'xmlns:(ns\d+)="{esc_ns}"', normalized))
    for pfx in sorted(prefixes):
        normalized = re.sub(rf'\s+xmlns:{pfx}="{esc_ns}"', "", normalized)
        normalized = normalized.replace(f"<{pfx}:", "<onx:").replace(f"</{pfx}:", "</onx:")
    if "<onx:" in normalized:
        normalized = re.sub(rf'\s+xmlns:onx="{esc_ns}"', "", normalized)
        normalized = re.sub(r"<gpx\b", f'<gpx xmlns:onx="{ONX_NS}"', normalized, count=1)
    return normalized


def build_gpx_objects_for_day(
    day_plan: dict[str, Any],
    prepared_units: list[dict[str, Any]],
    cfg: CairnConfig,
) -> tuple[list[Any], list[Any]]:
    """Construct annotated timestamped ``(gpx_tracks, gpx_waypoints)`` for one trip day."""
    import gpxpy.gpx

    ag = cfg.annotated_gpx
    gpx_data = day_plan["gpx"]
    tracks: list[Any] = []
    waypoints: list[Any] = []

    for u in prepared_units:
        uid = u["unit_id"]
        title = f"{uid} — {u['title']}" if u.get("title") else uid
        u_slice = slice_gpx_points_for_unit(gpx_data, u)

        if len(u_slice) >= 2:
            trk = gpxpy.gpx.GPXTrack(name=title, description=f"{day_plan['date_str']} | {u['kept_count']} items")
            _attach_onx_color(trk, ag.track_color)
            seg = gpxpy.gpx.GPXTrackSegment()
            prev_dt: datetime | None = None
            for pt in u_slice:
                ele_ft = pt.get("smooth_ele_ft")
                raw_dt = pt.get("time_utc")
                if raw_dt is None and pt.get("ts") is not None:
                    raw_dt = datetime.fromtimestamp(float(pt["ts"]), tz=timezone.utc)
                dt_u = raw_dt.astimezone(timezone.utc) if isinstance(raw_dt, datetime) else None
                if dt_u is not None:
                    if prev_dt is not None and dt_u <= prev_dt:
                        dt_u = prev_dt + timedelta(milliseconds=10)
                    prev_dt = dt_u
                seg.points.append(
                    gpxpy.gpx.GPXTrackPoint(
                        latitude=round(float(pt["lat"]), 7),
                        longitude=round(float(pt["lon"]), 7),
                        elevation=round(ft_to_m(float(ele_ft)), 2) if ele_ft is not None else None,
                        time=dt_u,
                    )
                )
            trk.segments.append(seg)
            tracks.append(trk)

        lat0, lon0, _ = u["start_coords"]
        if lat0 is not None and lon0 is not None:
            wpt_color = ag.camp_waypoint_color if u.get("is_stationary") else ag.start_waypoint_color
            wpt_icon = "Camp" if u.get("is_stationary") else "Location"
            wpt = gpxpy.gpx.GPXWaypoint(
                latitude=round(float(lat0), 7),
                longitude=round(float(lon0), 7),
                elevation=round(ft_to_m(float(u["ele_start"])), 2) if u.get("ele_start") is not None else None,
                name=title[:60],
                description=(
                    f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} "
                    f"{cfg.trip.tz_label_for(day_plan['date_str'])} | {u['kept_count']} items"
                ),
            )
            _attach_onx_color(wpt, wpt_color, icon=wpt_icon)
            waypoints.append(wpt)

        for it in u.get("plottable_items") or []:
            p_wpt = gpxpy.gpx.GPXWaypoint(
                latitude=round(float(it["pin_lat"]), 7),
                longitude=round(float(it["pin_lon"]), 7),
                elevation=round(ft_to_m(float(it["ele_ft"])), 2) if it.get("ele_ft") is not None else None,
                name=f"{uid} #{it['display_idx']:02d}",
                description=it.get("caption") or it["filename"],
            )
            _attach_onx_color(p_wpt, ag.photo_waypoint_color, icon="Photo")
            waypoints.append(p_wpt)

    return tracks, waypoints


def write_annotated_gpx_file(
    tracks: list[Any],
    waypoints: list[Any],
    out_path: Path,
    *,
    name: str,
) -> Path:
    """Serialize annotated GPX 1.1 tracks and waypoints to ``out_path``."""
    import gpxpy.gpx

    doc = gpxpy.gpx.GPX()
    doc.creator = "cairn-log maps"
    doc.name = name
    doc.nsmap["onx"] = ONX_NS
    doc.waypoints.extend(waypoints)
    doc.tracks.extend(tracks)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(_normalize_onx_xml_namespace(doc.to_xml(version="1.1")), encoding="utf-8")
    return out_path


def archive_source_gpx(src_gpx_path: Path, out_dir: Path) -> Path:
    """Copy a day's original source ``.gpx`` file into ``out_dir`` when ``--archive-gpx`` is set."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / src_gpx_path.name
    if src_gpx_path.resolve() != dest.resolve():
        shutil.copy2(src_gpx_path, dest)
    return dest
