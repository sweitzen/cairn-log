"""
cairn-log :: 3-Tier Configuration Loader & Portable Lockfile Serializer
=======================================================================

Resolves configuration across five deterministic precedence layers:
  1. Built-in schema defaults (``DEFAULT_CONFIG``)
  2. Git-tracked project defaults (``config.yml``)
  3. Gitignored workstation defaults (``shared/user.yml``)
  4. Portable archive lockfile (``trips/<slug>/trip.lock.yml``, excluding host paths)
  5. Gitignored trip overrides (``trips/<slug>/trip.yml``)

Enforces strict workspace isolation and unknown-key validation across all 16
configuration sections.
"""

from __future__ import annotations

import copy
from dataclasses import fields
from datetime import datetime, timezone
import math
from pathlib import Path
import re
from typing import Any

from cairn_log.config.schema import (
    AnnotatedGpxConfig,
    BiometricsConfig,
    CairnConfig,
    ContactSheetConfig,
    DEFAULT_CONFIG,
    EnergyConfig,
    ExcelUploadConfig,
    GpxConfig,
    JournalConfig,
    LibreViewConfig,
    MapsConfig,
    MediaConfig,
    PathsConfig,
    PhotoGpxConfig,
    StoryUnitsConfig,
    TaggingConfig,
    TelemetryConfig,
    TripConfig,
    WeatherConfig,
    WeatherSensorConfig,
    serialize_dataclass_to_dict,
)
from cairn_log.domain.constants import (
    RESOLVED_CONFIG_FILENAME,
    TRIP_CONFIG_FILENAMES,
    TRIP_LOCK_FILENAME,
    USER_CONFIG_FILENAMES,
    normalize_journal_basemap,
    normalize_static_basemap,
)
from cairn_log.domain.geo import extract_date_str
from cairn_log.domain.time_windows import parse_tz_window_spec
from cairn_log.domain.yaml_io import dump_yaml_text, load_yaml_file

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.yml"
YEAR_MONTH_SLUG_RE = re.compile(r"(20\d{2})[-_](0[1-9]|1[0-2])")
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a deep copy of ``base`` without mutating inputs."""
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_dicts(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _find_first_existing(directory: Path, names: tuple[str, ...]) -> Path | None:
    """Return the first file in ``names`` present inside ``directory``, or ``None``."""
    for name in names:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def discover_trips_in_dir(trips_dir: Path) -> list[Path]:
    """Return sorted valid trip workspace directories inside ``trips_dir``."""
    if not trips_dir.is_dir():
        return []
    found: list[Path] = []
    for child in sorted(trips_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        has_marker = (
            _find_first_existing(child, TRIP_CONFIG_FILENAMES) is not None
            or (child / TRIP_LOCK_FILENAME).is_file()
            or (child / "sources.yml").is_file()
            or (child / "gpx").is_dir()
        )
        if has_marker:
            found.append(child)
    return found


def resolve_trip_workspace(
    repo_root: Path,
    trips_dir: Path,
    trip_arg: str | Path | None,
    *,
    allow_auto_trip: bool = True,
    require_trip: bool = True,
) -> tuple[Path | None, str | None, Path | None]:
    """Locate ``(trip_root, trip_slug, trip_config_path)`` for the active invocation."""
    if trip_arg is not None and str(trip_arg).strip():
        raw_str = str(trip_arg).strip()
        cand_direct = Path(raw_str).expanduser()
        cand_in_trips = trips_dir / raw_str
        if cand_direct.is_dir():
            t_root = cand_direct.resolve()
        elif cand_in_trips.is_dir():
            t_root = cand_in_trips.resolve()
        else:
            raise FileNotFoundError(
                f"Trip workspace '{raw_str}' not found at '{cand_direct}' or '{cand_in_trips}'."
            )
        t_cfg = _find_first_existing(t_root, TRIP_CONFIG_FILENAMES)
        return t_root, t_root.name, t_cfg

    if not allow_auto_trip:
        if require_trip:
            raise ValueError("An explicit trip workspace is required (--trip <slug_or_path>).")
        return None, None, None

    cwd = Path.cwd().resolve()
    if cwd != repo_root.resolve():
        cwd_trip_cfg = _find_first_existing(cwd, TRIP_CONFIG_FILENAMES)
        if cwd_trip_cfg is not None or (cwd / TRIP_LOCK_FILENAME).is_file():
            return cwd, cwd.name, cwd_trip_cfg

    discovered = discover_trips_in_dir(trips_dir)
    if len(discovered) == 1:
        sole = discovered[0].resolve()
        return sole, sole.name, _find_first_existing(sole, TRIP_CONFIG_FILENAMES)

    if len(discovered) > 1:
        if not require_trip:
            return None, None, None
        slugs = ", ".join(p.name for p in discovered)
        raise ValueError(
            f"Multiple trips exist under {trips_dir}: [{slugs}]. Pass --trip <slug> to select one."
        )

    if require_trip:
        raise ValueError(
            f"No active trip workspace found under {trips_dir}. "
            "Initialize one with 'cairn init <slug>' or pass '--trip <path>'."
        )
    return None, None, None


def _coerce_bool(val: Any, label: str) -> bool:
    """Strictly validate and coerce YAML boolean tokens without truthy-string pitfalls."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        if val in (0, 1):
            return bool(val)
        raise ValueError(f"Expected a boolean for '{label}', got {val!r}.")
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
        raise ValueError(f"Expected a boolean for '{label}', got {val!r}.")
    raise ValueError(f"Expected a boolean for '{label}', got {type(val).__name__}.")


