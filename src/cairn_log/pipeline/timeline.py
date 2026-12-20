"""
cairn-log :: Google Maps Timeline JSON Parser & Photo-Fusion Helpers
====================================================================

Purpose
-------
Parses exported Google Maps Timeline JSON files locally (strictly read-only,
zero external dependencies beyond Python stdlib) and prepares timestamped
visits, route breadcrumbs, travel-mode activities, and filtered raw GPS
signals for fusion with geotagged photos inside ``photos_to_gpx.py``.

Supported Google Timeline Export Formats (Auto-Detected)
--------------------------------------------------------
1. **Android On-Device Export (``Timeline.json``):**
   Root JSON object containing ``semanticSegments`` (``visit``, ``activity``,
   ``timelinePath``) and optional ``rawSignals`` (``position`` fixes with
   ``LatLng``, ``accuracyMeters``, ``altitudeMeters``, ``source``, ``timestamp``).
2. **iPhone On-Device Export (``location-history.json``):**
   Root JSON list of segment objects containing ``visit``, ``activity``, and
   ``timelinePath`` with ``"geo:lat,lon"`` coordinates and minute offsets
   (``durationMinutesOffsetFromStartTime``).
3. **Legacy Google Takeout ``Records.json``:**
   Root JSON object with ``locations`` array using E7 integer coordinates
   (``latitudeE7`` / ``longitudeE7``) and ``timestamp`` / ``timestampMs``.
4. **Legacy Google Takeout Monthly ``Semantic Location History``:**
   Root JSON object with ``timelineObjects`` containing ``placeVisit`` and
   ``activitySegment`` entries (including ``waypointPath`` and
   ``simplifiedRawPath``). Also supports pointing at a folder of monthly JSONs.

Fusion Safeguards
-----------------
- **Target-date filtering:** Multi-year Timeline exports (often 20–100+ MB) are
  filtered strictly to the selected local trip dates (``cfg.trip.timezone``).
- **Accuracy & cell-tower filtering:** Discards coarse ``rawSignals`` /
  ``Records.json`` fixes exceeding ``photo_gpx.timeline_max_accuracy_m``
  (default ``100 m``) and unrated ``CELL`` pings.
- **Photo-EXIF priority:** Suppresses Timeline breadcrumbs falling within
  ``±photo_gpx.timeline_photo_priority_sec`` of any photo capture so high-precision
  photo EXIF anchors always win locally without zig-zagging.
- **Broad National-Park visit guard:** Skips injecting a ``visit`` centroid when
  photos or moving ``timelinePath`` points during that same visit window roam
  more than 500 ft away (preventing a broad park/visitor-center visit pin from
  dragging a backcountry hike back to the trailhead mid-day).
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.geo import haversine_m, m_to_mi


# =============================================================================
# Coordinate & Activity Mapping Constants
# =============================================================================

# Matches Android degree-sign format ("32.0063°, -109.3579°"), plain "lat, lon",
# and iOS "geo:32.0063,-109.3579" strings.
LATLNG_STR_RE = re.compile(
    r"^\s*(?:geo:)?\s*([+-]?\d+(?:\.\d+)?)\s*°?\s*,\s*([+-]?\d+(?:\.\d+)?)\s*°?\s*$",
    re.IGNORECASE,
)

# Map Google Timeline semantic activity types to ORS routing hints
HIKE_ACTIVITY_TYPES: frozenset[str] = frozenset({
    "WALKING",
    "HIKING",
    "ON_FOOT",
    "RUNNING",
    "JOGGING",
    "WALKING_NORDIC",
    "SKIING",
    "SNOWSHOEING",
})

DRIVE_ACTIVITY_TYPES: frozenset[str] = frozenset({
    "IN_PASSENGER_VEHICLE",
    "IN_VEHICLE",
    "DRIVING",
    "IN_CAR",
    "IN_BUS",
    "IN_TAXI",
    "MOTORCYCLING",
    "IN_ROAD_VEHICLE",
})

FLYING_ACTIVITY_TYPES: frozenset[str] = frozenset({
    "FLYING",
    "IN_AIRPLANE",
})

# Max roaming radius (meters) before a Google Timeline "visit" is considered a
# misclassified hike/roam (e.g., an entire National Park logged as one visit)
MAX_STATIONARY_VISIT_ROAM_M = 152.4  # 500 ft


# =============================================================================
# Data Models
# =============================================================================

@dataclass(frozen=True)
class TimelinePoint:
    """Single timestamped coordinate extracted from Google Maps Timeline."""

    lat: float
    lon: float
    time_utc: datetime
    ele_m: float | None = None
    accuracy_m: float | None = None
    source: str = "timeline_path"  # timeline_path | raw_signal | visit_start | visit_end | parking | activity_endpoint | records
    label: str | None = None

    @property
    def ts(self) -> float:
        """UNIX epoch seconds (UTC)."""
        return self.time_utc.timestamp()


@dataclass(frozen=True)
class TimelineVisit:
    """Stationary stay window extracted from a Timeline ``visit`` / ``placeVisit``."""

    lat: float
    lon: float
    start_utc: datetime
    end_utc: datetime
    semantic_type: str | None = None
    place_id: str | None = None
    name: str | None = None
    probability: float | None = None

    @property
    def duration_sec(self) -> float:
        """Stay duration in seconds."""
        return max(0.0, (self.end_utc - self.start_utc).total_seconds())


@dataclass(frozen=True)
class TimelineActivity:
    """Travel segment with Google's inferred mode (walking, driving, flying, etc.)."""

    start_utc: datetime
    end_utc: datetime
    activity_type: str
    mapped_profile: str | None  # "foot-hiking", "driving-car", "flying", or None
    start_lat: float | None = None
    start_lon: float | None = None
    end_lat: float | None = None
    end_lon: float | None = None
    distance_m: float | None = None
    probability: float | None = None


