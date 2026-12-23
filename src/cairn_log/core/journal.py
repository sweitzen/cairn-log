"""
cairn-log :: Static HTML Trip Journal Data Model & Assembler (`core/journal.py`)
================================================================================

Builds a JSON-serializable ``JournalSiteModel`` combining resolved daily GPX
polylines, smoothed elevation profiles, ``trip_summary.md`` and
``DayXX_summary.md`` narratives, ``DayXX_YY_descriptions.md`` stories and media
captions, 3-tier camera viewing bearings, and opt-in telemetry context
(weather, field notes, biometrics, and Looney LCDA energy).

Strictly decoupled from ``cairn_log.pipeline`` and ``cairn_log.terrain`` so
every layer boundary enforced by ``tests/test_architecture.py`` remains pure.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from PIL import ExifTags, Image

from cairn_log import __version__
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.descriptions import (
    StoryUnitDescription,
    discover_description_files,
    find_duplicate_units,
    parse_description_file,
)
from cairn_log.core.energy import analyze_trip_energy
from cairn_log.core.field_notes import (
    AssignedFieldNote,
    assign_day_notes_to_units,
    load_field_notes,
)
from cairn_log.core.geo import FT_PER_MI, format_duration, haversine_m, m_to_mi
from cairn_log.core.gpx_io import (
    interpolate_gpx,
    load_gpx_dir_resolved,
    load_optional_waypoints,
    slice_gpx_points_for_unit,
)
from cairn_log.core.media_io import extract_media_item, safe_float
from cairn_log.core.photo_sources import in_date_range, match_exclude_pattern, scan_media_files
from cairn_log.core.summaries import (
    DaySummary,
    TripSummary,
    discover_day_summary_files,
    find_duplicate_day_summaries,
    find_trip_summary_file,
    parse_day_summary_file,
    parse_trip_summary_file,
)
from cairn_log.core.weather import DayTrailWeather, NightCampWeather, analyze_trip_weather

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig

UNIT_FOLDER_RE = re.compile(r"^Day(\d+)_(\d+)$", re.IGNORECASE)
ISO_DATE_DIR_RE = re.compile(r"^20\d{2}-\d{2}-\d{2}$")

COMPASS_BEARINGS_DEG: dict[str, float] = {
    "n": 0.0,
    "north": 0.0,
    "nne": 22.5,
    "north-northeast": 22.5,
    "north northeast": 22.5,
    "ne": 45.0,
    "northeast": 45.0,
    "north-east": 45.0,
    "ene": 67.5,
    "east-northeast": 67.5,
    "east northeast": 67.5,
    "e": 90.0,
    "east": 90.0,
    "ese": 112.5,
    "east-southeast": 112.5,
    "east southeast": 112.5,
    "se": 135.0,
    "southeast": 135.0,
    "south-east": 135.0,
    "sse": 157.5,
    "south-southeast": 157.5,
    "south southeast": 157.5,
    "s": 180.0,
    "south": 180.0,
    "ssw": 202.5,
    "south-southwest": 202.5,
    "south southwest": 202.5,
    "sw": 225.0,
    "southwest": 225.0,
    "south-west": 225.0,
    "wsw": 247.5,
    "west-southwest": 247.5,
    "west southwest": 247.5,
    "w": 270.0,
    "west": 270.0,
    "wnw": 292.5,
    "west-northwest": 292.5,
    "west northwest": 292.5,
    "nw": 315.0,
    "northwest": 315.0,
    "north-west": 315.0,
    "nnw": 337.5,
    "north-northwest": 337.5,
    "north northwest": 337.5,
}

CAPTION_BEARING_RE = re.compile(
    r"\b(?:looking|facing|viewing|aimed|pointing|gazing|peering|view|toward|towards)\s+"
    r"(?:straight\s+|directly\s+|due\s+|roughly\s+|nearly\s+|back\s+)?"
    r"(north-northeast|north-northwest|south-southeast|south-southwest|"
    r"east-northeast|east-southeast|west-northwest|west-southwest|"
    r"north\s+northeast|north\s+northwest|south\s+southeast|south\s+southwest|"
    r"east\s+northeast|east\s+southeast|west\s+northwest|west\s+southwest|"
    r"northeast|northwest|southeast|southwest|north-east|north-west|south-east|south-west|"
    r"north|south|east|west|"
    r"NNE|NNW|SSE|SSW|ENE|ESE|WNW|WSW|NE|NW|SE|SW|N|S|E|W)\b",
    re.IGNORECASE,
)


@dataclass
class JournalMediaTask:
    """Source-to-destination media transcoding or relative-link build job."""

    kind: str
    unit_id: str
    filename: str
    source_path: Path
    thumb_rel: str | None
    full_rel: str
    poster_rel: str | None = None
    is_gps_status: bool = False


@dataclass
class JournalBuildOptions:
    """Effective build options combining ``JournalConfig`` and CLI overrides."""

    out_dir: Path
    media_mode: str = "web"
    title_override: str | None = None
    day_args: list[str] | None = None
    run_all: bool = False
    transcode_video: bool = False
    include_weather: bool = True
    include_notes: bool = False
    include_private_notes: bool = False
    include_biometrics: bool = False
    include_energy: bool = False


@dataclass
class JournalSiteModel:
    """Complete compiled trip data payload and asset task queue for ``cairn journal``."""

    trip_title: str
    trip_slug: str
    payload: dict[str, Any]
    media_tasks: list[JournalMediaTask] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def humanize_trip_slug(slug: str) -> str:
    """Convert a trip folder slug such as ``2026-11-22-grand-canyon-np`` into a clean title."""
    cleaned = re.sub(r"^20\d{2}[-_]\d{2}[-_]\d{2}[-_]*", "", slug.strip())
    words = [w for w in re.split(r"[-_]+", cleaned or slug) if w]
    if not words:
        return slug
    acronyms = {"np", "nm", "sp", "th", "blm", "nf", "az", "ut", "co", "tx", "ca", "nm"}
    out = [w.upper() if w.lower() in acronyms else w.capitalize() for w in words]
    return " ".join(out)


def extract_camera_bearing_deg(path: Path, caption: str, kind: str) -> tuple[float | None, str | None]:
    """Resolve 3-tier camera viewing direction: EXIF GPSImgDirection -> caption regex -> None."""
    if kind == "photo" and path.is_file():
        try:
            with Image.open(path) as im:
                exif = im.getexif()
                if exif:
                    gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
                    raw_dir = gps_ifd.get(17) if gps_ifd else None
                    deg = safe_float(raw_dir)
                    if deg is not None and 0.0 <= deg <= 360.0:
                        return round(deg % 360.0, 1), "exif"
        except Exception:
            pass
    if caption:
        m = CAPTION_BEARING_RE.search(caption)
        if m:
            tok = re.sub(r"\s+", " ", m.group(1).strip().lower())
            if tok in COMPASS_BEARINGS_DEG:
                return COMPASS_BEARINGS_DEG[tok], "caption"
    return None, None


def serialize_trip_data_js(payload: dict[str, Any]) -> str:
    """Serialize ``payload`` as ``window.CAIRN_TRIP = {...};`` safe for ``file://`` loading."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    safe_body = re.sub(r"</(script)", r"<\\/\1", body, flags=re.IGNORECASE)
    safe_body = safe_body.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return f"window.CAIRN_TRIP = {safe_body};\n"