def _validate_known_keys(cls: type, raw_sec: Any, section: str) -> dict[str, Any]:
    """Verify ``raw_sec`` is a mapping containing only declared non-internal keys of ``cls``."""
    if not isinstance(raw_sec, dict):
        raise ValueError(f"Configuration section '{section}' must be a YAML mapping, got {type(raw_sec).__name__}.")
    allowed = {
        fld.metadata.get("yaml_key", fld.name)
        for fld in fields(cls)
        if not fld.metadata.get("internal")
    }
    unknown = sorted(set(raw_sec.keys()) - allowed)
    if unknown:
        raise ValueError(
            f"Unknown configuration key(s) in '{section}': {unknown}; allowed keys: {sorted(allowed)}."
        )
    return raw_sec


def _coerce_str_tuple(raw: Any, label: str) -> tuple[str, ...]:
    """Validate and convert a YAML sequence into a tuple of non-empty strings."""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"Expected a list for '{label}', got {type(raw).__name__}.")
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _coerce_exclude_files(raw: Any) -> tuple[str, ...] | dict[str, tuple[str, ...]]:
    """Coerce ``media.exclude_files`` as either a flat tuple or a date-keyed dict of tuples."""
    if raw is None or raw == [] or raw == {}:
        return ()
    if isinstance(raw, (list, tuple)):
        return _coerce_str_tuple(raw, "media.exclude_files")
    if isinstance(raw, dict):
        return {
            str(date_k).strip(): _coerce_str_tuple(patterns, f"media.exclude_files.{date_k}")
            for date_k, patterns in raw.items()
            if patterns
        }
    raise ValueError("media.exclude_files must be a list of patterns or a date-keyed mapping.")


def _coerce_manual_splits(raw: Any) -> dict[str, tuple[str, ...]]:
    """Coerce ``story_units.manual_splits`` date-to-anchor-filenames mapping."""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("story_units.manual_splits must be a date-keyed mapping of anchor filenames.")
    return {
        str(date_k).strip(): _coerce_str_tuple(anchors, f"story_units.manual_splits.{date_k}")
        for date_k, anchors in raw.items()
        if anchors
    }


def _coerce_finite_float(val: Any, label: str) -> float:
    """Validate and coerce ``val`` into a finite floating-point number."""
    if isinstance(val, bool):
        raise ValueError(f"Expected a number for '{label}', got bool.")
    fval = float(val)
    if not math.isfinite(fval):
        raise ValueError(f"Expected a finite number for '{label}', got {val!r}.")
    return fval


def _validate_utc_offset_hours(val: float, label: str) -> float:
    """Verify a fallback UTC offset in hours is finite and strictly within (-24, 24)."""
    if not math.isfinite(val) or not (-24.0 < val < 24.0):
        raise ValueError(f"'{label}' must be strictly between -24 and +24 hours, got {val!r}.")
    return val