@dataclass
class TimelineDayData:
    """All Timeline breadcrumbs, visits, and travel activities for one local date."""

    date_str: str
    points: list[TimelinePoint] = field(default_factory=list)
    visits: list[TimelineVisit] = field(default_factory=list)
    activities: list[TimelineActivity] = field(default_factory=list)


@dataclass
class TimelineLoadResult:
    """Loaded Google Timeline summary keyed by local ISO date (``YYYY-MM-DD``)."""

    source_path: Path
    formats_detected: tuple[str, ...]
    days_by_date: dict[str, TimelineDayData] = field(default_factory=dict)
    total_points_kept: int = 0
    total_visits_kept: int = 0
    total_activities_kept: int = 0
    raw_dropped_accuracy: int = 0
    raw_dropped_source: int = 0


# =============================================================================
# Parsing Primitives (Coordinates, Timestamps, Numbers, Activity Modes)
# =============================================================================

def _safe_float(val: Any) -> float | None:
    """Coerce a JSON number or numeric string to finite ``float``, or ``None``."""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _valid_latlon(lat: float | None, lon: float | None) -> tuple[float, float] | None:
    """Validate WGS84 coordinate bounds and reject ``(0, 0)`` Null Island."""
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if lat == 0.0 and lon == 0.0:
        return None
    return (lat, lon)


def parse_timeline_latlon(raw: Any) -> tuple[float, float] | None:
    """Parse any Google Timeline coordinate representation into ``(lat, lon)``.

    Handles:
      - Android degree strings: ``"32.0063°, -109.3579°"``
      - iOS geo URIs: ``"geo:32.0063,-109.3579"``
      - Nested dicts with ``latLng`` / ``LatLng`` / ``latitudeE7``+``longitudeE7`` / ``lat``+``lng``
    """
    if raw is None:
        return None

    if isinstance(raw, str):
        m = LATLNG_STR_RE.match(raw)
        if not m:
            return None
        return _valid_latlon(_safe_float(m.group(1)), _safe_float(m.group(2)))

    if isinstance(raw, dict):
        for key in ("latLng", "LatLng", "point", "placeLocation"):
            if key in raw and raw[key] is not None:
                parsed = parse_timeline_latlon(raw[key])
                if parsed is not None:
                    return parsed
        if "latitudeE7" in raw and "longitudeE7" in raw:
            lat_e7 = _safe_float(raw.get("latitudeE7"))
            lon_e7 = _safe_float(raw.get("longitudeE7"))
            if lat_e7 is not None and lon_e7 is not None:
                return _valid_latlon(lat_e7 / 1e7, lon_e7 / 1e7)
        if "latE7" in raw and "lngE7" in raw:
            lat_e7 = _safe_float(raw.get("latE7"))
            lon_e7 = _safe_float(raw.get("lngE7"))
            if lat_e7 is not None and lon_e7 is not None:
                return _valid_latlon(lat_e7 / 1e7, lon_e7 / 1e7)
        if "lat" in raw and ("lon" in raw or "lng" in raw):
            return _valid_latlon(_safe_float(raw.get("lat")), _safe_float(raw.get("lon", raw.get("lng"))))
        if "latitude" in raw and "longitude" in raw:
            return _valid_latlon(_safe_float(raw.get("latitude")), _safe_float(raw.get("longitude")))

    return None


