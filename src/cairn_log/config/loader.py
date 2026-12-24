"""
cairn-log :: 3-Tier Configuration Loader & Portable Lockfile Serializer
=======================================================================

Resolves configuration across four precedence layers:
  1. Built-in schema defaults (``DEFAULT_CONFIG``)
  2. Git-tracked project defaults (``config.yml``)
  3. Gitignored workstation defaults (``shared/user.yml``) or portable archive
     lockfile (``trips/<slug>/trip.lock.yml``)
  4. Gitignored trip overrides (``trips/<slug>/trip.yml``)

Enforces strict workspace isolation: trip-scoped commands require an active
trip workspace under ``trips/<slug>/`` or an explicit ``--trip <path>``.
"""

from __future__ import annotations

import copy
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cairn_log.config.schema import (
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
    AnnotatedGpxConfig,
    serialize_dataclass_to_dict,
)
from cairn_log.domain.constants import (
    RESOLVED_CONFIG_FILENAME,
    TRIP_CONFIG_FILENAMES,
    TRIP_LOCK_FILENAME,
    USER_CONFIG_FILENAMES,
)
from cairn_log.domain.time_windows import parse_tz_window_spec
from cairn_log.domain.yaml_io import dump_yaml_text, load_yaml_file

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.yml"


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


def _validate_dataclass_fields(cls: type, kwargs: dict[str, Any], section: str) -> Any:
    """Validate ``choices``, ``min``, and ``max`` field metadata before instantiating ``cls``."""
    for fld in fields(cls):
        if fld.name not in kwargs:
            continue
        val = kwargs[fld.name]
        if val is None:
            continue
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
    """Resolve repository-scoped and trip-scoped filesystem paths without ``data/`` fallbacks."""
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
    """Coerce primitive booleans, numbers, strings, and tuples onto ``cls``."""
    defaults = cls()
    kwargs: dict[str, Any] = {}
    for fld in fields(cls):
        yaml_k = fld.metadata.get("yaml_key", fld.name)
        val = raw_sec.get(yaml_k, getattr(defaults, fld.name))
        def_val = getattr(defaults, fld.name)
        if val is None:
            kwargs[fld.name] = None
        elif isinstance(def_val, bool):
            kwargs[fld.name] = bool(val)
        elif isinstance(def_val, int) and not isinstance(def_val, bool):
            kwargs[fld.name] = int(val)
        elif isinstance(def_val, float):
            kwargs[fld.name] = float(val)
        elif isinstance(def_val, Path):
            kwargs[fld.name] = Path(str(val)).expanduser()
        elif isinstance(def_val, tuple):
            kwargs[fld.name] = _coerce_str_tuple(val, f"{section}.{yaml_k}")
        else:
            kwargs[fld.name] = str(val) if not isinstance(val, (dict, list)) else val
    return _validate_dataclass_fields(cls, kwargs, section)