def _validate_dataclass_fields(cls: type, kwargs: dict[str, Any], section: str) -> Any:
    """Validate finiteness, ``choices``, ``min``, and ``max`` field metadata before instantiating ``cls``."""
    for fld in fields(cls):
        if fld.name not in kwargs:
            continue
        val = kwargs[fld.name]
        if val is None:
            continue
        if isinstance(val, float) and not math.isfinite(val):
            raise ValueError(f"'{section}.{fld.name}' must be a finite number, got {val!r}.")
        choices = fld.metadata.get("choices")
        if choices and val not in choices:
            raise ValueError(
                f"Invalid value {val!r} for '{section}.{fld.name}'; expected one of {choices}."
            )
        min_v = fld.metadata.get("min")
        if min_v is not None and isinstance(val, (int, float)) and val < min_v:
            raise ValueError(f"'{section}.{fld.name}' must be >= {min_v}, got {val}.")
        max_v = fld.metadata.get("max")
        if max_v is not None and isinstance(val, (int, float)) and val > max_v:
            raise ValueError(f"'{section}.{fld.name}' must be <= {max_v}, got {val}.")
    return cls(**kwargs)


def _resolve_paths(
    raw_paths: dict[str, Any],
    repo_root: Path,
    trip_root: Path | None,
) -> PathsConfig:
    """Resolve repository-scoped and trip-scoped filesystem paths onto ``PathsConfig``."""
    _validate_known_keys(PathsConfig, raw_paths, "paths")
    base_for_trip = trip_root if trip_root is not None else repo_root

    def _res(raw_val: Any, base: Path) -> Path:
        """Resolve ``raw_val`` against ``base`` when relative."""
        p = Path(str(raw_val)).expanduser()
        return p if p.is_absolute() else (base / p)

    kwargs: dict[str, Any] = {}
    for fld in fields(PathsConfig):
        raw_v = raw_paths.get(fld.name, getattr(PathsConfig(), fld.name))
        scope = fld.metadata.get("scope", "trip")
        if scope == "host_opt":
            kwargs[fld.name] = _res(raw_v, repo_root) if raw_v else None
        elif scope == "timeline":
            if raw_v is None or str(raw_v).strip() == "":
                kwargs[fld.name] = None
            else:
                p_cand = Path(str(raw_v)).expanduser()
                if p_cand.is_absolute():
                    kwargs[fld.name] = p_cand
                elif trip_root is not None and (trip_root / "Timeline.json").is_file() and str(raw_v) == "shared/Timeline.json":
                    kwargs[fld.name] = trip_root / "Timeline.json"
                else:
                    kwargs[fld.name] = repo_root / p_cand
        elif scope == "trip_photos":
            p_cand = _res(raw_v, base_for_trip)
            if (
                trip_root is not None
                and str(raw_v) == "sources.yml"
                and not p_cand.exists()
                and (trip_root / "photos").exists()
            ):
                kwargs[fld.name] = trip_root / "photos"
            else:
                kwargs[fld.name] = p_cand
        elif scope == "repo":
            kwargs[fld.name] = _res(raw_v, repo_root)
        else:
            kwargs[fld.name] = _res(raw_v, base_for_trip)
    return PathsConfig(**kwargs)


def _coerce_simple_section(cls: type, raw_sec: dict[str, Any], section: str) -> Any:
    """Validate keys and coerce primitive booleans, numbers, strings, and tuples onto ``cls``."""
    _validate_known_keys(cls, raw_sec, section)
    defaults = cls()
    kwargs: dict[str, Any] = {}
    for fld in fields(cls):
        if fld.metadata.get("internal"):
            continue
        yaml_k = fld.metadata.get("yaml_key", fld.name)
        val = raw_sec.get(yaml_k, getattr(defaults, fld.name))
        def_val = getattr(defaults, fld.name)
        label = f"{section}.{yaml_k}"
        if val is None:
            kwargs[fld.name] = None
        elif isinstance(def_val, bool):
            kwargs[fld.name] = _coerce_bool(val, label)
        elif isinstance(def_val, int) and not isinstance(def_val, bool):
            if isinstance(val, bool):
                raise ValueError(f"Expected an integer for '{label}', got bool.")
            kwargs[fld.name] = int(val)
        elif isinstance(def_val, float):
            kwargs[fld.name] = _coerce_finite_float(val, label)
        elif isinstance(def_val, Path):
            kwargs[fld.name] = Path(str(val)).expanduser()
        elif isinstance(def_val, tuple):
            kwargs[fld.name] = _coerce_str_tuple(val, label)
        else:
            kwargs[fld.name] = str(val) if not isinstance(val, (dict, list)) else val
    return _validate_dataclass_fields(cls, kwargs, section)