def _downsample_track_points(
    pts: list[dict],
    local_tz: Any,
    min_step_ft: float,
    max_grade_pct: float,
    max_points: int = 900,
) -> list[list[Any]]:
    """Convert GPX trackpoints into compact ``[lat, lon, ele_ft, cum_mi, grade_pct, HH:MM]`` arrays."""
    if not pts:
        return []
    n = len(pts)
    if n <= max_points:
        indices = list(range(n))
    else:
        step = (n - 1) / float(max_points - 1)
        indices = sorted({min(n - 1, int(round(i * step))) for i in range(max_points)} | {0, n - 1})

    rows: list[list[Any]] = []
    for pos, idx in enumerate(indices):
        pt = pts[idx]
        ele = pt.get("smooth_ele_ft") if pt.get("smooth_ele_ft") is not None else pt.get("ele_ft")
        cum_mi = float(pt.get("cum_mi") or 0.0)
        grade_pct = 0.0
        if pos > 0:
            prev = pts[indices[pos - 1]]
            prev_ele = prev.get("smooth_ele_ft") if prev.get("smooth_ele_ft") is not None else prev.get("ele_ft")
            dist_ft = (cum_mi - float(prev.get("cum_mi") or 0.0)) * FT_PER_MI
            if ele is not None and prev_ele is not None and dist_ft >= max(10.0, min_step_ft):
                raw_g = ((float(ele) - float(prev_ele)) / dist_ft) * 100.0
                grade_pct = max(-max_grade_pct, min(max_grade_pct, raw_g))
        t_utc = pt.get("time_utc")
        t_str = t_utc.astimezone(local_tz).strftime("%H:%M") if isinstance(t_utc, datetime) else ""
        rows.append([
            round(float(pt["lat"]), 6),
            round(float(pt["lon"]), 6),
            round(float(ele), 1) if ele is not None else None,
            round(cum_mi, 3),
            round(grade_pct, 1),
            t_str,
        ])
    return rows


def _effective_item_coords(item: dict) -> tuple[float | None, float | None]:
    """Return ``(lat, lon)`` preferring EXIF GPS for PRE/POST items and GPX along TRAIL."""
    if item.get("phase") != "TRAIL" and item.get("exif_lat") is not None and item.get("exif_lon") is not None:
        return float(item["exif_lat"]), float(item["exif_lon"])
    if item.get("lat") is not None and item.get("lon") is not None:
        return float(item["lat"]), float(item["lon"])
    if item.get("exif_lat") is not None and item.get("exif_lon") is not None:
        return float(item["exif_lat"]), float(item["exif_lon"])
    return None, None