def parse_timeline_timestamp(raw: Any) -> datetime | None:
    """Parse ISO-8601 strings or Unix epoch seconds/milliseconds into UTC ``datetime``."""
    if raw is None or isinstance(raw, bool):
        return None

    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return None
        # Distinguish milliseconds (>= 1e11) from seconds
        sec = val / 1000.0 if val >= 1e11 else val
        try:
            return datetime.fromtimestamp(sec, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    s = str(raw).strip()
    if not s:
        return None

    # Numeric epoch stored as string (e.g., legacy timestampMs)
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return parse_timeline_timestamp(float(s))

    # ISO-8601 string (handles trailing 'Z', fractional seconds, and ±HH:MM offsets)
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def map_activity_type_to_profile(raw_type: str | None) -> str | None:
    """Map a Google Timeline activity string to ``'foot-hiking'``, ``'driving-car'``, ``'flying'``, or ``None``."""
    if not raw_type:
        return None
    norm = re.sub(r"[^A-Za-z0-9]+", "_", str(raw_type).strip().upper()).strip("_")
    if norm in HIKE_ACTIVITY_TYPES:
        return "foot-hiking"
    if norm in DRIVE_ACTIVITY_TYPES:
        return "driving-car"
    if norm in FLYING_ACTIVITY_TYPES:
        return "flying"
    return None


def _dates_spanned(start_utc: datetime, end_utc: datetime, local_tz: tzinfo) -> list[str]:
    """Return all local calendar dates ``YYYY-MM-DD`` overlapped by ``[start_utc, end_utc]``."""
    d0 = start_utc.astimezone(local_tz).date()
    d1 = end_utc.astimezone(local_tz).date()
    if d1 < d0:
        d0, d1 = d1, d0
    # Cap runaway spans (e.g., corrupt 30-day segment) at 14 days
    if (d1 - d0).days > 14:
        return [d0.strftime("%Y-%m-%d")]
    out: list[str] = []
    cur = d0
    while cur <= d1:
        out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


# =============================================================================
# Format-Specific Parsers (Android, iOS, Legacy Records, Legacy Semantic)
# =============================================================================

def _parse_semantic_segments_list(
    segments: list[Any],
    local_tz: tzinfo,
    target_dates: set[str] | None,
    days_by_date: dict[str, TimelineDayData],
) -> None:
    """Parse modern Android ``semanticSegments`` or iOS root segment arrays."""
    def _day_bucket(d_str: str) -> TimelineDayData:
        if d_str not in days_by_date:
            days_by_date[d_str] = TimelineDayData(date_str=d_str)
        return days_by_date[d_str]

    def _want_date(d_str: str) -> bool:
        return target_dates is None or d_str in target_dates

    for seg in segments:
        if not isinstance(seg, dict):
            continue

        seg_start = parse_timeline_timestamp(seg.get("startTime"))
        seg_end = parse_timeline_timestamp(seg.get("endTime")) or seg_start

        # Fast date skip when segment window doesn't touch any requested date
        if seg_start is not None and seg_end is not None and target_dates is not None:
            spanned = _dates_spanned(seg_start, seg_end, local_tz)
            if not any(d in target_dates for d in spanned):
                continue

        # 1. timelinePath breadcrumbs
        tpath = seg.get("timelinePath")
        if isinstance(tpath, list):
            for entry in tpath:
                if not isinstance(entry, dict):
                    continue
                coords = parse_timeline_latlon(entry.get("point"))
                if coords is None:
                    continue
                pt_time = parse_timeline_timestamp(entry.get("time"))
                if pt_time is None and seg_start is not None:
                    off_min = _safe_float(entry.get("durationMinutesOffsetFromStartTime"))
                    if off_min is not None:
                        pt_time = seg_start + timedelta(minutes=off_min)
                if pt_time is None:
                    continue
                d_str = pt_time.astimezone(local_tz).strftime("%Y-%m-%d")
                if not _want_date(d_str):
                    continue
                _day_bucket(d_str).points.append(
                    TimelinePoint(
                        lat=coords[0],
                        lon=coords[1],
                        time_utc=pt_time,
                        source="timeline_path",
                    )
                )

        # 2. visit (stationary stay window)
        visit = seg.get("visit")
        if isinstance(visit, dict) and seg_start is not None and seg_end is not None:
            visit_prob = _safe_float(visit.get("probability"))
            top = visit.get("topCandidate") if isinstance(visit.get("topCandidate"), dict) else {}
            cand_prob = _safe_float(top.get("probability"))
            coords = parse_timeline_latlon(top.get("placeLocation")) or parse_timeline_latlon(visit.get("placeLocation"))
            if coords is not None:
                # Filter very low-confidence phantom visits
                if (visit_prob is None or visit_prob >= 0.25) and (cand_prob is None or cand_prob >= 0.15):
                    v_obj = TimelineVisit(
                        lat=coords[0],
                        lon=coords[1],
                        start_utc=seg_start,
                        end_utc=max(seg_start, seg_end),
                        semantic_type=str(top.get("semanticType") or "").strip() or None,
                        place_id=str(top.get("placeId") or top.get("placeID") or "").strip() or None,
                        probability=visit_prob if visit_prob is not None else cand_prob,
                    )
                    for d_str in _dates_spanned(v_obj.start_utc, v_obj.end_utc, local_tz):
                        if _want_date(d_str):
                            _day_bucket(d_str).visits.append(v_obj)

        # 3. activity (travel mode + start/end/parking anchors)
        activity = seg.get("activity")
        if isinstance(activity, dict) and seg_start is not None and seg_end is not None:
            top = activity.get("topCandidate") if isinstance(activity.get("topCandidate"), dict) else {}
            act_type = str(top.get("type") or activity.get("type") or "UNKNOWN").strip()
            mapped_prof = map_activity_type_to_profile(act_type)
            start_ll = parse_timeline_latlon(activity.get("start"))
            end_ll = parse_timeline_latlon(activity.get("end"))
            dist_m = _safe_float(activity.get("distanceMeters"))
            prob = _safe_float(top.get("probability")) or _safe_float(activity.get("probability"))

            act_obj = TimelineActivity(
                start_utc=seg_start,
                end_utc=max(seg_start, seg_end),
                activity_type=act_type,
                mapped_profile=mapped_prof,
                start_lat=start_ll[0] if start_ll else None,
                start_lon=start_ll[1] if start_ll else None,
                end_lat=end_ll[0] if end_ll else None,
                end_lon=end_ll[1] if end_ll else None,
                distance_m=dist_m,
                probability=prob,
            )
            for d_str in _dates_spanned(act_obj.start_utc, act_obj.end_utc, local_tz):
                if _want_date(d_str):
                    _day_bucket(d_str).activities.append(act_obj)

            # Activity start/end anchors help bridge gaps when timelinePath is sparse
            if start_ll is not None:
                d0 = seg_start.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(d0):
                    _day_bucket(d0).points.append(
                        TimelinePoint(
                            lat=start_ll[0],
                            lon=start_ll[1],
                            time_utc=seg_start,
                            source="activity_endpoint",
                            label=f"start:{act_type.lower()}",
                        )
                    )
            if end_ll is not None:
                d1 = seg_end.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(d1):
                    _day_bucket(d1).points.append(
                        TimelinePoint(
                            lat=end_ll[0],
                            lon=end_ll[1],
                            time_utc=seg_end,
                            source="activity_endpoint",
                            label=f"end:{act_type.lower()}",
                        )
                    )

            # Optional parking marker (great anchor for trailhead parking lots!)
            parking = activity.get("parking")
            if isinstance(parking, dict):
                park_ll = parse_timeline_latlon(parking.get("location"))
                park_t = parse_timeline_timestamp(parking.get("startTime")) or seg_end
                if park_ll is not None and park_t is not None:
                    dp_s = park_t.astimezone(local_tz).strftime("%Y-%m-%d")
                    if _want_date(dp_s):
                        _day_bucket(dp_s).points.append(
                            TimelinePoint(
                                lat=park_ll[0],
                                lon=park_ll[1],
                                time_utc=park_t,
                                source="parking",
                                label="parking",
                            )
                        )


def _parse_raw_signals_list(
    raw_signals: list[Any],
    local_tz: tzinfo,
    target_dates: set[str] | None,
    max_accuracy_m: float,
    days_by_date: dict[str, TimelineDayData],
) -> tuple[int, int]:
    """Parse Android ``rawSignals[].position`` fixes with accuracy & source filtering.

    Returns:
        Tuple ``(dropped_accuracy_count, dropped_source_count)``.
    """
    dropped_acc = 0
    dropped_src = 0

    for sig in raw_signals:
        if not isinstance(sig, dict):
            continue
        pos = sig.get("position")
        if not isinstance(pos, dict):
            continue

        t_utc = parse_timeline_timestamp(pos.get("timestamp") or sig.get("timestamp"))
        if t_utc is None:
            continue
        d_str = t_utc.astimezone(local_tz).strftime("%Y-%m-%d")
        if target_dates is not None and d_str not in target_dates:
            continue

        coords = parse_timeline_latlon(pos)
        if coords is None:
            continue

        acc_m = _safe_float(pos.get("accuracyMeters") if "accuracyMeters" in pos else pos.get("accuracy"))
        src = str(pos.get("source") or "UNKNOWN").strip().upper()

        if acc_m is not None and acc_m > max_accuracy_m:
            dropped_acc += 1
            continue
        if acc_m is None and src == "CELL":
            dropped_src += 1
            continue

        alt_m = _safe_float(pos.get("altitudeMeters") if "altitudeMeters" in pos else pos.get("altitude"))
        # Ignore 0.0 placeholder altitudes emitted on some Android cell/wifi readings
        if alt_m is not None and (alt_m == 0.0 or not (-500.0 <= alt_m <= 9000.0)):
            alt_m = None

        if d_str not in days_by_date:
            days_by_date[d_str] = TimelineDayData(date_str=d_str)
        days_by_date[d_str].points.append(
            TimelinePoint(
                lat=coords[0],
                lon=coords[1],
                time_utc=t_utc,
                ele_m=alt_m,
                accuracy_m=acc_m,
                source="raw_signal",
                label=src.lower(),
            )
        )

    return dropped_acc, dropped_src


def _parse_legacy_records_locations(
    locations: list[Any],
    local_tz: tzinfo,
    target_dates: set[str] | None,
    max_accuracy_m: float,
    days_by_date: dict[str, TimelineDayData],
) -> tuple[int, int]:
    """Parse legacy Google Takeout ``Records.json`` ``locations`` entries."""
    dropped_acc = 0
    dropped_src = 0

    for loc in locations:
        if not isinstance(loc, dict):
            continue
        t_utc = parse_timeline_timestamp(loc.get("timestamp") or loc.get("timestampMs"))
        if t_utc is None:
            continue
        d_str = t_utc.astimezone(local_tz).strftime("%Y-%m-%d")
        if target_dates is not None and d_str not in target_dates:
            continue

        coords = parse_timeline_latlon(loc)
        if coords is None:
            continue

        acc_m = _safe_float(loc.get("accuracy"))
        src = str(loc.get("source") or "UNKNOWN").strip().upper()
        if acc_m is not None and acc_m > max_accuracy_m:
            dropped_acc += 1
            continue
        if acc_m is None and src == "CELL":
            dropped_src += 1
            continue

        alt_m = _safe_float(loc.get("altitude"))
        if alt_m is not None and (alt_m == 0.0 or not (-500.0 <= alt_m <= 9000.0)):
            alt_m = None

        if d_str not in days_by_date:
            days_by_date[d_str] = TimelineDayData(date_str=d_str)
        days_by_date[d_str].points.append(
            TimelinePoint(
                lat=coords[0],
                lon=coords[1],
                time_utc=t_utc,
                ele_m=alt_m,
                accuracy_m=acc_m,
                source="records",
                label=src.lower(),
            )
        )

    return dropped_acc, dropped_src


def _parse_legacy_semantic_objects(
    timeline_objects: list[Any],
    local_tz: tzinfo,
    target_dates: set[str] | None,
    days_by_date: dict[str, TimelineDayData],
) -> None:
    """Parse legacy Google Takeout monthly ``Semantic Location History`` JSONs."""
    def _day_bucket(d_str: str) -> TimelineDayData:
        if d_str not in days_by_date:
            days_by_date[d_str] = TimelineDayData(date_str=d_str)
        return days_by_date[d_str]

    def _want_date(d_str: str) -> bool:
        return target_dates is None or d_str in target_dates

    for obj in timeline_objects:
        if not isinstance(obj, dict):
            continue

        pv = obj.get("placeVisit")
        if isinstance(pv, dict):
            dur = pv.get("duration") if isinstance(pv.get("duration"), dict) else {}
            t0 = parse_timeline_timestamp(dur.get("startTimestamp") or dur.get("startTimestampMs"))
            t1 = parse_timeline_timestamp(dur.get("endTimestamp") or dur.get("endTimestampMs")) or t0
            loc = pv.get("location") if isinstance(pv.get("location"), dict) else {}
            coords = parse_timeline_latlon(loc)
            if coords is not None and t0 is not None and t1 is not None:
                v_obj = TimelineVisit(
                    lat=coords[0],
                    lon=coords[1],
                    start_utc=t0,
                    end_utc=max(t0, t1),
                    semantic_type=str(loc.get("semanticType") or "").strip() or None,
                    place_id=str(loc.get("placeId") or "").strip() or None,
                    name=str(loc.get("name") or "").strip() or None,
                    probability=_safe_float(pv.get("visitConfidence")),
                )
                for d_str in _dates_spanned(v_obj.start_utc, v_obj.end_utc, local_tz):
                    if _want_date(d_str):
                        _day_bucket(d_str).visits.append(v_obj)

        aseg = obj.get("activitySegment")
        if isinstance(aseg, dict):
            dur = aseg.get("duration") if isinstance(aseg.get("duration"), dict) else {}
            t0 = parse_timeline_timestamp(dur.get("startTimestamp") or dur.get("startTimestampMs"))
            t1 = parse_timeline_timestamp(dur.get("endTimestamp") or dur.get("endTimestampMs")) or t0
            if t0 is None or t1 is None:
                continue
            spanned = _dates_spanned(t0, t1, local_tz)
            if target_dates is not None and not any(d in target_dates for d in spanned):
                continue

            act_type = str(aseg.get("activityType") or "UNKNOWN").strip()
            mapped_prof = map_activity_type_to_profile(act_type)
            start_ll = parse_timeline_latlon(aseg.get("startLocation"))
            end_ll = parse_timeline_latlon(aseg.get("endLocation"))
            dist_m = _safe_float(aseg.get("distance"))

            act_obj = TimelineActivity(
                start_utc=t0,
                end_utc=max(t0, t1),
                activity_type=act_type,
                mapped_profile=mapped_prof,
                start_lat=start_ll[0] if start_ll else None,
                start_lon=start_ll[1] if start_ll else None,
                end_lat=end_ll[0] if end_ll else None,
                end_lon=end_ll[1] if end_ll else None,
                distance_m=dist_m,
            )
            for d_str in spanned:
                if _want_date(d_str):
                    _day_bucket(d_str).activities.append(act_obj)

            # Prefer timestamped simplifiedRawPath points when present
            raw_path = aseg.get("simplifiedRawPath")
            added_path_pts = 0
            if isinstance(raw_path, dict) and isinstance(raw_path.get("points"), list):
                for rp in raw_path["points"]:
                    if not isinstance(rp, dict):
                        continue
                    c = parse_timeline_latlon(rp)
                    pt_t = parse_timeline_timestamp(rp.get("timestamp") or rp.get("timestampMs"))
                    if c is None or pt_t is None:
                        continue
                    d_s = pt_t.astimezone(local_tz).strftime("%Y-%m-%d")
                    if _want_date(d_s):
                        _day_bucket(d_s).points.append(
                            TimelinePoint(lat=c[0], lon=c[1], time_utc=pt_t, source="timeline_path")
                        )
                        added_path_pts += 1

            # Fallback to evenly timed waypointPath waypoints if no simplifiedRawPath
            if added_path_pts == 0:
                wpath = aseg.get("waypointPath")
                if isinstance(wpath, dict) and isinstance(wpath.get("waypoints"), list):
                    wcoords = [c for c in (parse_timeline_latlon(w) for w in wpath["waypoints"]) if c is not None]
                    if len(wcoords) >= 2:
                        span_s = max(1.0, (t1 - t0).total_seconds())
                        for idx, c in enumerate(wcoords):
                            frac = idx / (len(wcoords) - 1)
                            pt_t = t0 + timedelta(seconds=frac * span_s)
                            d_s = pt_t.astimezone(local_tz).strftime("%Y-%m-%d")
                            if _want_date(d_s):
                                _day_bucket(d_s).points.append(
                                    TimelinePoint(lat=c[0], lon=c[1], time_utc=pt_t, source="timeline_path")
                                )
                                added_path_pts += 1

            # Activity start/end anchors
            if start_ll is not None:
                d0 = t0.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(d0):
                    _day_bucket(d0).points.append(
                        TimelinePoint(lat=start_ll[0], lon=start_ll[1], time_utc=t0, source="activity_endpoint")
                    )
            if end_ll is not None:
                d1 = t1.astimezone(local_tz).strftime("%Y-%m-%d")
                if _want_date(d1):
                    _day_bucket(d1).points.append(
                        TimelinePoint(lat=end_ll[0], lon=end_ll[1], time_utc=t1, source="activity_endpoint")
                    )


# =============================================================================
# Public Loader Entry Point
# =============================================================================

def load_google_timeline(
    timeline_path: Path,
    cfg: CairnConfig,
    target_dates: set[str] | None = None,
) -> TimelineLoadResult:
    """Load one Google Timeline JSON file (or directory of JSON files) filtered to ``target_dates``.

    Auto-detects Android ``Timeline.json``, iPhone ``location-history.json``,
    legacy ``Records.json``, and legacy monthly ``Semantic Location History``
    files cleanly.

    Args:
        timeline_path: Path to a JSON file or directory containing Timeline JSON files.
        cfg: Loaded ``CairnConfig`` providing ``trip.tz`` and ``photo_gpx.timeline_*`` settings.
        target_dates: Optional set of ``YYYY-MM-DD`` local dates to keep (reduces
            memory and speeds up multi-year exports). Pass ``None`` to load all dates.

    Returns:
        ``TimelineLoadResult`` containing per-day points, visits, and activities.
    """
    if not timeline_path.exists():
        raise FileNotFoundError(f"Google Timeline JSON not found: {timeline_path.resolve()}")

    if timeline_path.is_dir():
        json_files = sorted(p for p in timeline_path.rglob("*.json") if p.is_file())
        if not json_files:
            raise FileNotFoundError(f"No .json files found inside Timeline directory: {timeline_path.resolve()}")
    else:
        json_files = [timeline_path]

    pg = cfg.photo_gpx
    local_tz = cfg.trip.tz
    days_by_date: dict[str, TimelineDayData] = {}
    formats_seen: list[str] = []
    dropped_acc = 0
    dropped_src = 0

    for jf in json_files:
        try:
            with jf.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Failed to parse Timeline JSON '{jf}': {exc}") from exc

        if isinstance(data, list):
            if "ios_location_history" not in formats_seen:
                formats_seen.append("ios_location_history")
            _parse_semantic_segments_list(data, local_tz, target_dates, days_by_date)
            continue

        if not isinstance(data, dict):
            continue

        matched_any = False
        if isinstance(data.get("semanticSegments"), list) or isinstance(data.get("rawSignals"), list):
            matched_any = True
            if "android_timeline" not in formats_seen:
                formats_seen.append("android_timeline")
            if isinstance(data.get("semanticSegments"), list):
                _parse_semantic_segments_list(data["semanticSegments"], local_tz, target_dates, days_by_date)
            if pg.timeline_include_raw_signals and isinstance(data.get("rawSignals"), list):
                da, ds = _parse_raw_signals_list(
                    data["rawSignals"],
                    local_tz,
                    target_dates,
                    pg.timeline_max_accuracy_m,
                    days_by_date,
                )
                dropped_acc += da
                dropped_src += ds

        if isinstance(data.get("locations"), list):
            matched_any = True
            if "takeout_records" not in formats_seen:
                formats_seen.append("takeout_records")
            da, ds = _parse_legacy_records_locations(
                data["locations"],
                local_tz,
                target_dates,
                pg.timeline_max_accuracy_m,
                days_by_date,
            )
            dropped_acc += da
            dropped_src += ds

        if isinstance(data.get("timelineObjects"), list):
            matched_any = True
            if "takeout_semantic" not in formats_seen:
                formats_seen.append("takeout_semantic")
            _parse_legacy_semantic_objects(data["timelineObjects"], local_tz, target_dates, days_by_date)

        if not matched_any and len(json_files) == 1:
            keys_preview = ", ".join(list(data.keys())[:6]) or "<empty>"
            raise ValueError(
                f"Unrecognized Google Timeline JSON structure in '{jf}' (top-level keys: {keys_preview}).\n"
                "Expected Android Timeline.json ('semanticSegments'), iPhone location-history.json (list), "
                "or Google Takeout ('locations' / 'timelineObjects')."
            )

    # Sort each day's points, visits, and activities chronologically
    total_pts = 0
    total_visits = 0
    total_acts = 0
    for d_str in sorted(days_by_date.keys()):
        day = days_by_date[d_str]
        day.points.sort(key=lambda p: (p.ts, p.source))
        day.visits.sort(key=lambda v: v.start_utc)
        day.activities.sort(key=lambda a: a.start_utc)
        total_pts += len(day.points)
        total_visits += len(day.visits)
        total_acts += len(day.activities)

    return TimelineLoadResult(
        source_path=timeline_path,
        formats_detected=tuple(formats_seen),
        days_by_date=dict(sorted(days_by_date.items())),
        total_points_kept=total_pts,
        total_visits_kept=total_visits,
        total_activities_kept=total_acts,
        raw_dropped_accuracy=dropped_acc,
        raw_dropped_source=dropped_src,
    )


# =============================================================================
# Photo + Timeline Fusion & Activity-Mode Inference Helpers
# =============================================================================

def _filter_timeline_point_teleports(
    pts: list[TimelinePoint],
    max_speed_mph: float,
) -> tuple[list[TimelinePoint], int]:
    """Drop isolated single-point Timeline spikes jumping faster than ``max_speed_mph``."""
    if len(pts) < 3 or max_speed_mph <= 0:
        return list(pts), 0

    kept: list[TimelinePoint] = [pts[0]]
    dropped = 0

    for i in range(1, len(pts) - 1):
        prev_p = kept[-1]
        cur_p = pts[i]
        next_p = pts[i + 1]

        d_in_mi = m_to_mi(haversine_m(prev_p.lat, prev_p.lon, cur_p.lat, cur_p.lon))
        d_out_mi = m_to_mi(haversine_m(cur_p.lat, cur_p.lon, next_p.lat, next_p.lon))
        d_byp_mi = m_to_mi(haversine_m(prev_p.lat, prev_p.lon, next_p.lat, next_p.lon))

        dt_in_hr = max(1.0, cur_p.ts - prev_p.ts) / 3600.0
        dt_out_hr = max(1.0, next_p.ts - cur_p.ts) / 3600.0
        dt_byp_hr = max(1.0, next_p.ts - prev_p.ts) / 3600.0

        v_in = d_in_mi / dt_in_hr
        v_out = d_out_mi / dt_out_hr
        v_byp = d_byp_mi / dt_byp_hr

        both_fast = (v_in > max_speed_mph) and (v_out > max_speed_mph)
        triangle_spike = (
            max(v_in, v_out) > max_speed_mph
            and (d_in_mi + d_out_mi) >= max(1.0, d_byp_mi * 4.0)
        )
        plausible_bypass = (v_byp <= max_speed_mph * 0.5) or (d_byp_mi <= 0.25)

        if d_in_mi >= 0.25 and d_out_mi >= 0.25 and plausible_bypass and (both_fast or triangle_spike):
            dropped += 1
        else:
            kept.append(cur_p)

    kept.append(pts[-1])
    return kept, dropped


TIME_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:-|–|to)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$",
    re.IGNORECASE,
)