def _infer_trip_reference_date(
    default_days: tuple[str, ...] | None,
    trip_slug: str | None,
    gpx_dir: Path | None,
) -> str | None:
    """Infer an ISO reference date for DST-aware ``TripConfig.tz_label`` resolution."""
    if default_days:
        for tok in default_days:
            found = extract_date_str(tok)
            if found:
                return found
    if trip_slug:
        found_ymd = extract_date_str(trip_slug)
        if found_ymd:
            return found_ymd
        m_ym = YEAR_MONTH_SLUG_RE.search(trip_slug)
        if m_ym:
            return f"{m_ym.group(1)}-{m_ym.group(2)}-15"
    if gpx_dir is not None and gpx_dir.is_dir():
        for gf in sorted(gpx_dir.glob("*.gpx")):
            found_gpx = extract_date_str(gf.name)
            if found_gpx:
                return found_gpx
    return None


def load_config(
    config_path: str | Path | None = None,
    *,
    trip: str | Path | None = None,
    allow_auto_trip: bool = True,
    require_trip: bool = False,
) -> CairnConfig:
    """Load and validate ``CairnConfig`` across project, user, portable lockfile, and trip YAML files."""
    if config_path is not None:
        proj_cfg_path = Path(config_path).expanduser().resolve()
        if not proj_cfg_path.is_file():
            raise FileNotFoundError(f"Configuration file not found: {proj_cfg_path}")
        repo_root = proj_cfg_path.parent
    else:
        cwd_cfg = Path.cwd().resolve() / "config.yml"
        if cwd_cfg.is_file():
            proj_cfg_path = cwd_cfg
            repo_root = cwd_cfg.parent
        else:
            proj_cfg_path = DEFAULT_CONFIG_PATH
            repo_root = REPO_ROOT

    merged = copy.deepcopy(DEFAULT_CONFIG)
    source_path: Path | None = None
    if proj_cfg_path.is_file():
        proj_raw = load_yaml_file(proj_cfg_path)
        if not isinstance(proj_raw, dict):
            raise ValueError(f"Top-level YAML in {proj_cfg_path} must be a mapping.")
        merged = deep_merge_dicts(merged, proj_raw)
        source_path = proj_cfg_path

    if not isinstance(merged.get("paths"), dict):
        raise ValueError("Configuration section 'paths' must be a YAML mapping.")
    raw_shared_dir = Path(str(merged["paths"]["shared_dir"])).expanduser()
    shared_dir = raw_shared_dir if raw_shared_dir.is_absolute() else (repo_root / raw_shared_dir)
    user_cfg_path = _find_first_existing(shared_dir, USER_CONFIG_FILENAMES)
    if user_cfg_path is not None:
        user_raw = load_yaml_file(user_cfg_path)
        if not isinstance(user_raw, dict):
            raise ValueError(f"Top-level YAML in {user_cfg_path} must be a mapping.")
        merged = deep_merge_dicts(merged, user_raw)

    if not isinstance(merged.get("paths"), dict):
        raise ValueError("Configuration section 'paths' must be a YAML mapping.")
    raw_trips_dir = Path(str(merged["paths"]["trips_dir"])).expanduser()
    trips_dir = raw_trips_dir if raw_trips_dir.is_absolute() else (repo_root / raw_trips_dir)

    trip_root, trip_slug, trip_cfg_path = resolve_trip_workspace(
        repo_root,
        trips_dir,
        trip,
        allow_auto_trip=allow_auto_trip,
        require_trip=require_trip,
    )

    if trip_root is not None:
        lock_path = trip_root / TRIP_LOCK_FILENAME
        if lock_path.is_file():
            lock_raw = load_yaml_file(lock_path)
            if isinstance(lock_raw, dict):
                lock_clean: dict[str, Any] = {}
                for sec_k, sec_v in lock_raw.items():
                    if sec_k in DEFAULT_CONFIG and sec_k != "paths" and isinstance(sec_v, dict):
                        default_sec = DEFAULT_CONFIG[sec_k]
                        if isinstance(default_sec, dict):
                            lock_clean[sec_k] = {nk: nv for nk, nv in sec_v.items() if nk in default_sec}
                        else:
                            lock_clean[sec_k] = sec_v
                merged = deep_merge_dicts(merged, lock_clean)
        if trip_cfg_path is not None:
            trip_raw = load_yaml_file(trip_cfg_path)
            if not isinstance(trip_raw, dict):
                raise ValueError(f"Top-level YAML in {trip_cfg_path} must be a mapping.")
            merged = deep_merge_dicts(merged, trip_raw)

    unknown_top = set(merged.keys()) - set(DEFAULT_CONFIG.keys())
    if unknown_top:
        raise ValueError(f"Unknown top-level configuration section(s): {sorted(unknown_top)}.")

    paths_cfg = _resolve_paths(merged["paths"], repo_root, trip_root)

    tr_raw = _validate_known_keys(TripConfig, merged["trip"], "trip")
    def_days = tr_raw.get("default_days")
    coerced_days = _coerce_str_tuple(def_days, "trip.default_days") if def_days is not None else None
    ref_date = _infer_trip_reference_date(coerced_days, trip_slug, paths_cfg.gpx_dir if trip_root is not None else None)
    tr_fb = _validate_utc_offset_hours(
        _coerce_finite_float(tr_raw.get("fallback_utc_offset_hours", 0.0), "trip.fallback_utc_offset_hours"),
        "trip.fallback_utc_offset_hours",
    )
    trip_cfg = TripConfig(
        timezone=str(tr_raw.get("timezone") or "UTC"),
        fallback_utc_offset_hours=tr_fb,
        timezone_label=str(tr_raw["timezone_label"]).strip() if tr_raw.get("timezone_label") else None,
        default_days=coerced_days,
        reference_date=ref_date,
    )

    md_raw = _validate_known_keys(MediaConfig, merged["media"], "media")
    media_cfg = MediaConfig(
        image_exts=tuple(str(e).lower() for e in _coerce_str_tuple(md_raw.get("image_exts"), "media.image_exts")),
        video_exts=tuple(str(e).lower() for e in _coerce_str_tuple(md_raw.get("video_exts"), "media.video_exts")),
        gps_status_token=str(md_raw.get("gps_status_token", "gps status")).lower(),
        exclude_files=_coerce_exclude_files(md_raw.get("exclude_files")),
    )

    wx_raw = dict(_validate_known_keys(WeatherConfig, merged["weather"], "weather"))
    raw_sensors = wx_raw.pop("sensors", [])
    if raw_sensors is None:
        raw_sensors = []
    if not isinstance(raw_sensors, (list, tuple)):
        raise ValueError("Configuration key 'weather.sensors' must be a list of sensor mappings.")
    sensors_list: list[WeatherSensorConfig] = []
    for idx, s in enumerate(raw_sensors):
        _validate_known_keys(WeatherSensorConfig, s, f"weather.sensors[{idx}]")
        s_id = str(s.get("id", "")).strip()
        if not s_id:
            continue
        sensors_list.append(
            WeatherSensorConfig(
                id=s_id,
                file=str(s.get("file", f"thermo_hygro_{s_id}.csv")).strip(),
                zip_glob=str(s.get("zip_glob", f"thermo_hygro_{s_id}*.zip")).strip(),
                label=str(s.get("label", f"Sensor {s_id.upper()}")).strip(),
            )
        )
    sensors = tuple(sensors_list)
    cal_t = wx_raw.get("calibration_temp_offset_f")
    cal_rh = wx_raw.get("calibration_rh_offset_pct")
    wx_base = _coerce_simple_section(
        WeatherConfig,
        {
            **wx_raw,
            "calibration_temp_offset_f": _coerce_finite_float(cal_t, "weather.calibration_temp_offset_f") if cal_t is not None else None,
            "calibration_rh_offset_pct": _coerce_finite_float(cal_rh, "weather.calibration_rh_offset_pct") if cal_rh is not None else None,
            "sensors": (),
        },
        "weather",
    )
    _validate_utc_offset_hours(wx_base.fallback_utc_offset_hours, "weather.fallback_utc_offset_hours")
    weather_cfg = WeatherConfig(**{**{f.name: getattr(wx_base, f.name) for f in fields(WeatherConfig)}, "sensors": sensors})

    bio_raw = dict(_validate_known_keys(BiometricsConfig, merged["biometrics"], "biometrics"))
    lr_raw = bio_raw.pop("libreview", {})
    if lr_raw is None:
        lr_raw = {}
    lr_cfg = _coerce_simple_section(LibreViewConfig, lr_raw, "biometrics.libreview")
    _validate_utc_offset_hours(lr_cfg.fallback_utc_offset_hours, "biometrics.libreview.fallback_utc_offset_hours")
    for spec in lr_cfg.timezone_windows:
        parse_tz_window_spec(spec)
    bio_base = _coerce_simple_section(BiometricsConfig, {**bio_raw, "libreview": lr_cfg}, "biometrics")
    if not (bio_base.glucose_low_mg_dl < bio_base.glucose_high_mg_dl <= bio_base.glucose_very_high_mg_dl):
        raise ValueError(
            "biometrics glucose thresholds must satisfy glucose_low_mg_dl < glucose_high_mg_dl <= glucose_very_high_mg_dl."
        )
    biometrics_cfg = BiometricsConfig(
        **{**{f.name: getattr(bio_base, f.name) for f in fields(BiometricsConfig)}, "libreview": lr_cfg}
    )

    pg_raw = dict(_validate_known_keys(PhotoGpxConfig, merged["photo_gpx"], "photo_gpx"))
    base_for_pg = trip_root if trip_root is not None else repo_root
    pg_out_raw = Path(str(pg_raw.get("output_dir", "gpx"))).expanduser()
    pg_cache_raw = Path(str(pg_raw.get("cache_dir", ".cache/ors"))).expanduser()
    clip_raw = pg_raw.get("timeline_clip_to_photos_min")
    pg_base = _coerce_simple_section(
        PhotoGpxConfig,
        {
            **pg_raw,
            "output_dir": pg_out_raw if pg_out_raw.is_absolute() else (base_for_pg / pg_out_raw),
            "cache_dir": pg_cache_raw if pg_cache_raw.is_absolute() else (repo_root / pg_cache_raw),
            "timeline_clip_to_photos_min": _coerce_finite_float(clip_raw, "photo_gpx.timeline_clip_to_photos_min") if clip_raw is not None else None,
        },
        "photo_gpx",
    )

    su_raw = dict(_validate_known_keys(StoryUnitsConfig, merged["story_units"], "story_units"))
    man_splits = _coerce_manual_splits(su_raw.pop("manual_splits", None))
    su_base = _coerce_simple_section(StoryUnitsConfig, {**su_raw, "manual_splits": {}}, "story_units")
    if su_base.target_min_items > su_base.max_items_per_unit or su_base.target_ideal_low > su_base.target_ideal_high:
        raise ValueError(
            "story_units bounds must satisfy target_min_items <= max_items_per_unit and target_ideal_low <= target_ideal_high."
        )
    su_cfg = StoryUnitsConfig(
        **{**{f.name: getattr(su_base, f.name) for f in fields(StoryUnitsConfig)}, "manual_splits": man_splits}
    )

    mp_raw = dict(_validate_known_keys(MapsConfig, merged["maps"], "maps"))
    tc_raw = Path(str(mp_raw.get("tile_cache_dir", ".cache/tiles"))).expanduser()
    mp_raw["tile_cache_dir"] = tc_raw if tc_raw.is_absolute() else (repo_root / tc_raw)
    if mp_raw.get("basemap") is not None:
        mp_raw["basemap"] = normalize_static_basemap(str(mp_raw["basemap"]))
    maps_cfg = _coerce_simple_section(MapsConfig, mp_raw, "maps")
    if maps_cfg.contour_color.strip().lower() != "original" and not HEX_COLOR_RE.match(maps_cfg.contour_color.strip()):
        raise ValueError(f"Invalid hex color {maps_cfg.contour_color!r} for 'maps.contour_color'.")
    for color_fld in ("track_highlight_color", "track_context_color", "pin_photo_color", "pin_video_color", "wedge_color"):
        c_val = str(getattr(maps_cfg, color_fld)).strip()
        if not HEX_COLOR_RE.match(c_val):
            raise ValueError(f"Invalid hex color {c_val!r} for 'maps.{color_fld}'.")

    xl_raw = dict(_validate_known_keys(ExcelUploadConfig, merged["excel_upload"], "excel_upload"))
    xl_cfg = _coerce_simple_section(
        ExcelUploadConfig,
        {
            **xl_raw,
            "drive_folder_id": str(xl_raw["drive_folder_id"]).strip() if xl_raw.get("drive_folder_id") else None,
        },
        "excel_upload",
    )

    jr_raw = dict(_validate_known_keys(JournalConfig, merged["journal"], "journal"))
    if jr_raw.get("default_basemap") is not None:
        jr_raw["default_basemap"] = normalize_journal_basemap(str(jr_raw["default_basemap"]))
    jr_base = _coerce_simple_section(
        JournalConfig,
        {
            **jr_raw,
            "base_url": str(jr_raw["base_url"]).strip() if jr_raw.get("base_url") else None,
            "og_image": str(jr_raw["og_image"]).strip() if jr_raw.get("og_image") else None,
        },
        "journal",
    )

    return CairnConfig(
        trip=trip_cfg,
        paths=paths_cfg,
        media=media_cfg,
        telemetry=_coerce_simple_section(TelemetryConfig, merged["telemetry"], "telemetry"),
        gpx=_coerce_simple_section(GpxConfig, merged["gpx"], "gpx"),
        weather=weather_cfg,
        biometrics=biometrics_cfg,
        energy=_coerce_simple_section(EnergyConfig, merged["energy"], "energy"),
        photo_gpx=pg_base,
        story_units=su_cfg,
        contact_sheets=_coerce_simple_section(ContactSheetConfig, merged["contact_sheets"], "contact_sheets"),
        excel_upload=xl_cfg,
        maps=maps_cfg,
        annotated_gpx=_coerce_simple_section(AnnotatedGpxConfig, merged["annotated_gpx"], "annotated_gpx"),
        journal=jr_base,
        tagging=_coerce_simple_section(TaggingConfig, merged["tagging"], "tagging"),
        repo_root=repo_root,
        source_path=source_path,
        user_config_path=user_cfg_path,
        trip_root=trip_root,
        trip_slug=trip_slug,
        trip_config_path=trip_cfg_path,
    )