def _format_note_text(entry: AssignedFieldNote, tz_label: str) -> str:
    """Format an ``AssignedFieldNote`` into concise reader-friendly prose with context badges."""
    note = entry.note
    badges: list[str] = []
    if entry.placement == "frame" and entry.matched_index is not None:
        badges.append(f"#{entry.matched_index:02d}")
    if entry.time_local is not None:
        badges.append(f"{entry.time_local:%H:%M} {tz_label}")
    elif note.time_str:
        badges.append(f"{note.time_str} {tz_label}")
    if entry.cum_mi is not None:
        badges.append(f"mi {entry.cum_mi:.2f}")
    if entry.ele_ft is not None:
        badges.append(f"{entry.ele_ft:,.0f} ft")
    prefix = f"**[{' · '.join(badges)}]** " if badges else ""
    return f"{prefix}{note.text}"


def _format_weather_pill(dw: DayTrailWeather | None) -> str | None:
    """Summarize daytime hike-window min/max temperature across sensors for a day header chip."""
    if dw is None or not dw.sensor_stats:
        return None
    lows = [st.temp_min_f for st in dw.sensor_stats.values() if st.sample_count > 0]
    highs = [st.temp_max_f for st in dw.sensor_stats.values() if st.sample_count > 0]
    rhs = [st.rh_avg_pct for st in dw.sensor_stats.values() if st.sample_count > 0]
    if not lows or not highs:
        return None
    rh_bit = f" ({min(rhs):.0f}% RH)" if rhs else ""
    return f"Trail {min(lows):.0f}–{max(highs):.0f}°F{rh_bit}"


def _format_night_pill(nw: NightCampWeather | None) -> str | None:
    """Summarize overnight camp microclimate low and inside/outside tent delta."""
    if nw is None or not nw.overnight_stats:
        return None
    out_st = nw.overnight_stats.get(nw.outside_sensor_id) or next(iter(nw.overnight_stats.values()), None)
    if out_st is None:
        return None
    in_st = nw.overnight_stats.get(nw.inside_sensor_id) if nw.inside_sensor_id else None
    camp = nw.camp_label or "Camp"
    if in_st is not None and nw.inside_sensor_id != nw.outside_sensor_id:
        return f"{camp} low {out_st.temp_min_f:.0f}°F out / {in_st.temp_min_f:.0f}°F tent"
    return f"{camp} overnight low {out_st.temp_min_f:.0f}°F"


def _discover_units_by_date(
    cfg: CairnConfig,
    gpx_by_date: dict[str, dict],
    desc_by_unit: dict[str, StoryUnitDescription],
) -> dict[str, list[tuple[str, list[dict], str]]]:
    """Discover per-day ``[(unit_id, items, rel_source_folder)]`` from ``output/`` or raw photo sources."""
    local_tz = cfg.trip.tz
    out_root = cfg.paths.output_dir
    discovered: dict[str, list[tuple[str, list[dict], str]]] = {}

    # 1. Primary path: exported output/<YYYY-MM-DD>/DayXX_YY/ folders on disk
    if out_root.is_dir():
        day_dirs = sorted(p for p in out_root.iterdir() if p.is_dir() and ISO_DATE_DIR_RE.match(p.name))
        for ddir in day_dirs:
            d_str = ddir.name
            u_entries: list[tuple[int, int, Path]] = []
            for child in ddir.iterdir():
                if child.is_dir():
                    m = UNIT_FOLDER_RE.match(child.name)
                    if m:
                        u_entries.append((int(m.group(1)), int(m.group(2)), child))
            u_entries.sort(key=lambda t: (t[0], t[1]))
            if not u_entries:
                continue

            day_units: list[tuple[str, list[dict], str]] = []
            for d_num, u_num, udir in u_entries:
                unit_id = f"Day{d_num:02d}_{u_num:02d}"
                items: list[dict] = []
                for mf in sorted(udir.iterdir(), key=lambda p: p.name.lower()):
                    if not mf.is_file() or mf.name.endswith("_original"):
                        continue
                    if mf.suffix.lower() not in cfg.media.all_media_exts:
                        continue
                    if match_exclude_pattern(mf.name, d_str, cfg.media.exclude_files) is not None:
                        continue
                    it = extract_media_item(mf, udir.name, cfg)
                    if it is None:
                        continue
                    t_utc = it.get("time_utc") or datetime.fromtimestamp(mf.stat().st_mtime, tz=timezone.utc)
                    it["time_utc"] = t_utc
                    it["ts"] = t_utc.timestamp()
                    it["time_local"] = t_utc.astimezone(local_tz)
                    items.append(it)
                items.sort(key=lambda x: (x["ts"], x["filename"].lower()))
                if items:
                    rel_folder = f"output/{d_str}/{udir.name}"
                    day_units.append((unit_id, items, rel_folder))
            if day_units:
                discovered[d_str] = day_units

    if discovered:
        return discovered

    # 2. Fallback path: scan raw photo_sources and partition via descriptions or max_items_per_unit
    if not cfg.paths.photos_dir.exists():
        return discovered
    try:
        scan = scan_media_files(cfg.paths.photos_dir, cfg)
    except Exception:
        return discovered

    items_by_date: dict[str, list[dict]] = defaultdict(list)
    for df in scan.media_files:
        it = extract_media_item(df.path, df.parent_folder_name, cfg)
        if it is None or it.get("time_utc") is None:
            continue
        it["ts"] = it["time_utc"].timestamp()
        it["time_local"] = it["time_utc"].astimezone(local_tz)
        d_str = it["time_local"].strftime("%Y-%m-%d")
        if not in_date_range(d_str, scan.plan.date_range):
            continue
        items_by_date[d_str].append(it)

    all_dates = sorted(set(items_by_date.keys()) | set(gpx_by_date.keys()))
    max_per_unit = max(1, cfg.story_units.max_items_per_unit)

    for day_idx, d_str in enumerate(all_dates, start=1):
        day_items = sorted(items_by_date.get(d_str, []), key=lambda x: (x["ts"], x["filename"].lower()))
        if not day_items:
            continue

        # Prefer description-defined unit memberships if DayXX_YY_descriptions.md files exist for this day
        day_descs = sorted(
            [
                desc for desc in desc_by_unit.values()
                if desc.date == d_str or (desc.date is None and desc.day_num == day_idx)
            ],
            key=lambda x: x.unit.lower(),
        )
        by_fn = {it["filename"].lower(): it for it in day_items}
        used_fns: set[str] = set()
        day_units = []

        if day_descs:
            for desc in day_descs:
                u_items = []
                for me in desc.media:
                    hit = by_fn.get(me.filename.lower())
                    if hit is not None:
                        u_items.append(hit)
                        used_fns.add(me.filename.lower())
                if u_items:
                    day_units.append((desc.unit, u_items, f"sources/{d_str}/{desc.unit}"))

        remaining = [it for it in day_items if it["filename"].lower() not in used_fns]
        if remaining and not day_units:
            manual_starts = cfg.story_units.manual_splits.get(d_str)
            if manual_starts:
                idx_by_name = {it["filename"].lower(): i for i, it in enumerate(remaining)}
                cuts = sorted({0} | {idx_by_name[Path(fn).name.lower()] for fn in manual_starts if Path(fn).name.lower() in idx_by_name})
                for u_idx, st in enumerate(cuts, start=1):
                    en = cuts[u_idx] if u_idx < len(cuts) else len(remaining)
                    uid = f"Day{day_idx:02d}_{u_idx:02d}"
                    day_units.append((uid, remaining[st:en], f"sources/{d_str}/{uid}"))
            else:
                n_chunks = max(1, math.ceil(len(remaining) / float(max_per_unit)))
                chunk_sz = math.ceil(len(remaining) / float(n_chunks))
                for c_idx in range(n_chunks):
                    chunk = remaining[c_idx * chunk_sz : (c_idx + 1) * chunk_sz]
                    if chunk:
                        uid = f"Day{day_idx:02d}_{c_idx + 1:02d}"
                        day_units.append((uid, chunk, f"sources/{d_str}/{uid}"))

        if day_units:
            discovered[d_str] = day_units

    return discovered