def parse_local_time_window(
    spec: str,
    date_str: str,
    local_tz: tzinfo,
) -> tuple[datetime, datetime]:
    """Parse a local time window string like ``'08:30-16:30'`` into ``(start_utc, end_utc)``."""
    m = TIME_WINDOW_RE.match(spec or "")
    if not m:
        raise ValueError(
            f"Invalid --time-window value '{spec}'. Expected 'HH:MM-HH:MM' (e.g., '08:30-16:30')."
        )
    h1, m1, s1, h2, m2, s2 = (int(x) if x is not None else 0 for x in m.groups())
    base_day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=local_tz)

    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= s1 <= 59):
        raise ValueError(f"Invalid start time in --time-window '{spec}'.")
    t0_loc = base_day.replace(hour=h1, minute=m1, second=s1)

    if h2 == 24 and m2 == 0 and s2 == 0:
        t1_loc = base_day + timedelta(days=1) - timedelta(seconds=1)
    elif 0 <= h2 <= 23 and 0 <= m2 <= 59 and 0 <= s2 <= 59:
        t1_loc = base_day.replace(hour=h2, minute=m2, second=s2)
    else:
        raise ValueError(f"Invalid end time in --time-window '{spec}'.")

    if t1_loc <= t0_loc:
        raise ValueError(f"--time-window end must be after start: '{spec}'.")
    return t0_loc.astimezone(timezone.utc), t1_loc.astimezone(timezone.utc)