def build_portable_lock_payload(cfg: CairnConfig, command_name: str = "archive") -> dict[str, Any]:
    """Build a host-path-free portable configuration dictionary for ``trip.lock.yml``."""
    portable = serialize_dataclass_to_dict(cfg, portable_only=True, trip_root=cfg.trip_root)
    return {
        "_lock_meta": {
            "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "command": command_name,
            "trip_slug": cfg.trip_slug,
        },
        **portable,
    }


def save_trip_lock(cfg: CairnConfig, command_name: str = "archive") -> Path:
    """Write portable host-path-free ``trips/<slug>/trip.lock.yml`` inside ``cfg.trip_root``."""
    if cfg.trip_root is None:
        raise ValueError("Cannot write trip.lock.yml without an active trip workspace.")
    lock_path = cfg.trip_root / TRIP_LOCK_FILENAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = build_portable_lock_payload(cfg, command_name=command_name)
    lock_path.write_text(dump_yaml_text(payload), encoding="utf-8")
    return lock_path


def save_resolved_config(cfg: CairnConfig, command_name: str) -> Path:
    """Write an epistemic build receipt to ``output/_resolved_config.yml`` (disposable)."""
    out_path = cfg.paths.output_dir / RESOLVED_CONFIG_FILENAME
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = build_portable_lock_payload(cfg, command_name=command_name)
    out_path.write_text(dump_yaml_text(payload), encoding="utf-8")
    return out_path
