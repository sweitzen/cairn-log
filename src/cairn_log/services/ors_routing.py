"""
cairn-log :: OpenRouteService v2 Routing & 3-Tier Elevation Client
==================================================================

Handles rate-limited HTTPS routing against HeiGIT OpenRouteService v2
(``foot-hiking`` and ``driving-car``) with SHA-1 disk leg caching, detour
guards, automatic hike-to-drive retry, and 3-tier trackpoint elevation
enrichment (USGS 3DEP 10 m DEM -> ORS Elevation Service -> EXIF linear fill)
without depending on ``cairn_log.config``.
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

from cairn_log.domain.constants import USER_AGENT
from cairn_log.domain.geo import (
    compute_framed_mercator_bounds,
    coords_in_us_3dep_bounds,
    haversine_m,
    m_to_mi,
)
from cairn_log.domain.telemetry_models import TimelineActivity
from cairn_log.services.dem import bilinear_sample_dem_m, fetch_cached_dem_grid

ORS_DIRECTIONS_BASE = "https://api.heigit.org/openrouteservice/v2/directions"
ORS_ELEVATION_LINE_URL = "https://api.heigit.org/openelevationservice/v0/line"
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
        return "foot-hiking", straight_mi, implied_mph
    if profile == "drive":
        return "driving-car", straight_mi, implied_mph

    if use_timeline_profiles and timeline_activities:
        tl_hint = infer_leg_profile_from_timeline(stop_a.t_depart_utc, stop_b.t_arrive_utc, timeline_activities)
        if tl_hint == "flying" and straight_mi >= 10.0:
            return "breadcrumb", straight_mi, implied_mph
        if tl_hint == "driving-car" and straight_mi >= 0.15:
            return "driving-car", straight_mi, implied_mph
        if tl_hint == "foot-hiking" and implied_mph < 12.0 and straight_mi < 15.0:
            return "foot-hiking", straight_mi, implied_mph

    if implied_mph >= drive_speed_threshold_mph or straight_mi >= drive_dist_threshold_mi:
        return "driving-car", straight_mi, implied_mph
    return "foot-hiking", straight_mi, implied_mph


def _ors_post_json(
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
        profile="breadcrumb",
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
    resp = _ors_post_json(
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
        snap_r = snap_radius_drive_m if prof == "driving-car" else snap_radius_hike_m
        leg_specs.append((prof, straight_mi, implied_mph, snap_r))
        if prof == "breadcrumb":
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
        if failed and profile == "auto" and prof == "foot-hiking" and implied_mph >= 4.0:
            drv_cpath = _leg_cache_path(cache_dir, "driving-car", stops[i], stops[i + 1], snap_radius_drive_m)
            retry = _load_cached_ors_leg(drv_cpath, "driving-car")
            if retry is None and not offline and api_key:
                single = _request_ors_batch(
                    [stops[i], stops[i + 1]], "driving-car", snap_radius_drive_m, api_key, rate_limiter=rate_limiter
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


def _enrich_elevations_3dep(pts: list[TrackPointRec], dem_cache_dir: Path, offline: bool) -> int:
    """Populate ``ele_m`` from cached chunked USGS 3DEP 10 m DEM rasters."""
    us_pts = [p for p in pts if coords_in_us_3dep_bounds([(p.lat, p.lon)])]
    if not us_pts:
        return 0
    chunks: list[list[TrackPointRec]] = []
    cur: list[TrackPointRec] = []
    min_lat = max_lat = min_lon = max_lon = 0.0
    for pt in us_pts:
        if not cur:
            cur = [pt]
            min_lat = max_lat = pt.lat
            min_lon = max_lon = pt.lon
            continue
        c_min_lat, c_max_lat = min(min_lat, pt.lat), max(max_lat, pt.lat)
        c_min_lon, c_max_lon = min(min_lon, pt.lon), max(max_lon, pt.lon)
        if m_to_mi(haversine_m(c_min_lat, c_min_lon, c_max_lat, c_max_lon)) > 12.0:
            chunks.append(cur)
            cur = [pt]
            min_lat = max_lat = pt.lat
            min_lon = max_lon = pt.lon
        else:
            cur.append(pt)
            min_lat, max_lat, min_lon, max_lon = c_min_lat, c_max_lat, c_min_lon, c_max_lon
    if cur:
        chunks.append(cur)

    filled = 0
    for chunk in chunks:
        bounds = compute_framed_mercator_bounds([(p.lon, p.lat) for p in chunk], 1.5, 0.12, 0.35)
        dem_ft = fetch_cached_dem_grid(bounds, 420, 280, dem_cache_dir, offline=offline, max_dim=420)
        if dem_ft is None:
            continue
        for pt in chunk:
            val_m = bilinear_sample_dem_m(dem_ft, bounds, pt.lat, pt.lon)
            if val_m is not None:
                pt.ele_m = val_m
                filled += 1
    return filled


def _enrich_elevations_ors(
    pts: list[TrackPointRec],
    ors_cache_dir: Path,
    api_key: str | None,
    offline: bool,
    *,
    rate_limiter: OrsRateLimiter | None = None,
) -> int:
    """Populate missing ``ele_m`` values via HeiGIT ``openelevationservice/v0/line``."""
    missing = [i for i, p in enumerate(pts) if p.ele_m is None]
    if not missing:
        return 0
    filled = 0
    cache_root = ors_cache_dir / "elevation"
    for start in range(0, len(missing), 200):
        batch_idx = missing[start : start + 200]
        coords = [[round(pts[i].lon, 6), round(pts[i].lat, 6)] for i in batch_idx]
        coords_req = [coords[0], coords[0]] if len(coords) == 1 else coords
        digest = hashlib.sha1(json.dumps(coords_req).encode("utf-8")).hexdigest()[:18]
        cpath = cache_root / f"{digest}.json"
        eles: list[float] | None = None
        if cpath.is_file():
            try:
                loaded = json.loads(cpath.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    eles = [float(v) for v in loaded]
            except (OSError, ValueError, TypeError):
                eles = None
        if eles is None and not offline and api_key:
            resp = _ors_post_json(
                ORS_ELEVATION_LINE_URL,
                {"format_in": "polyline", "format_out": "polyline", "geometry": coords_req},
                api_key,
                rate_limiter=rate_limiter,
            )
            raw_geom = (resp or {}).get("geometry")
            if isinstance(raw_geom, list) and len(raw_geom) >= len(batch_idx):
                parsed = [float(c[2]) for c in raw_geom[: len(batch_idx)] if len(c) >= 3 and c[2] is not None]
                if len(parsed) == len(batch_idx):
                    eles = parsed
                    try:
                        cpath.parent.mkdir(parents=True, exist_ok=True)
                        cpath.write_text(json.dumps(eles), encoding="utf-8")
                    except OSError:
                        pass
        if eles and len(eles) == len(batch_idx):
            for i, ele_m in zip(batch_idx, eles):
                pts[i].ele_m = ele_m
                filled += 1
    return filled


def _fill_linear_missing_elevations(pts: list[TrackPointRec]) -> None:
    """Linearly interpolate remaining ``None`` elevations by cumulative distance."""
    valid = [i for i, p in enumerate(pts) if p.ele_m is not None]
    if not valid or len(valid) == len(pts):
        return
    for i in range(0, valid[0]):
        pts[i].ele_m = pts[valid[0]].ele_m
    for i in range(valid[-1] + 1, len(pts)):
        pts[i].ele_m = pts[valid[-1]].ele_m
    for a_pos in range(len(valid) - 1):
        i0, i1 = valid[a_pos], valid[a_pos + 1]
        if i1 - i0 <= 1:
            continue
        e0, e1 = pts[i0].ele_m, pts[i1].ele_m
        if e0 is None or e1 is None:
            continue
        cum = [0.0]
        for k in range(i0, i1):
            cum.append(cum[-1] + haversine_m(pts[k].lat, pts[k].lon, pts[k + 1].lat, pts[k + 1].lon))
        total_d = cum[-1]
        for k in range(i0 + 1, i1):
            frac = (cum[k - i0] / total_d) if total_d > 0.0 else ((k - i0) / (i1 - i0))
            pts[k].ele_m = e0 + frac * (e1 - e0)


def enrich_track_elevations(
    pts: list[TrackPointRec],
    options: Any = None,
    api_key: str | None = None,
    *,
    offline: bool = False,
    elevation_source: str | None = None,
    dem_cache_dir: Path | None = None,
    ors_cache_dir: Path | None = None,
    routed_mode: bool = False,
    rate_limiter: OrsRateLimiter | None = None,
) -> str:
    """Apply 3-tier elevation enrichment (``auto``, ``3dep``, ``ors``, ``exif``, ``none``)."""
    pg_opt = getattr(options, "photo_gpx", None) if options is not None else None
    mp_opt = getattr(options, "maps", None) if options is not None else None
    mode = elevation_source or (str(getattr(pg_opt, "elevation_source", "auto")) if pg_opt is not None else "auto")
    eff_dem_dir = dem_cache_dir or (getattr(mp_opt, "tile_cache_dir", None) if mp_opt is not None else None) or Path(".cache/tiles")
    eff_ors_dir = ors_cache_dir or (getattr(pg_opt, "cache_dir", None) if pg_opt is not None else None) or Path(".cache/ors")
    is_routed = routed_mode or (getattr(pg_opt, "mode", "") == "routed" if pg_opt is not None else False)

    if mode == "none":
        for p in pts:
            p.ele_m = None
        return "none"
    if mode == "exif":
        _fill_linear_missing_elevations(pts)
        return "exif"
    if mode == "3dep":
        n_3dep = _enrich_elevations_3dep(pts, eff_dem_dir, offline)
        _fill_linear_missing_elevations(pts)
        return "3dep" if n_3dep > 0 else "exif"
    if mode == "ors":
        already = sum(1 for p in pts if p.ele_m is not None)
        n_ors = _enrich_elevations_ors(pts, eff_ors_dir, api_key, offline, rate_limiter=rate_limiter)
        _fill_linear_missing_elevations(pts)
        return "ors" if (already > 0 or n_ors > 0) else "exif"

    preexisting = [p.ele_m for p in pts]
    n_3dep = _enrich_elevations_3dep(pts, eff_dem_dir, offline)
    if n_3dep >= max(1, int(len(pts) * 0.6)):
        _fill_linear_missing_elevations(pts)
        return "3dep"
    for p, prev_e in zip(pts, preexisting):
        if p.ele_m is None and prev_e is not None:
            p.ele_m = prev_e
    n_ors = _enrich_elevations_ors(pts, eff_ors_dir, api_key, offline, rate_limiter=rate_limiter)
    _fill_linear_missing_elevations(pts)
    if n_3dep > 0:
        return "3dep+ors" if n_ors > 0 else "3dep+exif"
    if n_ors > 0 or any(e is not None for e in preexisting):
        return "ors" if (is_routed or n_ors > 0) else "exif"
    return "none"