def _select_dates(
    all_dates: list[str],
    day_args: list[str] | None,
    run_all: bool,
    default_days: list[str] | None,
) -> list[str]:
    """Filter sorted ``YYYY-MM-DD`` trip dates according to ``--day``, ``--all``, or ``trip.default_days``."""
    if run_all:
        return all_dates
    selectors = day_args if day_args else default_days
    if not selectors:
        return all_dates

    by_num = {str(idx): d_str for idx, d_str in enumerate(all_dates, start=1)}
    chosen: list[str] = []
    seen: set[str] = set()
    for raw in selectors:
        s = raw.strip()
        m_day = re.match(r"^day(\d+)$", s, flags=re.IGNORECASE)
        key = str(int(m_day.group(1))) if m_day else (s.lstrip("0") or "0")
        hit = s if s in all_dates else by_num.get(key)
        if hit is None:
            avail = ", ".join(f"{i} ({d})" for i, d in enumerate(all_dates, start=1))
            raise ValueError(f"Unknown day selector '{raw}'. Available: {avail}")
        if hit not in seen:
            chosen.append(hit)
            seen.add(hit)
    return chosen


def _relative_posix(target: Path, base_dir: Path) -> str:
    """Compute a browser-safe relative POSIX path from ``base_dir`` to ``target``."""
    import os

    rel = os.path.relpath(target.resolve(), base_dir.resolve())
    return Path(rel).as_posix()


