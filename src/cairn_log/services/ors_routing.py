"""
cairn-log :: OpenRouteService v2 Routing & Leg Profile Client (`ors_routing.py`)
================================================================================

Handles rate-limited HTTPS routing against HeiGIT OpenRouteService v2
(``foot-hiking`` and ``driving-car``) with SHA-1 disk leg caching, Timeline
activity profile classification, detour guards, and automatic hike-to-drive
retry without depending on ``cairn_log.config`` or ``Pillow``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any
import urllib.error
import urllib.request

from cairn_log.domain.constants import (
    ORS_PROFILE_DRIVE,
    ORS_PROFILE_HIKE,
    ROUTE_PROFILE_BREADCRUMB,
    TIMELINE_PROFILE_FLY,
    USER_AGENT,
)
from cairn_log.domain.geo import haversine_m, m_to_mi
from cairn_log.domain.telemetry_models import TimelineActivity

ORS_DIRECTIONS_BASE = "https://api.heigit.org/openrouteservice/v2/directions"
ORS_MAX_BATCH_WAYPOINTS = 45
ORS_MIN_REQUEST_INTERVAL_SEC = 1.6


class OrsRateLimiter:
    """Encapsulates monotonic inter-request pacing for OpenRouteService HTTP calls."""

    def __init__(self, min_interval_sec: float = ORS_MIN_REQUEST_INTERVAL_SEC) -> None:
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self._last_call_mono = 0.0

    def wait(self) -> None:
        """Sleep if needed so consecutive ORS requests stay at least ``min_interval_sec`` apart."""
        if self._last_call_mono > 0.0:
            elapsed = time.monotonic() - self._last_call_mono
            if elapsed < self.min_interval_sec:
                time.sleep(self.min_interval_sec - elapsed)
        self._last_call_mono = time.monotonic()


_DEFAULT_LIMITER = OrsRateLimiter()


@dataclass
class PhotoStop:
    """One or more colocated geotagged photos and/or Timeline points collapsed into an anchor."""

    lat: float
    lon: float
    t_arrive_utc: datetime
    t_depart_utc: datetime
    ele_exif_m: float | None = None
    photo_count: int = 1
    filenames: list[str] = field(default_factory=list)
    source: str = "photo"
    timeline_count: int = 0
    note: str | None = None

    @property
    def dwell_sec(self) -> float:
        """Elapsed dwell time in seconds between arrival and departure at this stop."""
        return max(0.0, (self.t_depart_utc - self.t_arrive_utc).total_seconds())


@dataclass
class RoutedLeg:
    """Geometry and step metadata connecting two consecutive ``PhotoStop`` anchors."""

    coords: list[tuple[float, float, float | None]]
    profile: str
    routed: bool
    distance_m: float
    duration_sec: float | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    fallback_reason: str | None = None


@dataclass
class TrackPointRec:
    """Intermediate trackpoint record prior to GPX 1.1 serialization."""

    lat: float
    lon: float
    ele_m: float | None
    time_utc: datetime
    seg_index: int = 0


def resolve_ors_api_key(
    cli_key: str | None = None,
    *,
    key_path: Path | None = None,
) -> str | None:
    """Resolve OpenRouteService API key from CLI flag, environment, or ``key_path``."""
    if cli_key and cli_key.strip():
        return cli_key.strip()
    env_key = os.environ.get("OPENROUTESERVICE_API_KEY") or os.environ.get("ORS_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    if key_path and key_path.is_file():
        for raw_line in key_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#"):
                return line
    return None


def infer_leg_profile_from_timeline(
    t_start_utc: datetime,
    t_end_utc: datetime,
    activities: list[TimelineActivity] | None,
) -> str | None:
    """Return dominant Timeline routing hint when it covers >= 35% of ``[t_start_utc, t_end_utc]``."""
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
    return best_prof if best_ov >= max(1.0, leg_dur * 0.35) else None


def classify_leg_profile(
    stop_a: PhotoStop,
    stop_b: PhotoStop,
    *,
    profile: str = "auto",
    drive_speed_threshold_mph: float = 7.5,
    drive_dist_threshold_mi: float = 8.0,
    use_timeline_profiles: bool = True,
    timeline_activities: list[TimelineActivity] | None = None,
) -> tuple[str, float, float]:
    """Choose ``('foot-hiking' | 'driving-car' | 'breadcrumb', straight_mi, implied_mph)`` for a leg."""
    straight_mi = m_to_mi(haversine_m(stop_a.lat, stop_a.lon, stop_b.lat, stop_b.lon))
    dt_sec = max(1.0, (stop_b.t_arrive_utc - stop_a.t_depart_utc).total_seconds())
    implied_mph = straight_mi / (dt_sec / 3600.0)

    if profile == "hike":
        return ORS_PROFILE_HIKE, straight_mi, implied_mph
    if profile == "drive":
        return ORS_PROFILE_DRIVE, straight_mi, implied_mph

    if use_timeline_profiles and timeline_activities:
        tl_hint = infer_leg_profile_from_timeline(stop_a.t_depart_utc, stop_b.t_arrive_utc, timeline_activities)
        if tl_hint == TIMELINE_PROFILE_FLY and straight_mi >= 10.0:
            return ROUTE_PROFILE_BREADCRUMB, straight_mi, implied_mph
        if tl_hint == ORS_PROFILE_DRIVE and straight_mi >= 0.15:
            return ORS_PROFILE_DRIVE, straight_mi, implied_mph
        if tl_hint == ORS_PROFILE_HIKE and implied_mph < 12.0 and straight_mi < 15.0:
            return ORS_PROFILE_HIKE, straight_mi, implied_mph

    if implied_mph >= drive_speed_threshold_mph or straight_mi >= drive_dist_threshold_mi:
        return ORS_PROFILE_DRIVE, straight_mi, implied_mph
    return ORS_PROFILE_HIKE, straight_mi, implied_mph


def ors_post_json(
    url: str,
    payload: dict[str, Any],
    api_key: str,
    *,
    timeout_sec: float = 25.0,
    retries: int = 2,
    rate_limiter: OrsRateLimiter | None = None,
) -> dict[str, Any] | None:
    """Execute a rate-limited HTTPS POST to OpenRouteService API v2 with retry backoff."""
    limiter = rate_limiter if rate_limiter is not None else _DEFAULT_LIMITER
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": api_key,
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/geo+json, application/json",
        "User-Agent": USER_AGENT,
    }

    for attempt in range(retries + 1):
        limiter.wait()
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
                return parsed if isinstance(parsed, dict) else None
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise PermissionError(
                    f"OpenRouteService (api.heigit.org) returned HTTP {exc.code} "
                    "(invalid API key or daily quota exceeded)."
                ) from exc
            if exc.code in (400, 404):
                return None
            if attempt < retries and exc.code in (429, 500, 502, 503, 504):
                time.sleep((2.5 if exc.code == 429 else 1.0) * (attempt + 1))
                continue
            return None
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            return None
    return None


def _leg_cache_path(cache_dir: Path, profile: str, stop_a: PhotoStop, stop_b: PhotoStop, snap_r: int) -> Path:
    """Return deterministic SHA-1 disk cache path for a single ORS leg."""
    key = f"ors_v2|{profile}|r={snap_r}|{stop_a.lat:.6f},{stop_a.lon:.6f}->{stop_b.lat:.6f},{stop_b.lon:.6f}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:18]
    return cache_dir / profile / f"{digest}.json"


def _load_cached_ors_leg(cache_path: Path, profile: str) -> RoutedLeg | None:
    """Load a cached single-leg ORS routing result from disk when available."""
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        coords = [(float(c[0]), float(c[1]), float(c[2]) if c[2] is not None else None) for c in data["coords"]]
        return RoutedLeg(
            coords=coords,
            profile=profile,
            routed=bool(data.get("routed", True)),
            distance_m=float(data.get("distance_m", 0.0)),
            duration_sec=float(data["duration_sec"]) if data.get("duration_sec") is not None else None,
            steps=list(data.get("steps") or []),
            fallback_reason=data.get("fallback_reason"),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_cached_ors_leg(cache_path: Path, leg: RoutedLeg) -> None:
    """Persist a single-leg ORS routing result to the local cache directory."""
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "coords": [[lat, lon, ele] for lat, lon, ele in leg.coords],
            "profile": leg.profile,
            "routed": leg.routed,
            "distance_m": leg.distance_m,
            "duration_sec": leg.duration_sec,
            "steps": leg.steps,
            "fallback_reason": leg.fallback_reason,
        }
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


def _parse_ors_geojson_legs(resp: dict[str, Any], expected_legs: int, profile: str) -> list[RoutedLeg] | None:
    """Unpack an ORS GeoJSON directions response into one ``RoutedLeg`` per waypoint pair."""
    features = resp.get("features") or []
    if not features:
        return None
    feat = features[0]
    raw_coords = (feat.get("geometry") or {}).get("coordinates") or []
    segments = (feat.get("properties") or {}).get("segments") or []
    if not raw_coords or len(segments) != expected_legs:
        return None

    all_pts = [
        (float(c[1]), float(c[0]), float(c[2]) if len(c) >= 3 and c[2] is not None else None)
        for c in raw_coords
        if len(c) >= 2
    ]
    legs: list[RoutedLeg] = []
    for seg in segments:
        raw_steps = seg.get("steps") or []
        wp_indices = [
            (int(st["way_points"][0]), int(st["way_points"][1]))
            for st in raw_steps
            if isinstance(st.get("way_points"), list) and len(st["way_points"]) == 2
        ]
        if wp_indices:
            seg_start, seg_end = wp_indices[0][0], wp_indices[-1][1]
        elif expected_legs == 1:
            seg_start, seg_end = 0, len(all_pts) - 1
        else:
            return None

        seg_start = max(0, min(len(all_pts) - 1, seg_start))
        seg_end = max(seg_start, min(len(all_pts) - 1, seg_end))
        leg_coords = all_pts[seg_start : seg_end + 1]
        if len(leg_coords) < 2:
            return None

        rel_steps: list[dict[str, Any]] = []
        for st in raw_steps:
            wps = st.get("way_points")
            if isinstance(wps, list) and len(wps) == 2:
                i0 = max(0, int(wps[0]) - seg_start)
                i1 = min(len(leg_coords) - 1, int(wps[1]) - seg_start)
                if i1 > i0:
                    rel_steps.append({
                        "i0": i0,
                        "i1": i1,
                        "distance_m": float(st.get("distance") or 0.0),
                        "duration_sec": float(st.get("duration") or 0.0),
                    })
        dist_m = float(seg.get("distance") or 0.0)
        if dist_m <= 0.0:
            dist_m = sum(
                haversine_m(leg_coords[j][0], leg_coords[j][1], leg_coords[j + 1][0], leg_coords[j + 1][1])
                for j in range(len(leg_coords) - 1)
            )
        dur_val = seg.get("duration")
        legs.append(RoutedLeg(
            coords=leg_coords,
            profile=profile,
            routed=True,
            distance_m=dist_m,
            duration_sec=float(dur_val) if dur_val is not None else None,
            steps=rel_steps,
        ))
    return legs


def _make_breadcrumb_leg(stop_a: PhotoStop, stop_b: PhotoStop, reason: str | None = None) -> RoutedLeg:
    """Create a direct two-point breadcrumb chord between ``stop_a`` and ``stop_b``."""
    return RoutedLeg(
        coords=[(stop_a.lat, stop_a.lon, stop_a.ele_exif_m), (stop_b.lat, stop_b.lon, stop_b.ele_exif_m)],
        profile=ROUTE_PROFILE_BREADCRUMB,
        routed=False,
        distance_m=haversine_m(stop_a.lat, stop_a.lon, stop_b.lat, stop_b.lon),
        fallback_reason=reason,
    )


def _request_ors_batch(
    stops_slice: list[PhotoStop],
    profile: str,
    snap_radius_m: int,
    api_key: str,
    *,
    rate_limiter: OrsRateLimiter | None = None,
) -> list[RoutedLeg] | None:
    """Send one batched ORS Directions GeoJSON call for ``stops_slice``."""
    payload = {
        "coordinates": [[s.lon, s.lat] for s in stops_slice],
        "elevation": True,
        "instructions": True,
        "radiuses": [snap_radius_m] * len(stops_slice),
    }
    resp = ors_post_json(
        f"{ORS_DIRECTIONS_BASE}/{profile}/geojson", payload, api_key, rate_limiter=rate_limiter
    )
    return _parse_ors_geojson_legs(resp, expected_legs=len(stops_slice) - 1, profile=profile) if resp else None


def route_stops_ors(
    stops: list[PhotoStop],
    *,
    cache_dir: Path,
    api_key: str | None = None,
    offline: bool = False,
    profile: str = "auto",
    snap_radius_hike_m: int = 1500,
    snap_radius_drive_m: int = 3000,
    max_detour_ratio: float = 3.5,
    drive_speed_threshold_mph: float = 7.5,
    drive_dist_threshold_mi: float = 8.0,
    use_timeline_profiles: bool = True,
    timeline_activities: list[TimelineActivity] | None = None,
    rate_limiter: OrsRateLimiter | None = None,
) -> list[RoutedLeg]:
    """Route consecutive ``PhotoStop`` pairs via OpenRouteService with disk caching and detour guards."""
    n_legs = max(0, len(stops) - 1)
    if n_legs == 0:
        return []

    leg_specs: list[tuple[str, float, float, int]] = []
    results: list[RoutedLeg | None] = [None] * n_legs

    for i in range(n_legs):
        prof, straight_mi, implied_mph = classify_leg_profile(
            stops[i],
            stops[i + 1],
            profile=profile,
            drive_speed_threshold_mph=drive_speed_threshold_mph,
            drive_dist_threshold_mi=drive_dist_threshold_mi,
            use_timeline_profiles=use_timeline_profiles,
            timeline_activities=timeline_activities,
        )
        snap_r = snap_radius_drive_m if prof == ORS_PROFILE_DRIVE else snap_radius_hike_m
        leg_specs.append((prof, straight_mi, implied_mph, snap_r))
        if prof == ROUTE_PROFILE_BREADCRUMB:
            results[i] = _make_breadcrumb_leg(stops[i], stops[i + 1], reason="Timeline air/non-road leg")
            continue
        cpath = _leg_cache_path(cache_dir, prof, stops[i], stops[i + 1], snap_r)
        results[i] = _load_cached_ors_leg(cpath, prof)

    if not offline and api_key:
        idx = 0
        while idx < n_legs:
            if results[idx] is not None:
                idx += 1
                continue
            prof, _, _, snap_r = leg_specs[idx]
            end = idx + 1
            while (
                end < n_legs
                and results[end] is None
                and leg_specs[end][0] == prof
                and (end - idx + 1) < ORS_MAX_BATCH_WAYPOINTS
            ):
                end += 1
            batch_legs = _request_ors_batch(
                stops[idx : end + 1], prof, snap_r, api_key, rate_limiter=rate_limiter
            )
            if batch_legs is not None and len(batch_legs) == (end - idx):
                for offset, leg in enumerate(batch_legs):
                    k = idx + offset
                    results[k] = leg
                    _save_cached_ors_leg(_leg_cache_path(cache_dir, prof, stops[k], stops[k + 1], snap_r), leg)
            else:
                for k in range(idx, end):
                    single = _request_ors_batch(
                        [stops[k], stops[k + 1]], prof, snap_r, api_key, rate_limiter=rate_limiter
                    )
                    if single and len(single) == 1:
                        results[k] = single[0]
                        _save_cached_ors_leg(_leg_cache_path(cache_dir, prof, stops[k], stops[k + 1], snap_r), single[0])
            idx = end

    final_legs: list[RoutedLeg] = []
    for i in range(n_legs):
        prof, straight_mi, implied_mph, _ = leg_specs[i]
        leg = results[i]

        def _is_wild_detour(candidate: RoutedLeg | None) -> bool:
            """Return ``True`` if ``candidate`` exceeds the straight-line detour guard."""
            if candidate is None or not candidate.routed or straight_mi < 0.05:
                return False
            return (m_to_mi(candidate.distance_m) / straight_mi) > max_detour_ratio

        failed = (leg is None) or _is_wild_detour(leg)
        if failed and profile == "auto" and prof == ORS_PROFILE_HIKE and implied_mph >= 4.0:
            drv_cpath = _leg_cache_path(cache_dir, ORS_PROFILE_DRIVE, stops[i], stops[i + 1], snap_radius_drive_m)
            retry = _load_cached_ors_leg(drv_cpath, ORS_PROFILE_DRIVE)
            if retry is None and not offline and api_key:
                single = _request_ors_batch(
                    [stops[i], stops[i + 1]], ORS_PROFILE_DRIVE, snap_radius_drive_m, api_key, rate_limiter=rate_limiter
                )
                if single and len(single) == 1:
                    retry = single[0]
                    _save_cached_ors_leg(drv_cpath, retry)
            if retry is not None and not _is_wild_detour(retry):
                leg = retry
                failed = False

        if failed or leg is None:
            if leg is not None and not leg.routed and leg.fallback_reason:
                final_legs.append(leg)
                continue
            if leg is not None and _is_wild_detour(leg):
                ratio = m_to_mi(leg.distance_m) / max(1e-6, straight_mi)
                reason = f"detour {ratio:.1f}x > {max_detour_ratio:.1f}x"
            elif offline:
                reason = "not in offline cache"
            else:
                reason = f"no OSM {prof} route found"
            final_legs.append(_make_breadcrumb_leg(stops[i], stops[i + 1], reason=reason))
        else:
            final_legs.append(leg)
    return final_legs


def __getattr__(name: str) -> Any:
    """Lazily delegate ``enrich_track_elevations`` to ``cairn_log.services.elevation`` without eager PIL imports."""
    if name == "enrich_track_elevations":
        from cairn_log.services.elevation import enrich_track_elevations

        return enrich_track_elevations
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