def load_config(
    config_path: str | Path | None = None,
    *,
    trip: str | Path | None = None,
    allow_auto_trip: bool = True,
    require_trip: bool = False,
) -> CairnConfig:
    """Load and validate 3-tier ``CairnConfig`` across project, user, and trip YAML files."""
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

    raw_shared_dir = Path(str(merged["paths"]["shared_dir"])).expanduser()
    shared_dir = raw_shared_dir if raw_shared_dir.is_absolute() else (repo_root / raw_shared_dir)
    user_cfg_path = _find_first_existing(shared_dir, USER_CONFIG_FILENAMES)
    if user_cfg_path is not None:
        user_raw = load_yaml_file(user_cfg_path)
        if not isinstance(user_raw, dict):
            raise ValueError(f"Top-level YAML in {user_cfg_path} must be a mapping.")
        merged = deep_merge_dicts(merged, user_raw)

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
        if user_cfg_path is None and lock_path.is_file():
            lock_raw = load_yaml_file(lock_path)
            if isinstance(lock_raw, dict):
                lock_clean = {k: v for k, v in lock_raw.items() if k in DEFAULT_CONFIG and k != "paths"}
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

    tr_raw = merged["trip"]
    def_days = tr_raw.get("default_days")
    trip_cfg = TripConfig(
        timezone=str(tr_raw.get("timezone") or "UTC"),
        fallback_utc_offset_hours=float(tr_raw.get("fallback_utc_offset_hours", 0.0)),
        timezone_label=str(tr_raw["timezone_label"]).strip() if tr_raw.get("timezone_label") else None,
        default_days=_coerce_str_tuple(def_days, "trip.default_days") if def_days is not None else None,
    )

    md_raw = merged["media"]
    media_cfg = MediaConfig(
        image_exts=tuple(str(e).lower() for e in _coerce_str_tuple(md_raw.get("image_exts"), "media.image_exts")),
        video_exts=tuple(str(e).lower() for e in _coerce_str_tuple(md_raw.get("video_exts"), "media.video_exts")),
        gps_status_token=str(md_raw.get("gps_status_token", "gps status")).lower(),
        exclude_files=_coerce_exclude_files(md_raw.get("exclude_files")),
    )

    wx_raw = dict(merged["weather"])
    raw_sensors = wx_raw.pop("sensors", []) or []
    sensors = tuple(
        WeatherSensorConfig(
            id=str(s.get("id", "")).strip(),
            file=str(s.get("file", f"thermo_hygro_{s.get('id', 'a')}.csv")).strip(),
            zip_glob=str(s.get("zip_glob", f"thermo_hygro_{s.get('id', 'a')}*.zip")).strip(),
            label=str(s.get("label", f"Sensor {str(s.get('id', '')).upper()}")).strip(),
        )
        for s in raw_sensors
        if isinstance(s, dict) and str(s.get("id", "")).strip()
    )
    cal_t = wx_raw.get("calibration_temp_offset_f")
    cal_rh = wx_raw.get("calibration_rh_offset_pct")
    wx_base = _coerce_simple_section(
        WeatherConfig,
        {
            **wx_raw,
            "calibration_temp_offset_f": float(cal_t) if cal_t is not None else None,
            "calibration_rh_offset_pct": float(cal_rh) if cal_rh is not None else None,
            "sensors": (),
        },
        "weather",
    )
    weather_cfg = WeatherConfig(**{**{f.name: getattr(wx_base, f.name) for f in fields(WeatherConfig)}, "sensors": sensors})

    bio_raw = dict(merged["biometrics"])
    lr_raw = bio_raw.pop("libreview", {}) or {}
    lr_cfg = _coerce_simple_section(LibreViewConfig, lr_raw, "biometrics.libreview")
    for spec in lr_cfg.timezone_windows:
        parse_tz_window_spec(spec)
    bio_base = _coerce_simple_section(BiometricsConfig, {**bio_raw, "libreview": lr_cfg}, "biometrics")
    biometrics_cfg = BiometricsConfig(
        **{**{f.name: getattr(bio_base, f.name) for f in fields(BiometricsConfig)}, "libreview": lr_cfg}
    )

    pg_raw = dict(merged["photo_gpx"])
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
            "timeline_clip_to_photos_min": float(clip_raw) if clip_raw is not None else None,
        },
        "photo_gpx",
    )

    su_raw = dict(merged["story_units"])
    man_splits = _coerce_manual_splits(su_raw.pop("manual_splits", None))
    su_base = _coerce_simple_section(StoryUnitsConfig, {**su_raw, "manual_splits": {}}, "story_units")
    su_cfg = StoryUnitsConfig(
        **{**{f.name: getattr(su_base, f.name) for f in fields(StoryUnitsConfig)}, "manual_splits": man_splits}
    )

    mp_raw = dict(merged["maps"])
    tc_raw = Path(str(mp_raw.get("tile_cache_dir", ".cache/tiles"))).expanduser()
    mp_raw["tile_cache_dir"] = tc_raw if tc_raw.is_absolute() else (repo_root / tc_raw)
    maps_cfg = _coerce_simple_section(MapsConfig, mp_raw, "maps")

    xl_raw = dict(merged["excel_upload"])
    xl_cfg = ExcelUploadConfig(
        output_filename=str(xl_raw.get("output_filename", "gpx_tracks.xlsx")),
        drive_sheet_title=str(xl_raw.get("drive_sheet_title", "cairn-log GPX Tracks")),
        drive_folder_id=str(xl_raw["drive_folder_id"]).strip() if xl_raw.get("drive_folder_id") else None,
        include_waypoints_sheet=bool(xl_raw.get("include_waypoints_sheet", True)),
    )

    jr_raw = dict(merged["journal"])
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