def build_journal_site_model(
    cfg: CairnConfig,
    options: JournalBuildOptions,
) -> JournalSiteModel:
    """Compile all trip tracks, summaries, unit narratives, media tasks, and opt-in telemetry."""
    local_tz = cfg.trip.tz
    tz_label = cfg.trip.tz_label
    trip_slug = cfg.trip_root.name if cfg.trip_root is not None else cfg.paths.output_dir.resolve().parent.name
    warnings: list[str] = []

    # 1. Load GPX tracks & waypoints
    gpx_by_date: dict[str, dict] = {}
    waypoints = load_optional_waypoints(cfg.paths.waypoints_csv)
    if cfg.paths.gpx_dir.is_dir():
        for g in load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg, tolerate_errors=True):
            if g.get("error"):
                warnings.append(f"Skipped unreadable GPX {g.get('name')}: {g.get('error')}")
                continue
            if g.get("date_local"):
                gpx_by_date[g["date_local"]] = g
                waypoints.extend(g.get("waypoints") or [])

    # 2. Load story-unit descriptions, day summaries & trip summary
    desc_by_unit: dict[str, StoryUnitDescription] = {}
    if cfg.paths.descriptions_dir.is_dir():
        raw_descs = [parse_description_file(p) for p in discover_description_files(cfg.paths.descriptions_dir)]
        dups = find_duplicate_units(raw_descs)
        if dups:
            dup_names = ", ".join(sorted(dups.keys()))
            raise ValueError(f"Duplicate story-unit description files found for: {dup_names}")
        for d_obj in raw_descs:
            desc_by_unit[d_obj.unit.lower()] = d_obj

    day_sum_by_num: dict[int, DaySummary] = {}
    day_sum_by_date: dict[str, DaySummary] = {}
    if cfg.paths.descriptions_dir.is_dir():
        raw_day_sums = [parse_day_summary_file(p) for p in discover_day_summary_files(cfg.paths.descriptions_dir)]
        dup_sums = find_duplicate_day_summaries(raw_day_sums)
        if dup_sums:
            raise ValueError(f"Duplicate DayXX_summary.md files found for: {', '.join(sorted(dup_sums.keys()))}")
        for ds in raw_day_sums:
            if ds.day_num is not None:
                day_sum_by_num[ds.day_num] = ds
            if ds.date:
                day_sum_by_date[ds.date] = ds

    trip_summary: TripSummary | None = None
    trip_sum_path = find_trip_summary_file(cfg.paths.descriptions_dir)
    if trip_sum_path is not None:
        trip_summary = parse_trip_summary_file(trip_sum_path)

    # 3. Discover per-day units & media
    units_by_date = _discover_units_by_date(cfg, gpx_by_date, desc_by_unit)
    desc_dates = {d.date for d in desc_by_unit.values() if d.date}
    all_dates = sorted(set(gpx_by_date.keys()) | set(units_by_date.keys()) | desc_dates)
    if not all_dates:
        raise FileNotFoundError(
            f"No GPX tracks, exported story units, or descriptions found under "
            f"{cfg.paths.gpx_dir}, {cfg.paths.output_dir}, or {cfg.paths.descriptions_dir}."
        )

    selected_dates = _select_dates(all_dates, options.day_args, options.run_all, cfg.trip.default_days)
    day_index_by_date = {d_str: idx for idx, d_str in enumerate(all_dates, start=1)}

    # 4. Optional telemetry engines (respecting privacy defaults)
    selected_gpx = [gpx_by_date[d] for d in selected_dates if d in gpx_by_date]
    weather_by_date: dict[str, DayTrailWeather] = {}
    night_by_evening: dict[str, NightCampWeather] = {}
    if options.include_weather and cfg.weather.enabled and selected_gpx:
        w_rep = analyze_trip_weather(cfg, gpx_tracks=selected_gpx)
        if w_rep is not None:
            weather_by_date = {dw.date_str: dw for dw in w_rep.days}
            night_by_evening = {nw.evening_date: nw for nw in w_rep.nights}

    bio_report = None
    bio_by_date: dict[str, Any] = {}
    if options.include_biometrics and cfg.biometrics.enabled and selected_gpx:
        bio_report = analyze_trip_biometrics(cfg, gpx_tracks=selected_gpx)
        if bio_report is not None:
            bio_by_date = {db.date_str: db for db in bio_report.days}

    energy_by_date: dict[str, Any] = {}
    if options.include_energy and cfg.energy.enabled and selected_gpx:
        if bio_report is None and cfg.biometrics.enabled:
            bio_report = analyze_trip_biometrics(cfg, gpx_tracks=selected_gpx)
        e_rep = analyze_trip_energy(cfg, gpx_tracks=selected_gpx, bio_report=bio_report)
        if e_rep is not None:
            energy_by_date = {de.date_str: de for de in e_rep.days}

    fn_doc = (
        load_field_notes(cfg.paths.field_notes, local_tz)
        if (options.include_notes or options.include_private_notes)
        else None
    )
    include_priv = bool(options.include_private_notes)

    # 5. Assemble day chapters, story units & media transcode tasks
    media_tasks: list[JournalMediaTask] = []
    days_payload: list[dict[str, Any]] = []
    tag_counter: Counter[str] = Counter()
    all_coords: list[tuple[float, float]] = []

    total_mi = 0.0
    total_gain = 0.0
    total_loss = 0.0
    ele_mins: list[float] = []
    ele_maxs: list[float] = []
    total_units_count = 0
    total_media_count = 0
    trip_notes_rendered: list[str] = []

    if fn_doc is not None:
        for tn in fn_doc.trip_notes:
            if tn.private and not include_priv:
                continue
            tag_prefix = f"[{' · '.join(tn.tags)}] " if tn.tags else ""
            trip_notes_rendered.append(f"{tag_prefix}{tn.text}")

    for d_str in selected_dates:
        day_num = day_index_by_date[d_str]
        day_id = f"Day{day_num:02d}"
        gpx = gpx_by_date.get(d_str)
        day_sum = day_sum_by_date.get(d_str) or day_sum_by_num.get(day_num)

        if gpx:
            total_mi += float(gpx["total_mi"])
            total_gain += float(gpx["total_gain_ft"])
            total_loss += float(gpx["total_loss_ft"])
            if gpx.get("min_ele_ft") is not None:
                ele_mins.append(float(gpx["min_ele_ft"]))
            if gpx.get("max_ele_ft") is not None:
                ele_maxs.append(float(gpx["max_ele_ft"]))

        # Interpolate GPX telemetry onto every item in this day's units
        raw_day_units = units_by_date.get(d_str, [])
        unit_summaries_for_notes: list[dict] = []
        for uid, u_items, _src_folder in raw_day_units:
            for it in u_items:
                if gpx and gpx.get("points"):
                    interp = interpolate_gpx(gpx, it["ts"])
                    it.update(interp)
                else:
                    it.setdefault("phase", "PRE")
                    it.setdefault("lat", it.get("exif_lat"))
                    it.setdefault("lon", it.get("exif_lon"))
                    it.setdefault("ele_ft", it.get("exif_ele_ft"))
                    it.setdefault("cum_mi", None)
            unit_summaries_for_notes.append({"unit_id": uid, "items": u_items})

        notes_plan = (
            assign_day_notes_to_units(
                fn_doc,
                date_str=d_str,
                gpx=gpx,
                unit_summaries=unit_summaries_for_notes,
                cfg=cfg,
                include_private=include_priv,
            )
            if (fn_doc is not None and gpx is not None)
            else None
        )

        # Optional static DayXX_overview_map.jpg card
        maps_dir = (
            (cfg.paths.output_dir / d_str / cfg.maps.output_subdir)
            if cfg.maps.output_subdir
            else (cfg.paths.output_dir / d_str)
        )
        ov_map_src = maps_dir / f"{day_id}_overview_map.jpg"
        ov_map_rel: str | None = None
        if ov_map_src.is_file():
            if options.media_mode == "link-local":
                ov_map_rel = _relative_posix(ov_map_src, options.out_dir)
            else:
                ov_map_rel = f"media/maps/{day_id}_overview_map.webp"
                media_tasks.append(
                    JournalMediaTask(
                        kind="map",
                        unit_id=day_id,
                        filename=ov_map_src.name,
                        source_path=ov_map_src,
                        thumb_rel=None,
                        full_rel=ov_map_rel,
                    )
                )

        units_payload: list[dict[str, Any]] = []
        for uid, u_items, src_folder in raw_day_units:
            total_units_count += 1
            desc = desc_by_unit.get(uid.lower())
            media_lookup = desc.media_by_filename if desc is not None else {}

            # Unit map card if rendered by `cairn maps`
            u_map_src = maps_dir / f"{uid}_map.jpg"
            u_map_rel: str | None = None
            if u_map_src.is_file():
                if options.media_mode == "link-local":
                    u_map_rel = _relative_posix(u_map_src, options.out_dir)
                else:
                    u_map_rel = f"media/maps/{uid}_map.webp"
                    media_tasks.append(
                        JournalMediaTask(
                            kind="map",
                            unit_id=uid,
                            filename=u_map_src.name,
                            source_path=u_map_src,
                            thumb_rel=None,
                            full_rel=u_map_rel,
                        )
                    )

            unit_coords: list[tuple[float, float]] = []
            media_payload: list[dict[str, Any]] = []
            seen_stems: set[str] = set()
            for idx, it in enumerate(u_items, start=1):
                total_media_count += 1
                fn = it["filename"]
                raw_stem = Path(fn).stem
                stem = raw_stem if raw_stem.lower() not in seen_stems else f"{raw_stem}_{Path(fn).suffix.lstrip('.')}"
                seen_stems.add(stem.lower())
                kind = it["kind"]
                me = media_lookup.get(fn.lower())
                caption = me.description if me is not None else ""

                lat, lon = _effective_item_coords(it)
                if lat is not None and lon is not None:
                    unit_coords.append((lat, lon))
                    all_coords.append((lat, lon))

                bearing_deg, bearing_src = extract_camera_bearing_deg(it["path"], caption, kind)

                thumb_rel = f"media/thumbs/{uid}/{stem}.webp"
                poster_rel: str | None = None
                if kind == "photo":
                    if options.media_mode == "link-local":
                        full_rel = _relative_posix(it["path"], options.out_dir)
                    else:
                        full_rel = f"media/full/{uid}/{stem}.webp"
                else:
                    poster_rel = thumb_rel
                    if options.media_mode == "link-local":
                        full_rel = _relative_posix(it["path"], options.out_dir)
                    elif options.transcode_video:
                        full_rel = f"media/full/{uid}/{stem}.mp4"
                    else:
                        full_rel = f"media/full/{uid}/{fn}"

                media_tasks.append(
                    JournalMediaTask(
                        kind=kind,
                        unit_id=uid,
                        filename=fn,
                        source_path=it["path"],
                        thumb_rel=thumb_rel,
                        full_rel=full_rel,
                        poster_rel=poster_rel,
                        is_gps_status=bool(it.get("is_gps_status", False)),
                    )
                )

                media_payload.append({
                    "index": idx,
                    "filename": fn,
                    "kind": kind,
                    "is_gps_status": bool(it.get("is_gps_status", False)),
                    "thumb": thumb_rel,
                    "full": full_rel,
                    "poster": poster_rel,
                    "caption": caption,
                    "time_local": it["time_local"].strftime("%I:%M:%S %p").lstrip("0") if it.get("time_local") else None,
                    "cum_mi": round(float(it["cum_mi"]), 2) if it.get("cum_mi") is not None else None,
                    "ele_ft": round(float(it["ele_ft"]), 0) if it.get("ele_ft") is not None else None,
                    "lat": round(lat, 6) if lat is not None else None,
                    "lon": round(lon, 6) if lon is not None else None,
                    "bearing_deg": bearing_deg,
                    "bearing_source": bearing_src,
                })

            # Slice GPX polyline for this unit
            u_track: list[list[float]] = []
            if gpx and gpx.get("points") and u_items:
                sliced = slice_gpx_points_for_unit(gpx, {"items": u_items})
                u_track = [[round(float(p["lat"]), 6), round(float(p["lon"]), 6)] for p in sliced]
            elif len(unit_coords) >= 2:
                u_track = [[round(c[0], 6), round(c[1], 6)] for c in unit_coords]

            center_pt: list[float] | None = None
            if unit_coords:
                mid = unit_coords[len(unit_coords) // 2]
                center_pt = [round(mid[0], 6), round(mid[1], 6)]

            # Telemetry labels (prefer authored frontmatter, fall back to computed)
            mi_start_num = float(u_items[0]["cum_mi"]) if (u_items and u_items[0].get("cum_mi") is not None) else None
            mi_end_num = float(u_items[-1]["cum_mi"]) if (u_items and u_items[-1].get("cum_mi") is not None) else None
            auto_mile = (
                f"{mi_start_num:.2f}–{mi_end_num:.2f} mi"
                if (mi_start_num is not None and mi_end_num is not None and abs(mi_end_num - mi_start_num) >= 0.01)
                else (f"{mi_start_num:.2f} mi" if mi_start_num is not None else None)
            )
            eles = [float(x["ele_ft"]) for x in u_items if x.get("ele_ft") is not None]
            auto_ele = f"{eles[0]:,.0f} → {eles[-1]:,.0f} ft" if eles else None
            auto_time = None
            if u_items and u_items[0].get("time_local") and u_items[-1].get("time_local"):
                t0 = u_items[0]["time_local"]
                t1 = u_items[-1]["time_local"]
                dur = format_duration((u_items[-1]["ts"] - u_items[0]["ts"]))
                auto_time = f"{t0.strftime('%I:%M %p').lstrip('0')} – {t1.strftime('%I:%M %p').lstrip('0')} {tz_label} ({dur})"

            u_tags = list(desc.tags) if desc is not None else []
            for tg in u_tags:
                if not UNIT_FOLDER_RE.match(tg):
                    tag_counter[tg] += 1

            unit_notes_list = (
                [_format_note_text(en, tz_label) for en in notes_plan.unit_notes.get(uid, [])]
                if notes_plan is not None
                else []
            )

            units_payload.append({
                "unit_id": uid,
                "date": (desc.date if (desc and desc.date) else d_str),
                "title": (desc.title if (desc and desc.title) else uid),
                "location": desc.location if desc else None,
                "trail_mile": (desc.trail_mile if (desc and desc.trail_mile) else auto_mile),
                "mile_start_num": round(mi_start_num, 3) if mi_start_num is not None else None,
                "mile_end_num": round(mi_end_num, 3) if mi_end_num is not None else None,
                "elevation_ft": (desc.elevation_ft if (desc and desc.elevation_ft) else auto_ele),
                "time": (desc.time if (desc and desc.time) else auto_time),
                "tags": u_tags,
                "story": desc.story if desc else "",
                "notes": unit_notes_list,
                "unit_map": u_map_rel,
                "source_folder": src_folder,
                "center": center_pt,
                "track": u_track,
                "media": media_payload,
            })

        day_track = (
            _downsample_track_points(
                gpx["points"],
                local_tz=local_tz,
                min_step_ft=cfg.telemetry.min_grade_step_ft,
                max_grade_pct=cfg.telemetry.max_abs_grade_pct,
            )
            if (gpx and gpx.get("points"))
            else []
        )
        for pt_row in day_track:
            all_coords.append((pt_row[0], pt_row[1]))

        route_title = (
            (day_sum.route if (day_sum and day_sum.route) else None)
            or (gpx["route_title"] if gpx else f"Day {day_num}")
        )
        ele_range_lbl = None
        if day_sum and day_sum.elevation_ft:
            ele_range_lbl = day_sum.elevation_ft
        elif gpx and gpx.get("start_ele_ft") is not None and gpx.get("end_ele_ft") is not None:
            net_v = float(gpx["end_ele_ft"]) - float(gpx["start_ele_ft"])
            ele_range_lbl = f"{gpx['start_ele_ft']:,.0f} → {gpx['end_ele_ft']:,.0f} ft (net {net_v:+,.0f} ft)"

        active_win = None
        if day_sum and day_sum.time:
            active_win = day_sum.time
        elif gpx and gpx.get("start_local") and gpx.get("end_local"):
            dur_s = (gpx["end_local"] - gpx["start_local"]).total_seconds()
            active_win = f"{gpx['start_local']:%H:%M}–{gpx['end_local']:%H:%M} {tz_label} ({format_duration(dur_s)})"

        bio_pill: str | None = None
        db = bio_by_date.get(d_str)
        if db is not None:
            b_bits: list[str] = []
            if db.day_total_steps > 0:
                b_bits.append(f"{db.day_total_steps:,} steps")
            if db.hr_avg_bpm is not None:
                b_bits.append(f"avg {db.hr_avg_bpm:.0f} bpm")
            if db.glucose_avg_mg_dl is not None:
                b_bits.append(f"CGM {db.glucose_avg_mg_dl:.0f} mg/dL")
            if b_bits:
                bio_pill = " · ".join(b_bits)

        energy_pill: str | None = None
        de = energy_by_date.get(d_str)
        if de is not None:
            energy_pill = (
                f"Pack {de.pack_start_lb:.1f}→{de.pack_end_lb:.1f} lb · "
                f"TDEE {de.total_tdee_kcal:,.0f} kcal / In {de.intake_kcal:,.0f} kcal"
            )

        day_notes_list = (
            [_format_note_text(en, tz_label) for en in notes_plan.day_notes]
            if notes_plan is not None
            else []
        )

        if day_sum:
            for tg in day_sum.tags:
                if not re.match(r"^day\d+$", tg, flags=re.IGNORECASE):
                    tag_counter[tg] += 1

        days_payload.append({
            "day_num": day_num,
            "day_id": day_id,
            "date": d_str,
            "title": day_sum.title if (day_sum and day_sum.title) else route_title,
            "route_title": route_title,
            "distance_mi": round(float(gpx["total_mi"]), 2) if gpx else None,
            "gain_ft": round(float(gpx["total_gain_ft"]), 0) if gpx else None,
            "loss_ft": round(float(gpx["total_loss_ft"]), 0) if gpx else None,
            "ele_range_label": ele_range_lbl,
            "active_window": active_win,
            "summary": day_sum.summary if day_sum else "",
            "overview_map": ov_map_rel,
            "weather_summary": _format_weather_pill(weather_by_date.get(d_str)),
            "night_summary": _format_night_pill(night_by_evening.get(d_str)),
            "biometrics_summary": bio_pill,
            "energy_summary": energy_pill,
            "day_notes": day_notes_list,
            "track": day_track,
            "units": units_payload,
        })

    # Compute geographic center & date span
    if all_coords:
        avg_lat = sum(c[0] for c in all_coords) / len(all_coords)
        avg_lon = sum(c[1] for c in all_coords) / len(all_coords)
        center = [round(avg_lat, 5), round(avg_lon, 5)]
    else:
        center = [36.06, -112.14]

    date_span = (
        (trip_summary.dates if (trip_summary and trip_summary.dates) else None)
        or (selected_dates[0] if len(selected_dates) == 1 else f"{selected_dates[0]} → {selected_dates[-1]}")
    )
    trip_title = (
        options.title_override
        or (trip_summary.title if (trip_summary and trip_summary.title) else None)
        or humanize_trip_slug(trip_slug)
    )

    sorted_tags = [
        {"tag": tg, "count": cnt}
        for tg, cnt in sorted(tag_counter.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    ]

    # Measure total route displacement as sanity metadata
    span_mi = 0.0
    if len(all_coords) >= 2:
        span_mi = m_to_mi(haversine_m(all_coords[0][0], all_coords[0][1], all_coords[-1][0], all_coords[-1][1]))

    payload: dict[str, Any] = {
        "cairn_version": __version__,
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trip_slug": trip_slug,
        "title": trip_title,
        "date_span": date_span,
        "tz_label": tz_label,
        "center": center,
        "tags": list(trip_summary.tags) if trip_summary else [],
        "intro": trip_summary.intro if trip_summary else "",
        "outro": trip_summary.outro if trip_summary else "",
        "trip_notes": trip_notes_rendered,
        "all_tags": sorted_tags,
        "stats": {
            "days": len(days_payload),
            "total_mi": round(total_mi, 2),
            "endpoint_span_mi": round(span_mi, 2),
            "total_gain_ft": round(total_gain, 0),
            "total_loss_ft": round(total_loss, 0),
            "min_ele_ft": round(min(ele_mins), 0) if ele_mins else None,
            "max_ele_ft": round(max(ele_maxs), 0) if ele_maxs else None,
            "total_units": total_units_count,
            "total_media": total_media_count,
        },
        "settings": {
            "media_mode": options.media_mode,
            "default_basemap": cfg.journal.default_basemap,
            "show_gps_status_default": cfg.journal.show_gps_status_default,
            "instagram_max_chars": cfg.tagging.instagram_story_max_chars,
        },
        "days": days_payload,
    }

    return JournalSiteModel(
        trip_title=trip_title,
        trip_slug=trip_slug,
        payload=payload,
        media_tasks=media_tasks,
        warnings=warnings,
    )
