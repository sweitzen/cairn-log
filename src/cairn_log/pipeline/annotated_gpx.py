"""
cairn-log :: Annotated GPX Exporter & Source GPX Archiver
=========================================================

Generates per-day and trip-wide annotated GPX 1.1 files tailored for onX
Backcountry—combining the full-day context track, per-story-unit sliced
``<trk>`` segments (titled from ``descriptions/`` when present), and unit
start/end or stationary camp ``<wpt>`` markers—plus optional source GPX
archiving into ``_maps/``.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cairn_log.core.gpx_io import slice_gpx_points_for_unit

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig


def build_gpx_objects_for_day(
    day_plan: dict,
    prepared_units: list[dict],
    cfg: CairnConfig,
) -> tuple[list[Any], list[Any]]:
    """Construct GPX 1.1 tracks and waypoints for one trip day."""
    import gpxpy.gpx

    gpx_data = day_plan["gpx"]
    ag = cfg.annotated_gpx
    tz_lbl = cfg.trip.tz_label

    tracks: list[gpxpy.gpx.GPXTrack] = []
    waypoints: list[gpxpy.gpx.GPXWaypoint] = []

    # 1. Full-day unaltered context track
    if ag.include_full_day_track and gpx_data["points"]:
        full_trk = gpxpy.gpx.GPXTrack(
            name=f"Day {day_plan['day_num']:02d} Full Track — {gpx_data['route_title']}",
            description=(
                f"{day_plan['date_str']} | {gpx_data['total_mi']:.2f} mi | "
                f"+{gpx_data['total_gain_ft']:,.0f}/-{gpx_data['total_loss_ft']:,.0f} ft"
            ),
        )
        seg = gpxpy.gpx.GPXTrackSegment()
        for p in gpx_data["points"]:
            ele_m = (p["ele_ft"] / 3.28084) if p["ele_ft"] is not None else None
            seg.points.append(
                gpxpy.gpx.GPXTrackPoint(
                    latitude=p["lat"],
                    longitude=p["lon"],
                    elevation=round(ele_m, 2) if ele_m is not None else None,
                    time=p["time_utc"],
                )
            )
        full_trk.segments.append(seg)
        tracks.append(full_trk)

    # 2. Per-unit sliced tracks & Start/End (or Camp) waypoints
    for u in prepared_units:
        title_suffix = f" — {u['title']}" if u["title"] else ""
        mile_tag = (
            f"mi {u['mile_start']:.2f}–{u['mile_end']:.2f}"
            if u["mile_span"] >= 0.01
            else f"mi {u['mile_start']:.2f}"
        )
        time_tag = f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} {tz_lbl}"

        # Per-unit selectable <trk> for active trail units
        if ag.include_unit_tracks and (not u["is_stationary"]) and (not u["is_offsite"]):
            u_slice = slice_gpx_points_for_unit(gpx_data, u)
            if len(u_slice) >= 2:
                u_trk = gpxpy.gpx.GPXTrack(
                    name=f"{u['unit_id']}{title_suffix} ({mile_tag})",
                    description=f"{day_plan['date_str']} | {time_tag} | {u['kept_count']} items | {mile_tag}",
                )
                u_seg = gpxpy.gpx.GPXTrackSegment()
                for p in u_slice:
                    ele_m = (p["ele_ft"] / 3.28084) if p["ele_ft"] is not None else None
                    u_seg.points.append(
                        gpxpy.gpx.GPXTrackPoint(
                            latitude=p["lat"],
                            longitude=p["lon"],
                            elevation=round(ele_m, 2) if ele_m is not None else None,
                            time=p["time_utc"],
                        )
                    )
                u_trk.segments.append(u_seg)
                tracks.append(u_trk)

        # Boundary <wpt> markers
        if ag.include_unit_waypoints:
            if u["is_offsite"]:
                coords = [(it["pin_lat"], it["pin_lon"]) for it in u["plottable_items"]]
                if coords:
                    lat = sum(c[0] for c in coords) / len(coords)
                    lon = sum(c[1] for c in coords) / len(coords)
                    waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=lat,
                            longitude=lon,
                            name=f"{u['unit_id']} Off-Site",
                            description=f"{u['unit_id']}{title_suffix} | {time_tag} | {u['kept_count']} items",
                        )
                    )
            elif u["is_stationary"]:
                lat, lon, _ = u["start_coords"]
                if lat is not None and lon is not None:
                    ele_m = (u["ele_start"] / 3.28084) if u["ele_start"] is not None else None
                    waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=lat,
                            longitude=lon,
                            elevation=round(ele_m, 2) if ele_m is not None else None,
                            name=f"{u['unit_id']} Camp",
                            description=f"{u['unit_id']}{title_suffix} | {u['phase_str']} | {time_tag} | {mile_tag}",
                        )
                    )
            else:
                s_lat, s_lon, _ = u["start_coords"]
                e_lat, e_lon, _ = u["end_coords"]
                if s_lat is not None and s_lon is not None:
                    s_ele_m = (u["ele_start"] / 3.28084) if u["ele_start"] is not None else None
                    waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=s_lat,
                            longitude=s_lon,
                            elevation=round(s_ele_m, 2) if s_ele_m is not None else None,
                            name=f"{u['unit_id']} Start",
                            description=f"{u['unit_id']} Start{title_suffix} | {u['time_start']:%H:%M} {tz_lbl} | mi {u['mile_start']:.2f}",
                        )
                    )
                if e_lat is not None and e_lon is not None:
                    e_ele_m = (u["ele_end"] / 3.28084) if u["ele_end"] is not None else None
                    waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=e_lat,
                            longitude=e_lon,
                            elevation=round(e_ele_m, 2) if e_ele_m is not None else None,
                            name=f"{u['unit_id']} End",
                            description=f"{u['unit_id']} End{title_suffix} | {u['time_end']:%H:%M} {tz_lbl} | mi {u['mile_end']:.2f}",
                        )
                    )

    return tracks, waypoints


def write_annotated_gpx_file(
    tracks: list[Any],
    waypoints: list[Any],
    out_path: Path,
    name: str,
) -> Path:
    """Serialize tracks and waypoints into a clean GPX 1.1 XML file."""
    import gpxpy.gpx

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "cairn-log export_maps.py"
    gpx.name = name
    gpx.tracks.extend(tracks)
    gpx.waypoints.extend(waypoints)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(gpx.to_xml(version="1.1"), encoding="utf-8")
    return out_path


def archive_source_gpx(source_gpx_path: Path, out_dir: Path) -> Path:
    """Copy a day's original source ``.gpx`` track into ``output/<date>/_maps/``.

    Preserves original filename and file timestamps via ``shutil.copy2`` while
    guarding against copying a file onto itself. Never modifies the source file
    in ``data/gpx/``.
    """
    dest_path = out_dir / source_gpx_path.name
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if source_gpx_path.resolve() != dest_path.resolve():
        shutil.copy2(source_gpx_path, dest_path)
    return dest_path

