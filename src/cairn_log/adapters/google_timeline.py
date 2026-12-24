"""
cairn-log :: Google Maps Timeline JSON Adapter
==============================================

Parses Google Maps Location History / Timeline exports across all three common
JSON schemas without depending on ``CairnConfig``:
  1. Android on-device ``Timeline.json`` (``semanticSegments`` + ``rawSignals``)
  2. iOS on-device ``location-history.json`` (top-level segment array)
  3. Google Takeout ``Records.json`` and Semantic Location History monthly JSON
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
import json
from pathlib import Path
import re
from typing import Any

DEG_PAIR_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*°?\s*,\s*([+-]?\d+(?:\.\d+)?)\s*°?")

HIKE_TYPES: frozenset[str] = frozenset({
    "WALKING", "ON_FOOT", "HIKING", "RUNNING", "STILL", "WALKING_NORDIC",
})
DRIVE_TYPES: frozenset[str] = frozenset({
    "IN_PASSENGER_VEHICLE", "IN_VEHICLE", "DRIVING", "MOTORCYCLING", "IN_BUS",
    "IN_TAXI", "IN_TRAM", "IN_TRAIN", "IN_SUBWAY", "IN_FERRY", "CYCLING", "ON_BICYCLE",
})
FLY_TYPES: frozenset[str] = frozenset({"FLYING", "IN_AIRCRAFT"})
COARSE_RAW_SOURCES: frozenset[str] = frozenset({"CELL", "UNKNOWN_CELL"})


@dataclass(frozen=True)
class TimelinePoint:
    """Single timestamped WGS84 breadcrumb or visit edge from Google Timeline."""

    lat: float
    lon: float
    time_utc: datetime
    ele_m: float | None = None
    accuracy_m: float | None = None
    source: str = "timeline_path"
    label: str | None = None

    @property
    def ts(self) -> float:
        """UTC Unix timestamp in floating-point seconds."""
        return self.time_utc.timestamp()


@dataclass(frozen=True)
class TimelineVisit:
    """Stationary place visit interval from ``semanticSegments`` or ``placeVisit``."""

    lat: float
    lon: float
    start_utc: datetime
    end_utc: datetime
    name: str | None = None
    semantic_type: str | None = None
    probability: float | None = None


@dataclass(frozen=True)
class TimelineActivity:
    """Travel-mode segment mapped to an OpenRouteService routing profile hint."""

    start_utc: datetime
    end_utc: datetime
    activity_type: str
    mapped_profile: str | None
    start_lat: float | None = None
    start_lon: float | None = None
    end_lat: float | None = None
    end_lon: float | None = None
    distance_m: float | None = None
    probability: float | None = None


@dataclass
class TimelineDayData:
    """Points, stationary visits, and activities bucketed to a single local calendar date."""

    date_str: str
    points: list[TimelinePoint] = field(default_factory=list)
    visits: list[TimelineVisit] = field(default_factory=list)
    activities: list[TimelineActivity] = field(default_factory=list)


@dataclass(frozen=True)
class TimelineLoadResult:
    """Complete parsed Google Timeline result and filtering diagnostics."""

    source_path: Path
    formats_detected: tuple[str, ...]
    days_by_date: dict[str, TimelineDayData]
    total_points_kept: int
    total_visits_kept: int
    total_activities_kept: int
    raw_dropped_accuracy: int
    raw_dropped_source: int


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string or millisecond integer into an aware UTC datetime."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw) / 1000.0, tz=timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        val = int(text)
        sec = val / 1000.0 if val > 10_000_000_000 else float(val)
        return datetime.fromtimestamp(sec, tz=timezone.utc)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_latlng_str(raw: Any) -> tuple[float, float] | None:
    """Parse ``'32.0063°, -109.3579°'`` or ``'geo:32.0063,-109.3579'`` strings."""
    if not raw:
        return None
    text = str(raw).strip()
    if text.lower().startswith("geo:"):
        text = text[4:]
    match = DEG_PAIR_RE.search(text)
    if not match:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def _parse_e7(lat_e7: Any, lon_e7: Any) -> tuple[float, float] | None:
    """Convert Takeout ``latitudeE7`` / ``longitudeE7`` integers to decimal degrees."""
    if lat_e7 is None or lon_e7 is None:
        return None
    try:
        lat = int(lat_e7) / 1e7
        lon = int(lon_e7) / 1e7
    except (TypeError, ValueError):
        return None
    if lat > 90.0:
        lat -= 429.4967296
    if lon > 180.0:
        lon -= 429.4967296
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def _map_activity_profile(act_type: str | None) -> str | None:
    """Map a Google Timeline activity string to ``'foot-hiking'``, ``'driving-car'``, or ``'flying'``."""
    if not act_type:
        return None
    norm = act_type.strip().upper().replace(" ", "_")
    if norm in HIKE_TYPES:
        return "foot-hiking"
    if norm in DRIVE_TYPES:
        return "driving-car"
    if norm in FLY_TYPES:
        return "flying"
    return None


def _iter_spanned_dates(start_utc: datetime, end_utc: datetime, local_tz: tzinfo) -> list[str]:
    """Return all local ``YYYY-MM-DD`` dates overlapped by ``[start_utc, end_utc]``."""
    d0 = start_utc.astimezone(local_tz).date()
    d1 = end_utc.astimezone(local_tz).date()
    if d1 < d0 or (d1 - d0).days > 30:
        return [d0.strftime("%Y-%m-%d")]
    out: list[str] = []
    cur = d0
    while cur <= d1:
        out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def load_google_timeline(
    path: Path,
    *,
    local_tz: tzinfo = timezone.utc,
    target_dates: set[str] | None = None,
    include_raw_signals: bool = True,
    max_accuracy_m: float = 100.0,
) -> TimelineLoadResult:
    """Load and bucket Google Timeline breadcrumbs, visits, and activities by local date."""
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    days: dict[str, TimelineDayData] = defaultdict(lambda: TimelineDayData(date_str=""))
    formats: list[str] = []
    dropped_acc = 0
    dropped_src = 0

    def _want_date(d_str: str) -> bool:
        """Return ``True`` if ``d_str`` satisfies any caller-supplied date filter."""
        return target_dates is None or d_str in target_dates

    def _day(d_str: str) -> TimelineDayData:
        """Fetch or initialize the ``TimelineDayData`` bucket for ``d_str``."""
        bucket = days.get(d_str)
        if bucket is None:
            bucket = TimelineDayData(date_str=d_str)
            days[d_str] = bucket
        return bucket

    def _ingest_semantic_segment(seg: dict[str, Any]) -> None:
        """Extract ``timelinePath``, ``visit``, and ``activity`` items from an Android/iOS segment."""
        s_utc = _parse_iso_utc(seg.get("startTime"))
        e_utc = _parse_iso_utc(seg.get("endTime")) or s_utc

        t_path = seg.get("timelinePath")
        if isinstance(t_path, list):
            for idx, entry in enumerate(t_path):
                if not isinstance(entry, dict):
                    continue
                ll = _parse_latlng_str(entry.get("point"))
                if ll is None:
                    continue
                pt_utc = _parse_iso_utc(entry.get("time"))
                if pt_utc is None and s_utc is not None:
                    off_min = entry.get("durationMinutesOffsetFromStartTime")
                    pt_utc = s_utc + timedelta(minutes=float(off_min or (idx * 5)))
                if pt_utc is None:
                    continue
                d_str = pt_utc.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(d_str):
                    _day(d_str).points.append(
                        TimelinePoint(lat=ll[0], lon=ll[1], time_utc=pt_utc, source="timeline_path")
                    )

        visit = seg.get("visit")
        if isinstance(visit, dict) and s_utc is not None and e_utc is not None:
            top = visit.get("topCandidate") or {}
            ll = _parse_latlng_str((top.get("placeLocation") or {}).get("latLng") or top.get("placeLocation"))
            if ll is not None:
                sem = str(top.get("semanticType") or "").strip() or None
                prob = float(visit["probability"]) if visit.get("probability") is not None else None
                for d_str in _iter_spanned_dates(s_utc, e_utc, local_tz):
                    if _want_date(d_str):
                        _day(d_str).visits.append(
                            TimelineVisit(
                                lat=ll[0],
                                lon=ll[1],
                                start_utc=s_utc,
                                end_utc=e_utc,
                                name=sem,
                                semantic_type=sem,
                                probability=prob,
                            )
                        )

        act = seg.get("activity")
        if isinstance(act, dict) and s_utc is not None and e_utc is not None:
            top = act.get("topCandidate") or {}
            act_type = str(top.get("type") or "UNKNOWN")
            prof = _map_activity_profile(act_type)
            s_ll = _parse_latlng_str((act.get("start") or {}).get("latLng") or act.get("start"))
            e_ll = _parse_latlng_str((act.get("end") or {}).get("latLng") or act.get("end"))
            dist_m = float(act["distanceMeters"]) if act.get("distanceMeters") is not None else None
            prob = float(top["probability"]) if top.get("probability") is not None else None

            for d_str in _iter_spanned_dates(s_utc, e_utc, local_tz):
                if _want_date(d_str):
                    _day(d_str).activities.append(
                        TimelineActivity(
                            start_utc=s_utc,
                            end_utc=e_utc,
                            activity_type=act_type,
                            mapped_profile=prof,
                            start_lat=s_ll[0] if s_ll else None,
                            start_lon=s_ll[1] if s_ll else None,
                            end_lat=e_ll[0] if e_ll else None,
                            end_lon=e_ll[1] if e_ll else None,
                            distance_m=dist_m,
                            probability=prob,
                        )
                    )
            if s_ll is not None:
                ds0 = s_utc.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(ds0):
                    _day(ds0).points.append(
                        TimelinePoint(lat=s_ll[0], lon=s_ll[1], time_utc=s_utc, source="activity_endpoint", label=act_type)
                    )
            if e_ll is not None:
                ds1 = e_utc.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(ds1):
                    _day(ds1).points.append(
                        TimelinePoint(lat=e_ll[0], lon=e_ll[1], time_utc=e_utc, source="activity_endpoint", label=act_type)
                    )

    if isinstance(payload, dict):
        if isinstance(payload.get("semanticSegments"), list):
            formats.append("android_timeline")
            for seg in payload["semanticSegments"]:
                if isinstance(seg, dict):
                    _ingest_semantic_segment(seg)

        if include_raw_signals and isinstance(payload.get("rawSignals"), list):
            for sig in payload["rawSignals"]:
                pos = (sig.get("position") if isinstance(sig, dict) else None) or {}
                if not isinstance(pos, dict):
                    continue
                src_tag = str(pos.get("source") or "").upper()
                if src_tag in COARSE_RAW_SOURCES:
                    dropped_src += 1
                    continue
                acc = float(pos["accuracyMm"]) / 1000.0 if pos.get("accuracyMm") is not None else (
                    float(pos["accuracyMeters"]) if pos.get("accuracyMeters") is not None else None
                )
                if acc is not None and acc > max_accuracy_m:
                    dropped_acc += 1
                    continue
                ll = _parse_latlng_str(pos.get("LatLng") or pos.get("latLng"))
                t_u = _parse_iso_utc(pos.get("timestamp"))
                if ll is None or t_u is None:
                    continue
                d_str = t_u.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(d_str):
                    ele_m = float(pos["altitudeMeters"]) if pos.get("altitudeMeters") is not None else None
                    _day(d_str).points.append(
                        TimelinePoint(lat=ll[0], lon=ll[1], time_utc=t_u, ele_m=ele_m, accuracy_m=acc, source="raw_signal")
                    )

        if isinstance(payload.get("locations"), list):
            formats.append("takeout_records")
            for loc in payload["locations"]:
                if not isinstance(loc, dict):
                    continue
                acc = float(loc["accuracy"]) if loc.get("accuracy") is not None else None
                if acc is not None and acc > max_accuracy_m:
                    dropped_acc += 1
                    continue
                ll = _parse_e7(loc.get("latitudeE7"), loc.get("longitudeE7"))
                t_u = _parse_iso_utc(loc.get("timestamp") or loc.get("timestampMs"))
                if ll is None or t_u is None:
                    continue
                d_str = t_u.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(d_str):
                    ele_m = float(loc["altitude"]) if loc.get("altitude") is not None else None
                    _day(d_str).points.append(
                        TimelinePoint(lat=ll[0], lon=ll[1], time_utc=t_u, ele_m=ele_m, accuracy_m=acc, source="takeout_record")
                    )

        if isinstance(payload.get("timelineObjects"), list):
            formats.append("takeout_semantic")
            for obj in payload["timelineObjects"]:
                if not isinstance(obj, dict):
                    continue
                pv = obj.get("placeVisit")
                if isinstance(pv, dict):
                    dur = pv.get("duration") or {}
                    s_u = _parse_iso_utc(dur.get("startTimestamp") or dur.get("startTimestampMs"))
                    e_u = _parse_iso_utc(dur.get("endTimestamp") or dur.get("endTimestampMs"))
                    loc = pv.get("location") or {}
                    ll = _parse_e7(loc.get("latitudeE7"), loc.get("longitudeE7"))
                    if s_u and e_u and ll:
                        nm = str(loc.get("name") or loc.get("address") or "").strip() or None
                        for d_str in _iter_spanned_dates(s_u, e_u, local_tz):
                            if _want_date(d_str):
                                _day(d_str).visits.append(
                                    TimelineVisit(lat=ll[0], lon=ll[1], start_utc=s_u, end_utc=e_u, name=nm)
                                )
                aseg = obj.get("activitySegment")
                if isinstance(aseg, dict):
                    dur = aseg.get("duration") or {}
                    s_u = _parse_iso_utc(dur.get("startTimestamp") or dur.get("startTimestampMs"))
                    e_u = _parse_iso_utc(dur.get("endTimestamp") or dur.get("endTimestampMs"))
                    act_t = str(aseg.get("activityType") or "UNKNOWN")
                    s_ll = _parse_e7((aseg.get("startLocation") or {}).get("latitudeE7"), (aseg.get("startLocation") or {}).get("longitudeE7"))
                    e_ll = _parse_e7((aseg.get("endLocation") or {}).get("latitudeE7"), (aseg.get("endLocation") or {}).get("longitudeE7"))
                    if s_u and e_u:
                        for d_str in _iter_spanned_dates(s_u, e_u, local_tz):
                            if _want_date(d_str):
                                _day(d_str).activities.append(
                                    TimelineActivity(
                                        start_utc=s_u,
                                        end_utc=e_u,
                                        activity_type=act_t,
                                        mapped_profile=_map_activity_profile(act_t),
                                        start_lat=s_ll[0] if s_ll else None,
                                        start_lon=s_ll[1] if s_ll else None,
                                        end_lat=e_ll[0] if e_ll else None,
                                        end_lon=e_ll[1] if e_ll else None,
                                    )
                                )
                    for wpt in (aseg.get("waypointPath") or {}).get("waypoints") or []:
                        ll = _parse_e7(wpt.get("latE7"), wpt.get("lngE7"))
                        if ll and s_u:
                            d_str = s_u.astimezone(local_tz).strftime("%Y-%m-%d")
                            if _want_date(d_str):
                                _day(d_str).points.append(TimelinePoint(lat=ll[0], lon=ll[1], time_utc=s_u, source="timeline_path"))

    elif isinstance(payload, list):
        formats.append("ios_timeline")
        for seg in payload:
            if isinstance(seg, dict):
                _ingest_semantic_segment(seg)

    tot_pts = 0
    tot_vis = 0
    tot_act = 0
    ordered_days: dict[str, TimelineDayData] = {}
    for d_str in sorted(days.keys()):
        day_obj = days[d_str]
        day_obj.points.sort(key=lambda p: (p.ts, p.source))
        day_obj.visits.sort(key=lambda v: v.start_utc)
        day_obj.activities.sort(key=lambda a: a.start_utc)
        tot_pts += len(day_obj.points)
        tot_vis += len(day_obj.visits)
        tot_act += len(day_obj.activities)
        ordered_days[d_str] = day_obj

    return TimelineLoadResult(
        source_path=path,
        formats_detected=tuple(formats),
        days_by_date=ordered_days,
        total_points_kept=tot_pts,
        total_visits_kept=tot_vis,
        total_activities_kept=tot_act,
        raw_dropped_accuracy=dropped_acc,
        raw_dropped_source=dropped_src,
    )
