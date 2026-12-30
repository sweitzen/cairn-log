"""
cairn-log :: Interactive Trip Journal Data-Model Compiler (`journal_model.py`)
==============================================================================

Compiles resolved GPX tracks, story units, ``DayXX_YY_descriptions.md``,
``DayXX_summary.md``, ``trip_summary.md``, privacy-filtered ``field_notes.md``,
3-tier camera bearings, and opt-in telemetry badges into a pure serializable
dictionary model consumed by ``renderers.journal_bundle``.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.bearings import resolve_item_bearings
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.descriptions import load_descriptions_map
from cairn_log.core.energy import analyze_trip_energy
from cairn_log.core.field_notes import load_field_notes, resolve_day_field_notes
from cairn_log.core.gpx_alignment import load_optional_waypoints
from cairn_log.core.gpx_io import slice_gpx_points_for_unit
from cairn_log.core.summaries import (
    find_trip_summary_file,
    load_day_summaries_map,
    parse_trip_summary_file,
)
from cairn_log.core.day_selectors import select_target_days
from cairn_log.core.trip_plan import (
    build_trip_plan,
    effective_coords,
    sync_day_plan_with_output,
)
from cairn_log.core.weather import analyze_trip_weather
from cairn_log.domain.geo import format_elevation_range_ft
from cairn_log.services.tiles import export_journal_basemaps_dict


def _downsample_track_points(pts: list[dict[str, Any]], max_pts: int) -> list[list[Any]]:
    """Downsample enriched GPX points to ``[lat, lon, ele_ft, cum_mi, grade_pct, hhmm]`` rows."""
    if not pts:
        return []
    if len(pts) <= max_pts:
        chosen = pts
    else:
        step = max(1, (len(pts) - 1) // max(1, max_pts - 1))
        chosen = pts[::step]
        if chosen[-1] is not pts[-1]:
            chosen = [*chosen, pts[-1]]

    rows: list[list[Any]] = []
    for p in chosen:
        ele = p.get("smooth_ele_ft", p.get("ele_ft"))
        t_loc = p.get("time_local")
        rows.append([
            round(float(p["lat"]), 6),
            round(float(p["lon"]), 6),
            round(float(ele), 1) if ele is not None else None,
            round(float(p.get("cum_mi", 0.0)), 3),
            round(float(p.get("grade_pct", 0.0)), 1),
            t_loc.strftime("%H:%M") if t_loc is not None else "",
        ])
    return rows


def compile_journal_trip_data(
    cfg: CairnConfig,
    *,
    day_args: list[str] | None = None,
    run_all: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compile the ``window.CAIRN_TRIP`` dictionary and media transcode worklist.

    Returns:
        Tuple ``(trip_payload_dict, media_jobs_list)``.
    """
    jr = cfg.journal
    day_plans, _ = build_trip_plan(cfg)
    shared_wpts = load_optional_waypoints(cfg.paths.waypoints_csv)
    synced_plans = [sync_day_plan_with_output(dp, shared_wpts, cfg)[0] for dp in day_plans]

    targets = select_target_days(synced_plans, day_args, run_all, cfg)
    if not targets:
        raise ValueError("No trip days matched selection for journal build.")

    parse_warns: list[str] = []
    desc_by_unit = load_descriptions_map(cfg.paths.descriptions_dir, warnings_out=parse_warns)
    day_sum_by_num = load_day_summaries_map(cfg.paths.descriptions_dir, warnings_out=parse_warns)
    for pw in parse_warns:
        print(f"  [WARN] {pw}")

    trip_sum = parse_trip_summary_file(find_trip_summary_file(cfg.paths.descriptions_dir))
    notes_book = load_field_notes(cfg.paths.field_notes) if jr.include_field_notes else None

    target_tracks = [dp["gpx"] for dp in targets]
    wx_rep = analyze_trip_weather(cfg, gpx_tracks=target_tracks) if jr.include_weather else None
    bio_rep = analyze_trip_biometrics(cfg, gpx_tracks=target_tracks) if jr.include_biometrics else None
    en_rep = (
        analyze_trip_energy(cfg, gpx_tracks=target_tracks, bio_report=bio_rep)
        if jr.include_energy
        else None
    )

    wx_by_date = {d.date_str: d for d in wx_rep.days} if wx_rep else {}
    night_by_eve = {n.date_evening: n for n in wx_rep.nights} if wx_rep else {}
    bio_by_date = {d.date_str: d for d in bio_rep.days} if bio_rep else {}
    en_by_date = {d.date_str: d for d in en_rep.days} if en_rep else {}

    tag_counter: Counter[str] = Counter()
    all_lats: list[float] = []
    all_lons: list[float] = []
    total_mi = 0.0
    total_gain = 0.0
    total_loss = 0.0
    min_ele_ft: float | None = None
    max_ele_ft: float | None = None
    total_units = 0
    total_media = 0

    days_payload: list[dict[str, Any]] = []
    media_jobs: list[dict[str, Any]] = []
    trip_notes_out: list[str] = []

    for dp_idx, dp in enumerate(targets):
        day_num = dp["day_num"]
        day_id = f"Day{day_num:02d}"
        date_str = dp["date_str"]
        day_tz_lbl = cfg.trip.tz_label_for(str(date_str))
        gpx = dp["gpx"]
        ds_obj = day_sum_by_num.get(day_num)

        total_mi += float(gpx["total_mi"])
        total_gain += float(gpx["total_gain_ft"])
        total_loss += float(gpx["total_loss_ft"])
        g_min = gpx.get("min_ele_ft")
        g_max = gpx.get("max_ele_ft")
        if g_min is not None:
            min_ele_ft = g_min if min_ele_ft is None else min(min_ele_ft, float(g_min))
        if g_max is not None:
            max_ele_ft = g_max if max_ele_ft is None else max(max_ele_ft, float(g_max))

        for pt in gpx["points"]:
            all_lats.append(float(pt["lat"]))
            all_lons.append(float(pt["lon"]))

        resolved_fn = (
            resolve_day_field_notes(
                notes_book,
                date_str,
                dp["units"],
                gpx,
                cfg.trip.tz,
                include_private=jr.include_private_notes,
            )
            if notes_book is not None
            else None
        )
        if dp_idx == 0 and resolved_fn is not None:
            trip_notes_out = [n.text for n in resolved_fn.trip_notes]

        ov_src = cfg.paths.output_dir / date_str / cfg.maps.output_subdir / f"{day_id}_overview_map.jpg"
        ov_rel: str | None = None
        if ov_src.is_file():
            ov_rel = f"media/maps/{day_id}_overview_map.webp"
            media_jobs.append({"kind": "map", "src": ov_src, "dest_rel": ov_rel})

        units_payload: list[dict[str, Any]] = []
        for u in dp["units"]:
            uid = u["unit_id"]
            total_units += 1
            u_desc = desc_by_unit.get(uid.lower())
            u_tags = list(u_desc.tags) if u_desc else []
            for tg in u_tags:
                tag_counter[tg] += 1

            u_map_src = cfg.paths.output_dir / date_str / cfg.maps.output_subdir / f"{uid}_map.jpg"
            u_map_rel: str | None = None
            if u_map_src.is_file():
                u_map_rel = f"media/maps/{uid}_map.webp"
                media_jobs.append({"kind": "map", "src": u_map_src, "dest_rel": u_map_rel})

            u_slice = slice_gpx_points_for_unit(gpx, u)
            u_track = [[round(float(p["lat"]), 6), round(float(p["lon"]), 6)] for p in u_slice]

            cap_map = u_desc.media_by_filename if u_desc else {}
            media_payload: list[dict[str, Any]] = []
            u_lats: list[float] = []
            u_lons: list[float] = []
            stem_counts = Counter(Path(it["filename"]).stem.lower() for it in u["items"])

            for pos, it in enumerate(u["items"], start=1):
                total_media += 1
                fn = it["filename"]
                cap_entry = cap_map.get(fn.lower())
                idx_num = cap_entry.index if (cap_entry and cap_entry.index is not None) else pos
                caption = cap_entry.description if cap_entry else ""

                # Prefer exported unit copy in output/<date>/<unit>/ if present, else master source path
                exported_copy = cfg.paths.output_dir / date_str / uid / fn
                src_media_path: Path = exported_copy if exported_copy.is_file() else it["path"]

                lat, lon, _ = effective_coords(it)
                if lat is not None and lon is not None:
                    u_lats.append(lat)
                    u_lons.append(lon)
                    all_lats.append(lat)
                    all_lons.append(lon)

                b_samples = resolve_item_bearings(
                    {**it, "path": src_media_path},
                    caption,
                    parse_captions=cfg.maps.parse_caption_directions,
                )
                b_first = b_samples[0] if b_samples else None

                fn_path = Path(fn)
                ext_tok = fn_path.suffix.lower().lstrip(".")
                ext_sfx = f"_{ext_tok}" if (ext_tok and stem_counts[fn_path.stem.lower()] > 1) else ""
                stem_safe = f"{uid}_{pos:02d}_{fn_path.stem}{ext_sfx}"
                thumb_rel = f"media/thumbs/{stem_safe}.webp"
                if it["kind"] == "video":
                    full_rel = f"media/video/{uid}_{pos:02d}_{fn}"
                    poster_rel = thumb_rel
                    media_jobs.append({
                        "kind": "video",
                        "slot": pos,
                        "src": src_media_path,
                        "date_str": date_str,
                        "unit_id": uid,
                        "filename": fn,
                        "thumb_rel": thumb_rel,
                        "full_rel": full_rel,
                    })
                else:
                    full_rel = f"media/full/{stem_safe}.webp"
                    poster_rel = None
                    media_jobs.append({
                        "kind": "photo",
                        "slot": pos,
                        "src": src_media_path,
                        "date_str": date_str,
                        "unit_id": uid,
                        "filename": fn,
                        "thumb_rel": thumb_rel,
                        "full_rel": full_rel,
                    })

                media_payload.append({
                    "slot": pos,
                    "index": idx_num,
                    "filename": fn,
                    "kind": it["kind"],
                    "is_gps_status": bool(it.get("is_gps_status")),
                    "caption": caption,
                    "time_local": it["time_local"].strftime("%H:%M") if it.get("time_local") else "",
                    "lat": round(lat, 6) if lat is not None else None,
                    "lon": round(lon, 6) if lon is not None else None,
                    "ele_ft": round(float(it["ele_ft"]), 0) if it.get("ele_ft") is not None else None,
                    "cum_mi": round(float(it.get("cum_mi", 0.0)), 2),
                    "bearing_deg": round(b_first.bearing_deg, 1) if b_first is not None else None,
                    "bearing_sweep_deg": round(b_first.sweep_deg, 1) if b_first is not None else None,
                    "bearing_source": b_first.source if b_first is not None else None,
                    "thumb": thumb_rel,
                    "full": full_rel,
                    "poster": poster_rel,
                })

            center_ll = (
                [round(sum(u_lats) / len(u_lats), 6), round(sum(u_lons) / len(u_lons), 6)]
                if u_lats
                else None
            )
            u_notes = (
                [entry.text for entry, _, _ in resolved_fn.unit_notes.get(uid, [])]
                if resolved_fn is not None
                else []
            )
            ms, me = float(u["mile_start"]), float(u["mile_end"])
            ele_lbl = format_elevation_range_ft(u.get("ele_start"), u.get("ele_end"))

            units_payload.append({
                "unit_id": uid,
                "date": date_str,
                "source_folder": f"{date_str}/{uid}",
                "title": (u_desc.title if (u_desc and u_desc.title) else None) or uid,
                "location": u_desc.location if u_desc else u.get("nearest_waypoint"),
                "trail_mile": (u_desc.trail_mile if (u_desc and u_desc.trail_mile) else f"{ms:.2f}–{me:.2f} mi"),
                "mile_start_num": round(ms, 3),
                "mile_end_num": round(me, 3),
                "elevation_ft": (u_desc.elevation_ft if (u_desc and u_desc.elevation_ft) else ele_lbl),
                "time": (
                    u_desc.time
                    if (u_desc and u_desc.time)
                    else f"{u['time_start']:%H:%M}–{u['time_end']:%H:%M} {day_tz_lbl}"
                ),
                "story": u_desc.story if u_desc else "",
                "tags": u_tags,
                "notes": u_notes,
                "unit_map": u_map_rel,
                "center": center_ll,
                "track": u_track,
                "media": media_payload,
            })

        wx_d = wx_by_date.get(date_str)
        wx_str = f"{wx_d.trail_min_f:.0f}–{wx_d.trail_max_f:.0f}°F trail" if wx_d else None
        nt_d = night_by_eve.get(date_str)
        nt_str = f"Night low {nt_d.outside_low_f:.1f}°F ({nt_d.role_label})" if nt_d else None
        bio_d = bio_by_date.get(date_str)
        bio_str = f"{bio_d.total_steps:,} steps" if bio_d else None
        en_d = en_by_date.get(date_str)
        en_str = f"{en_d.tdee_kcal:,.0f} kcal TDEE · Pack {en_d.pack_start_lb:.1f}→{en_d.pack_end_lb:.1f} lb" if en_d else None
        day_notes_out = (
            [entry.text for entry, _ in resolved_fn.day_general_notes]
            if resolved_fn is not None
            else []
        )

        days_payload.append({
            "day_num": day_num,
            "day_id": day_id,
            "date": date_str,
            "tz_label": day_tz_lbl,
            "title": (ds_obj.title if (ds_obj and ds_obj.title) else None) or gpx["route_title"],
            "route_title": gpx["route_title"],
            "distance_mi": round(float(gpx["total_mi"]), 2),
            "gain_ft": round(float(gpx["total_gain_ft"]), 0),
            "loss_ft": round(float(gpx["total_loss_ft"]), 0),
            "ele_range_label": f"{gpx['start_ele_ft']:,.0f} → {gpx['end_ele_ft']:,.0f} ft",
            "active_window": f"{gpx['start_local']:%H:%M}–{gpx['end_local']:%H:%M} {day_tz_lbl}",
            "summary": ds_obj.summary if ds_obj else "",
            "day_notes": day_notes_out,
            "weather_summary": wx_str,
            "night_summary": nt_str,
            "biometrics_summary": bio_str,
            "energy_summary": en_str,
            "overview_map": ov_rel,
            "track": _downsample_track_points(gpx["points"], jr.track_max_points_per_day),
            "units": units_payload,
        })

    dates_all = [d["date"] for d in days_payload]
    date_span = (
        (trip_sum.dates if (trip_sum and trip_sum.dates) else None)
        or (dates_all[0] if len(dates_all) == 1 else f"{dates_all[0]} → {dates_all[-1]}")
    )
    title = (
        (trip_sum.title if (trip_sum and trip_sum.title) else None)
        or (cfg.trip_slug or "Trip Journal")
    )
    center = (
        [round(sum(all_lats) / len(all_lats), 5), round(sum(all_lons) / len(all_lons), 5)]
        if all_lats
        else [36.06, -112.14]
    )
    all_tags = [{"tag": tg, "count": cnt} for tg, cnt in tag_counter.most_common()]
    tz_lbl = cfg.trip.tz_label_for_dates(dates_all)

    payload = {
        "trip_slug": cfg.trip_slug or "trip",
        "title": title,
        "date_span": date_span,
        "tz_label": tz_lbl,
        "center": center,
        "intro": trip_sum.intro if trip_sum else "",
        "outro": trip_sum.outro if trip_sum else "",
        "tags": list(trip_sum.tags) if (trip_sum and trip_sum.tags) else [t["tag"] for t in all_tags[:10]],
        "all_tags": all_tags,
        "trip_notes": trip_notes_out,
        "basemaps": export_journal_basemaps_dict(),
        "settings": {
            "default_basemap": jr.default_basemap,
            "show_gps_status_default": jr.show_gps_status_default,
            "instagram_max_chars": cfg.tagging.instagram_max_chars,
            "media_mode": jr.media_mode,
        },
        "stats": {
            "days": len(days_payload),
            "total_mi": round(total_mi, 2),
            "total_gain_ft": round(total_gain, 0),
            "total_loss_ft": round(total_loss, 0),
            "min_ele_ft": round(min_ele_ft, 0) if min_ele_ft is not None else None,
            "max_ele_ft": round(max_ele_ft, 0) if max_ele_ft is not None else None,
            "total_units": total_units,
            "total_media": total_media,
        },
        "days": days_payload,
    }
    return payload, media_jobs