def filter_timeline_activities_to_window(
    activities: list[TimelineActivity] | None,
    window_utc: tuple[datetime, datetime] | None,
) -> list[TimelineActivity]:
    """Return activities overlapping ``window_utc`` (clamped to the window bounds)."""
    if not activities:
        return []
    if window_utc is None:
        return list(activities)
    w0, w1 = window_utc
    kept: list[TimelineActivity] = []
    for act in activities:
        if act.end_utc < w0 or act.start_utc > w1:
            continue
        kept.append(
            TimelineActivity(
                start_utc=max(act.start_utc, w0),
                end_utc=min(act.end_utc, w1),
                activity_type=act.activity_type,
                mapped_profile=act.mapped_profile,
                start_lat=act.start_lat,
                start_lon=act.start_lon,
                end_lat=act.end_lat,
                end_lon=act.end_lon,
                distance_m=act.distance_m,
                probability=act.probability,
            )
        )
    return kept


def select_timeline_points_for_fusion(
    clean_photos: list[dict],
    day_timeline: TimelineDayData | None,
    cfg: CairnConfig,
    window_utc: tuple[datetime, datetime] | None = None,
) -> tuple[list[TimelinePoint], dict[str, int]]:
    """Select clean Timeline points and genuine visit edges to fuse with ``clean_photos``.

    Applies four safeguards so Timeline enriches unphotographed stretches without
    degrading high-accuracy photo EXIF anchors:
      1. **Broad-visit guard:** Skips injecting a ``visit`` centroid if photos or
         ``timelinePath`` / ``rawSignals`` points during that visit window roam
         more than 500 ft (152 m) away (e.g., an entire National Park logged as
         one visit while you hiked miles away).
      2. **Redundant endpoint thinning:** Skips ``activity_endpoint`` anchors when
         a denser ``timeline_path`` or ``raw_signal`` point already sits within
         60 s of that timestamp.
      3. **Photo-EXIF priority suppression:** Drops any Timeline point within
         ``±photo_gpx.timeline_photo_priority_sec`` of a geotagged photo.
      4. **Timeline teleport filter:** Drops isolated single-point spikes exceeding
         ``photo_gpx.teleport_speed_mph``.

    Returns:
        Tuple ``(selected_points, stats_dict)``.
    """
    stats = {
        "raw_candidates": 0,
        "kept_points": 0,
        "clipped_points": 0,
        "clipped_visits": 0,
        "suppressed_near_photo": 0,
        "visits_added": 0,
        "visits_skipped_roaming": 0,
        "teleports_dropped": 0,
    }
    if day_timeline is None:
        return [], stats

    pg = cfg.photo_gpx
    prio_sec = max(0.0, pg.timeline_photo_priority_sec)
    photo_ts = [p["ts"] for p in clean_photos]

    def _near_any_photo(ts_val: float) -> bool:
        if not photo_ts or prio_sec <= 0.0:
            return False
        for pts_val in photo_ts:
            if abs(ts_val - pts_val) <= prio_sec:
                return True
        return False

    # Separate primary breadcrumbs from secondary activity endpoints
    all_primary_pts = [p for p in day_timeline.points if p.source != "activity_endpoint"]
    all_endpoint_pts = [p for p in day_timeline.points if p.source == "activity_endpoint"]

    if window_utc is not None:
        w0_ts, w1_ts = window_utc[0].timestamp(), window_utc[1].timestamp()
        primary_pts = [p for p in all_primary_pts if w0_ts <= p.ts <= w1_ts]
        endpoint_pts = [p for p in all_endpoint_pts if w0_ts <= p.ts <= w1_ts]
        stats["clipped_points"] = (len(all_primary_pts) - len(primary_pts)) + (len(all_endpoint_pts) - len(endpoint_pts))
    else:
        primary_pts = all_primary_pts
        endpoint_pts = all_endpoint_pts

    primary_ts = [p.ts for p in primary_pts]

    candidates: list[TimelinePoint] = list(primary_pts)
    for ep in endpoint_pts:
        if not any(abs(ep.ts - t0) <= 60.0 for t0 in primary_ts):
            candidates.append(ep)

    # Evaluate stationary visits with the broad-roam (National Park) guard
    for v in day_timeline.visits:
        v_t0 = v.start_utc.timestamp()
        v_t1 = v.end_utc.timestamp()

        # Check if photos or moving path points during the visit roamed > 500 ft away
        roamed_far = False
        for p in clean_photos:
            if v_t0 <= p["ts"] <= v_t1:
                if haversine_m(v.lat, v.lon, p["exif_lat"], p["exif_lon"]) > MAX_STATIONARY_VISIT_ROAM_M:
                    roamed_far = True
                    break
        if not roamed_far:
            for tp in all_primary_pts:
                if v_t0 <= tp.ts <= v_t1:
                    if haversine_m(v.lat, v.lon, tp.lat, tp.lon) > MAX_STATIONARY_VISIT_ROAM_M:
                        roamed_far = True
                        break

        if roamed_far:
            stats["visits_skipped_roaming"] += 1
            continue

        # Genuine stationary stay: clamp edges to local date (and optional clip window)
        day_start_loc = datetime.strptime(day_timeline.date_str, "%Y-%m-%d").replace(tzinfo=cfg.trip.tz)
        day_end_loc = day_start_loc + timedelta(days=1) - timedelta(seconds=1)
        eff_lo = day_start_loc.astimezone(timezone.utc)
        eff_hi = day_end_loc.astimezone(timezone.utc)
        if window_utc is not None:
            if v.end_utc < window_utc[0] or v.start_utc > window_utc[1]:
                stats["clipped_visits"] += 1
                continue
            eff_lo = max(eff_lo, window_utc[0])
            eff_hi = min(eff_hi, window_utc[1])

        clamped_start = max(v.start_utc, eff_lo)
        clamped_end = min(v.end_utc, eff_hi)
        if clamped_end < clamped_start:
            stats["clipped_visits"] += 1
            continue

        lbl = v.name or v.semantic_type or "visit"
        candidates.append(
            TimelinePoint(
                lat=v.lat,
                lon=v.lon,
                time_utc=clamped_start,
                source="visit_start",
                label=lbl,
            )
        )
        if (clamped_end - clamped_start).total_seconds() >= pg.min_dwell_sec:
            candidates.append(
                TimelinePoint(
                    lat=v.lat,
                    lon=v.lon,
                    time_utc=clamped_end,
                    source="visit_end",
                    label=lbl,
                )
            )
        stats["visits_added"] += 1

    candidates.sort(key=lambda p: (p.ts, p.source))
    stats["raw_candidates"] = len(candidates)

    # Filter isolated Timeline GPS spikes before suppressing near photos
    clean_tl, dropped_tp = _filter_timeline_point_teleports(candidates, pg.teleport_speed_mph)
    stats["teleports_dropped"] = dropped_tp

    # Apply photo-EXIF priority suppression & deduplicate identical timestamps
    kept: list[TimelinePoint] = []
    for tp in clean_tl:
        if _near_any_photo(tp.ts):
            stats["suppressed_near_photo"] += 1
            continue
        if kept and abs(tp.ts - kept[-1].ts) < 5.0 and haversine_m(tp.lat, tp.lon, kept[-1].lat, kept[-1].lon) < 10.0:
            continue
        kept.append(tp)

    stats["kept_points"] = len(kept)
    return kept, stats


