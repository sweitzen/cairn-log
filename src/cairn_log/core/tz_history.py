"""
cairn-log :: Travel Timezone Window Inference & Resolution (`tz_history.py`)
============================================================================

Infers historical travel timezone windows from Google Maps ``Timeline.json``
via ``cairn_log.adapters.google_timeline`` (distinguishing real geographic
travel from seasonal home DST transitions) and merges them with
``shared/timezone_windows.yml``, per-domain config windows, and CLI
``--tz-window`` overrides.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Sequence

from cairn_log.adapters.google_timeline import extract_timeline_offset_points
from cairn_log.config import CairnConfig
from cairn_log.domain.time_windows import (
    TravelTzWindow,
    parse_tz_window_spec,
    parse_window_bound,
    resolve_timezone,
)
from cairn_log.domain.yaml_io import coerce_yaml_finite_float, load_yaml_file


def _offset_min_label(offset_min: int) -> tuple[tzinfo, str]:
    """Build a fixed-offset ``(tzinfo, 'UTC±HH:MM')`` pair from signed UTC offset minutes."""
    if offset_min == 0:
        return timezone.utc, "UTC"
    sign = "+" if offset_min >= 0 else "-"
    hrs, mins = divmod(abs(offset_min), 60)
    lbl = f"UTC{sign}{hrs:02d}:{mins:02d}"
    return timezone(timedelta(minutes=offset_min), name=lbl), lbl


def extract_timeline_tz_windows(
    timeline_path: Path | None,
    home_tz: tzinfo,
) -> list[TravelTzWindow]:
    """Infer snappable ``TravelTzWindow`` spans from ``Timeline.json`` where local offset != ``home_tz``."""
    if timeline_path is None or not timeline_path.is_file():
        return []
    points = extract_timeline_offset_points(timeline_path)
    if not points:
        return []

    windows: list[TravelTzWindow] = []
    active_off: int | None = None
    active_start_utc: datetime | None = None
    active_end_utc: datetime | None = None
    active_prev_tz: tzinfo | None = None
    last_seen_tz: tzinfo | None = None

    def _flush_active(next_tz: tzinfo | None) -> None:
        """Emit an open away-from-home offset span without overlapping adjacent naive wall clocks."""
        nonlocal active_off, active_start_utc, active_end_utc, active_prev_tz
        if active_off is not None and active_start_utc is not None and active_end_utc is not None:
            dest_tz, dest_lbl = _offset_min_label(active_off)
            s_dest = active_start_utc.astimezone(dest_tz).replace(tzinfo=None)
            e_dest = active_end_utc.astimezone(dest_tz).replace(tzinfo=None)
            s_naive = s_dest
            if active_prev_tz is not None:
                s_prev = active_start_utc.astimezone(active_prev_tz).replace(tzinfo=None)
                if s_prev > s_naive:
                    s_naive = s_prev
            e_naive = e_dest
            if next_tz is not None:
                e_next = active_end_utc.astimezone(next_tz).replace(tzinfo=None)
                if e_next < e_naive:
                    e_naive = e_next - timedelta(seconds=1)
            if e_naive < s_naive and e_dest >= s_dest:
                s_naive, e_naive = s_dest, e_dest
            if e_naive >= s_naive:
                windows.append(
                    TravelTzWindow(
                        start_naive=s_naive,
                        end_naive=e_naive,
                        tz=dest_tz,
                        tz_name=dest_lbl,
                        snappable=True,
                    )
                )
        active_off = None
        active_start_utc = None
        active_end_utc = None
        active_prev_tz = None

    for dt_u, seg_off in points:
        home_off_td = dt_u.astimezone(home_tz).utcoffset() or timedelta(0)
        home_off_min = int(round(home_off_td.total_seconds() / 60.0))
        if seg_off == home_off_min:
            if active_off is not None:
                active_end_utc = dt_u
                _flush_active(home_tz)
            last_seen_tz = home_tz
        else:
            seg_tz, _ = _offset_min_label(seg_off)
            if active_off is None:
                active_off = seg_off
                active_start_utc = dt_u
                active_end_utc = dt_u
                active_prev_tz = last_seen_tz
            elif active_off == seg_off:
                active_end_utc = dt_u
            else:
                prev_dest_tz, _ = _offset_min_label(active_off)
                active_end_utc = dt_u
                _flush_active(seg_tz)
                active_off = seg_off
                active_start_utc = dt_u
                active_end_utc = dt_u
                active_prev_tz = prev_dest_tz
            last_seen_tz = seg_tz

    _flush_active(None)
    return windows


def load_shared_timezone_windows(yaml_path: Path | None) -> list[TravelTzWindow]:
    """Load manual historical ``timezone_windows:`` entries from ``shared/timezone_windows.yml``."""
    if yaml_path is None or not yaml_path.is_file():
        return []
    raw = load_yaml_file(yaml_path)
    if not isinstance(raw, dict):
        return []
    items = raw.get("timezone_windows") if "timezone_windows" in raw else (raw.get("windows") or [])
    if not isinstance(items, list):
        return []

    windows: list[TravelTzWindow] = []
    for entry in items:
        if isinstance(entry, str):
            windows.append(parse_tz_window_spec(entry))
        elif isinstance(entry, dict):
            s_raw = str(entry.get("start") or "").strip()
            e_raw = str(entry.get("end") or "").strip()
            tz_raw = str(entry.get("timezone") or "").strip()
            fb_off = (
                coerce_yaml_finite_float(entry["fallback_offset_hours"], "timezone_windows.fallback_offset_hours")
                if entry.get("fallback_offset_hours") is not None
                else 0.0
            )
            if s_raw and e_raw and tz_raw:
                tz_obj = resolve_timezone(tz_raw, fb_off)
                windows.append(
                    TravelTzWindow(
                        start_naive=parse_window_bound(s_raw, is_end=False),
                        end_naive=parse_window_bound(e_raw, is_end=True),
                        tz=tz_obj,
                        tz_name=tz_raw,
                        snappable=False,
                    )
                )
    return windows


def resolve_combined_tz_windows(
    cfg: CairnConfig,
    *,
    cli_specs: Sequence[str] | None = None,
    use_timeline: bool = True,
    base_tz: tzinfo | None = None,
    config_specs: Sequence[str] | None = None,
    include_auto_timeline: bool = True,
) -> tuple[list[TravelTzWindow], list[str]]:
    """Combine CLI, domain config, ``shared/timezone_windows.yml``, and Timeline windows for ``base_tz``."""
    eff_base_tz = base_tz if base_tz is not None else cfg.biometrics.libreview.home_tz
    eff_cfg_specs = tuple(
        cfg.biometrics.libreview.timezone_windows if config_specs is None else config_specs
    )
    clean_cli = tuple(cli_specs or ())

    combined: list[TravelTzWindow] = []
    sources_used: list[str] = []

    if clean_cli:
        for spec in clean_cli:
            combined.append(parse_tz_window_spec(spec))
        sources_used.append(f"CLI ({len(clean_cli)})")

    if eff_cfg_specs:
        for spec in eff_cfg_specs:
            combined.append(parse_tz_window_spec(spec))
        sources_used.append(f"config ({len(eff_cfg_specs)})")

    shared_wins = load_shared_timezone_windows(cfg.paths.shared_timezone_windows)
    if shared_wins:
        combined.extend(shared_wins)
        sources_used.append(f"shared_yml ({len(shared_wins)})")

    if (
        use_timeline
        and include_auto_timeline
        and cfg.paths.timeline_json is not None
        and cfg.paths.timeline_json.is_file()
    ):
        tl_wins = extract_timeline_tz_windows(cfg.paths.timeline_json, eff_base_tz)
        if tl_wins:
            combined.extend(tl_wins)
            sources_used.append(f"Timeline.json ({len(tl_wins)})")

    return combined, sources_used