def infer_leg_profile_from_timeline(
    t_start_utc: datetime,
    t_end_utc: datetime,
    activities: list[TimelineActivity] | None,
) -> str | None:
    """Return dominant Timeline routing hint (``'foot-hiking'``, ``'driving-car'``, ``'flying'``) for a leg.

    Computes temporal overlap between ``[t_start_utc, t_end_utc]`` and all
    ``TimelineActivity`` entries carrying a mapped profile. Returns the winning
    profile when it accounts for >= 35% of the leg duration, else ``None``.
    """
    if not activities:
        return None
    leg_t0 = t_start_utc.timestamp()
    leg_t1 = t_end_utc.timestamp()
    leg_dur = max(1.0, leg_t1 - leg_t0)

    overlap_by_prof: dict[str, float] = defaultdict(float)
    for act in activities:
        if act.mapped_profile is None:
            continue
        ov = min(leg_t1, act.end_utc.timestamp()) - max(leg_t0, act.start_utc.timestamp())
        if ov > 0.0:
            overlap_by_prof[act.mapped_profile] += ov

    if not overlap_by_prof:
        return None

    best_prof, best_ov = max(overlap_by_prof.items(), key=lambda kv: kv[1])
    if best_ov >= max(1.0, leg_dur * 0.35):
        return best_prof
    return None
