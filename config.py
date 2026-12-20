"""
cairn-log :: Central YAML Configuration Loader & Typed Settings Schema
======================================================================

Purpose
-------
Provides a single, validated configuration loader shared across all six
``cairn-log`` pipeline scripts:

- ``photos_to_gpx.py``
- ``check_alignment.py``
- ``export_units.py``
- ``export_maps.py``
- ``gpx_to_excel.py``
- ``media_metadata_tagger.py``

Loads ``config.yml`` from the project root (or a custom path supplied via
``--config``), deep-merges user overrides onto built-in defaults, warns about
unknown keys (catching typos early), resolves the trip timezone (supporting
both IANA zone names via ``zoneinfo`` and fixed UTC offsets), and returns a
strongly typed ``CairnConfig`` dataclass.

Precedence Order (Highest to Lowest)
------------------------------------
1. Command-line flags passed to each script (e.g., ``--day``, ``--output``, ``--basemap``)
2. Values in ``config.yml`` (or ``--config path/to/trip.yml``)
3. Built-in defaults defined in ``DEFAULT_CONFIG`` below

If ``config.yml`` is absent when no explicit ``--config`` path was requested,
``load_config()`` silently falls back to the built-in defaults so every script
remains runnable out of the box.
"""

from __future__ import annotations

import copy
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


# =============================================================================
# Default Configuration Values (Fallback When config.yml or a Key Is Omitted)
# =============================================================================

DEFAULT_CONFIG_PATH = Path("config.yml")

DEFAULT_CONFIG: dict[str, Any] = {
    "trip": {
        "timezone": "America/Phoenix",
        "timezone_fallback_offset_hours": -7,
        "timezone_label": "MST",
        "default_days": ["1"],
    },
    "paths": {
        "gpx_dir": "data/gpx",
        "photos_dir": "data/photos",
        "descriptions_dir": "data/descriptions",
        "waypoints_csv": "data/waypoints.csv",
        "timeline_json": "data/Timeline.json",
        "output_dir": "output",
        "review_subdir": "_review",
        "output_xlsx": "output/gpx_tracks.xlsx",
        "credentials_path": "credentials/client_secret.json",
        "token_path": "credentials/token.json",
        "ors_api_key_path": "credentials/ors_api_key.txt",
        "exiftool_path": None,
    },
    "media": {
        "image_exts": [".jpg", ".jpeg", ".heic", ".heif", ".tif", ".tiff", ".webp", ".png"],
        "video_exts": [".mp4", ".mov", ".m4v"],
    },
    "telemetry": {
        "ele_smooth_window": 5,
        "ele_deadband_ft": 12.0,
        "off_site_threshold_mi": 1.0,
        "moving_min_speed_mph": 0.25,
        "max_moving_gap_sec": 300.0,
        "min_grade_step_ft": 15.0,
        "max_abs_grade_pct": 100.0,
    },
    "story_units": {
        "max_items_per_unit": 24,
        "min_unit_size": 6,
        "large_gap_min_unit_size": 3,
        "large_gap_min": 90.0,
        "large_gap_mi": 5.0,
        "unit_base_cost": 10.5,
        "phase_change_bonus": 6.0,
        "large_gap_bonus": 14.0,
        "manual_splits": {},
    },
    "contact_sheet": {
        "enabled": False,
        "cols": 4,
        "cell_img_w": 560,
        "cell_img_h": 420,
        "jpeg_quality": 88,
    },
    "maps": {
        "output_subdir": "_maps",
        "archive_source_gpx": True,
        "sync_units_from_output": True,
        "basemap": "Esri.TopoHybrid",
        "show_gnis_features": True,
        "contour_source": "3dep_dem",
        "contour_mode": "auto",
        "contour_label_spacing_px": 56,
        "contour_max_labels": 36,
        "contour_color": "#BAE6FD",
        "contour_casing": True,
        "contour_casing_opacity": 0.45,
        "contour_opacity": 0.78,
        "contour_max_density": 0.12,
        "tile_cache_dir": ".cache/map_tiles",
        "include_day_overview": True,
        "include_elevation_profile": True,
        "use_descriptions": True,
        "parse_caption_directions": True,
        "include_gps_status_pins": False,
        "min_unit_span_mi": 0.35,
        "pin_cluster_px": 28,
        "width_px": 1600,
        "height_px": 1200,
        "dpi": 150,
        "jpeg_quality": 90,
        "track_context_color": "#CBD5E1",
        "track_highlight_color": "#FF6B2B",
        "pin_photo_color": "#2563EB",
        "pin_video_color": "#9333EA",
        "wedge_color": "#FACC15",
    },
    "annotated_gpx": {
        "enabled": False,
        "include_full_day_track": True,
        "include_unit_tracks": True,
        "include_unit_waypoints": True,
        "combine_trip_file": False,
    },
    "photo_gpx": {
        "mode": "breadcrumb",
        "profile": "auto",
        "elevation_source": "auto",
        "output_dir": "data/gpx",
        "cache_dir": ".cache/ors_routes",
        "stop_radius_ft": 50.0,
        "min_dwell_sec": 30.0,
        "teleport_speed_mph": 150.0,
        "drive_speed_threshold_mph": 8.0,
        "drive_dist_threshold_mi": 10.0,
        "max_detour_ratio": 3.5,
        "snap_radius_hike_m": 350,
        "snap_radius_drive_m": 500,
        "include_gps_status_photos": False,
        "include_stop_waypoints": False,
        "timeline_max_accuracy_m": 100.0,
        "timeline_include_raw_signals": True,
        "timeline_photo_priority_sec": 120.0,
        "timeline_use_activity_profiles": True,
        "timeline_allow_photo_free_days": False,
        "timeline_clip_to_photos_min": None,
    },
    "google_drive": {
        "default_sheet_title": None,
        "default_drive_folder": None,
    },
    "tagging": {
        "sync_to_review": True,
        "google_photos_warn_chars": 1000,
        "iptc_max_bytes": 2000,
        "instagram_story_max_chars": 2200,
    },
    "alignment": {
        "outlier_threshold_ft": 100.0,
        "gpx_gap_warn_min": 15.0,
        "max_outliers_per_track": 10,
    },
}

# Fixed-offset regex: matches "-7", "+5", "-07:00", "UTC-7", "UTC+05:30"
FIXED_OFFSET_RE = re.compile(r"^(?:UTC)?\s*([+-]?)(\d{1,2})(?::(\d{2}))?$", re.IGNORECASE)

# Year-round fixed-offset IANA zones safe to fall back without tzdata on Windows
KNOWN_NO_DST_OFFSETS: dict[str, float] = {
    "america/phoenix": -7.0,
    "us/arizona": -7.0,
    "utc": 0.0,
    "etc/utc": 0.0,
    "etc/gmt": 0.0,
    "pacific/honolulu": -10.0,
}


# =============================================================================
# Typed Configuration Dataclasses
# =============================================================================

@dataclass(frozen=True)
class TripConfig:
    """Trip-level timezone and default day-selection settings."""

    timezone_name: str
    tz: tzinfo
    tz_label: str
    default_days: list[str] | None


@dataclass(frozen=True)
class PathsConfig:
    """Shared input, output, credential, and ExifTool paths."""

    gpx_dir: Path
    photos_dir: Path
    descriptions_dir: Path
    waypoints_csv: Path
    timeline_json: Path | None
    output_dir: Path
    review_subdir: str
    output_xlsx: Path
    credentials_path: Path
    token_path: Path
    ors_api_key_path: Path | None
    exiftool_path: Path | None


@dataclass(frozen=True)
class MediaConfig:
    """Supported photo and video extensions shared across scripts."""

    image_exts: frozenset[str]
    video_exts: frozenset[str]

    @property
    def all_media_exts(self) -> frozenset[str]:
        """Return the union of supported image and video extensions."""
        return self.image_exts | self.video_exts


@dataclass(frozen=True)
class TelemetryConfig:
    """Shared elevation smoothing, off-site detection, and pace/grade knobs."""

    ele_smooth_window: int
    ele_deadband_ft: float
    off_site_threshold_mi: float
    moving_min_speed_mph: float
    max_moving_gap_sec: float
    min_grade_step_ft: float
    max_abs_grade_pct: float


@dataclass(frozen=True)
class StoryUnitsConfig:
    """Dynamic programming (DP) story-unit partitioning knobs."""

    max_items_per_unit: int
    min_unit_size: int
    large_gap_min_unit_size: int
    large_gap_min: float
    large_gap_mi: float
    unit_base_cost: float
    phase_change_bonus: float
    large_gap_bonus: float
    manual_splits: dict[str, list[str]]


@dataclass(frozen=True)
class ContactSheetConfig:
    """Contact sheet toggle, grid layout, and JPEG encoding parameters."""

    enabled: bool
    cols: int
    cell_img_w: int
    cell_img_h: int
    jpeg_quality: int


@dataclass(frozen=True)
class MapsConfig:
    """Annotated topo map card rendering, clustering, and basemap parameters."""

    output_subdir: str
    archive_source_gpx: bool
    sync_units_from_output: bool
    basemap: str
    show_gnis_features: bool
    contour_source: str
    contour_mode: str
    contour_label_spacing_px: int
    contour_max_labels: int
    contour_color: str
    contour_casing: bool
    contour_casing_opacity: float
    contour_opacity: float
    contour_max_density: float
    tile_cache_dir: Path
    include_day_overview: bool
    include_elevation_profile: bool
    use_descriptions: bool
    parse_caption_directions: bool
    include_gps_status_pins: bool
    min_unit_span_mi: float
    pin_cluster_px: int
    width_px: int
    height_px: int
    dpi: int
    jpeg_quality: int
    track_context_color: str
    track_highlight_color: str
    pin_photo_color: str
    pin_video_color: str
    wedge_color: str


@dataclass(frozen=True)
class AnnotatedGpxConfig:
    """Annotated GPX export controls for onX Backcountry."""

    enabled: bool
    include_full_day_track: bool
    include_unit_tracks: bool
    include_unit_waypoints: bool
    combine_trip_file: bool


@dataclass(frozen=True)
class PhotoGpxConfig:
    """Photo-to-GPX breadcrumb and OpenRouteService routed synthesis knobs."""

    mode: str
    profile: str
    elevation_source: str
    output_dir: Path
    cache_dir: Path
    stop_radius_ft: float
    min_dwell_sec: float
    teleport_speed_mph: float
    drive_speed_threshold_mph: float
    drive_dist_threshold_mi: float
    max_detour_ratio: float
    snap_radius_hike_m: int
    snap_radius_drive_m: int
    include_gps_status_photos: bool
    include_stop_waypoints: bool
    timeline_max_accuracy_m: float
    timeline_include_raw_signals: bool
    timeline_photo_priority_sec: float
    timeline_use_activity_profiles: bool
    timeline_allow_photo_free_days: bool
    timeline_clip_to_photos_min: float | None


@dataclass(frozen=True)
class GoogleDriveConfig:
    """Default Google Sheet title and Drive folder settings."""

    default_sheet_title: str | None
    default_drive_folder: str | None


@dataclass(frozen=True)
class TaggingConfig:
    """Metadata length thresholds and ``_review/`` sync controls."""

    sync_to_review: bool
    google_photos_warn_chars: int
    iptc_max_bytes: int
    instagram_story_max_chars: int


@dataclass(frozen=True)
class AlignmentConfig:
    """Pre-flight alignment diagnostic thresholds."""

    outlier_threshold_ft: float
    gpx_gap_warn_min: float
    max_outliers_per_track: int


@dataclass(frozen=True)
class CairnConfig:
    """Complete, validated ``cairn-log`` configuration object."""

    source_path: Path | None
    trip: TripConfig
    paths: PathsConfig
    media: MediaConfig
    telemetry: TelemetryConfig
    story_units: StoryUnitsConfig
    contact_sheet: ContactSheetConfig
    maps: MapsConfig
    annotated_gpx: AnnotatedGpxConfig
    photo_gpx: PhotoGpxConfig
    google_drive: GoogleDriveConfig
    tagging: TaggingConfig
    alignment: AlignmentConfig


# =============================================================================
# Timezone & Helper Functions
# =============================================================================

def format_utc_offset(dt_or_delta: datetime | timedelta | None) -> str:
    """Format a UTC offset (from a ``datetime`` or ``timedelta``) as ``±HH:MM``."""
    delta = dt_or_delta.utcoffset() if isinstance(dt_or_delta, datetime) else dt_or_delta
    if delta is None:
        return "+00:00"
    total_minutes = int(round(delta.total_seconds() / 60.0))
    sign = "-" if total_minutes < 0 else "+"
    hours, mins = divmod(abs(total_minutes), 60)
    return f"{sign}{hours:02d}:{mins:02d}"


def resolve_timezone(
    tz_spec: str | int | float,
    fallback_offset_hours: float = -7.0,
    explicit_label: str | None = None,
) -> tuple[str, tzinfo, str]:
    """Resolve an IANA timezone name or fixed UTC offset into ``(name, tzinfo, label)``.

    Handles three input styles cleanly:
      1. Numeric hours (e.g., ``-7``, ``-6.5``)
      2. Fixed-offset strings (e.g., ``"-07:00"``, ``"UTC-7"``, ``"+05:30"``)
      3. IANA timezone names (e.g., ``"America/Phoenix"``, ``"America/Denver"``)

    On Windows machines without ``tzdata`` installed, falls back cleanly for
    fixed-offset zones like ``America/Phoenix`` (UTC-7) and warns before using
    ``fallback_offset_hours`` for DST-observing zones.
    """
    # 1. Numeric UTC offset (e.g., -7)
    if isinstance(tz_spec, (int, float)) and not isinstance(tz_spec, bool):
        delta = timedelta(hours=float(tz_spec))
        tz_obj: tzinfo = timezone(delta)
        off_str = format_utc_offset(delta)
        label = explicit_label or f"UTC{off_str}"
        return f"UTC{off_str}", tz_obj, label

    raw = str(tz_spec).strip()
    if not raw:
        raise ValueError("trip.timezone cannot be empty.")

    # 2. Fixed-offset string (e.g., "-07:00", "UTC-7", "+02:00")
    m = FIXED_OFFSET_RE.match(raw)
    if m:
        sign_ch, hrs_s, mins_s = m.groups()
        sign = -1 if sign_ch == "-" else 1
        hrs = int(hrs_s)
        mins = int(mins_s) if mins_s else 0
        if hrs > 23 or mins > 59:
            raise ValueError(f"Invalid UTC offset in trip.timezone: '{raw}'")
        delta = timedelta(minutes=sign * (hrs * 60 + mins))
        tz_obj = timezone(delta)
        off_str = format_utc_offset(delta)
        label = explicit_label or f"UTC{off_str}"
        return raw, tz_obj, label

    # 3. IANA timezone name via stdlib zoneinfo
    try:
        tz_obj = ZoneInfo(raw)
        derived = datetime.now(tz_obj).tzname() or "Local"
        label = explicit_label or (derived if re.fullmatch(r"[A-Za-z0-9_+-]{2,8}", derived) else "Local")
        return raw, tz_obj, label
    except ZoneInfoNotFoundError:
        low = raw.lower()
        if low in KNOWN_NO_DST_OFFSETS:
            delta = timedelta(hours=KNOWN_NO_DST_OFFSETS[low])
            tz_obj = timezone(delta)
            default_lbl = "MST" if low in {"america/phoenix", "us/arizona"} else (
                "UTC" if KNOWN_NO_DST_OFFSETS[low] == 0.0 else f"UTC{format_utc_offset(delta)}"
            )
            return raw, tz_obj, (explicit_label or default_lbl)

        delta = timedelta(hours=float(fallback_offset_hours))
        off_str = format_utc_offset(delta)
        print(
            f"[CONFIG WARN] Timezone '{raw}' could not be loaded (Windows requires `pip install tzdata` "
            f"for IANA zones). Falling back to fixed UTC{off_str}.",
            file=sys.stderr,
        )
        return raw, timezone(delta), (explicit_label or f"UTC{off_str}")


FREEFORM_DICT_KEYS: frozenset[str] = frozenset({"story_units.manual_splits"})


def _deep_merge_config(
    defaults: dict[str, Any],
    overrides: dict[str, Any],
    prefix: str = "",
) -> dict[str, Any]:
    """Recursively merge ``overrides`` onto a copy of ``defaults``, warning on unknown keys."""
    merged = copy.deepcopy(defaults)
    for key, val in overrides.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if key not in merged:
            print(f"[CONFIG WARN] Unknown configuration key ignored: '{full_key}'", file=sys.stderr)
            continue
        if full_key in FREEFORM_DICT_KEYS:
            merged[key] = copy.deepcopy(val) if isinstance(val, dict) else ({} if val is None else val)
        elif isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge_config(merged[key], val, prefix=full_key)
        else:
            merged[key] = val
    return merged


def _normalize_exts(values: Any, field_name: str) -> frozenset[str]:
    """Normalize an iterable of file extensions into lowercased dotted strings."""
    if not isinstance(values, (list, tuple, set, frozenset)) or not values:
        raise ValueError(f"{field_name} must be a non-empty list of file extensions.")
    out = set()
    for item in values:
        s = str(item).strip().lower()
        if not s:
            continue
        out.add(s if s.startswith(".") else f".{s}")
    if not out:
        raise ValueError(f"{field_name} must contain at least one valid extension.")
    return frozenset(out)


def _optional_str(val: Any) -> str | None:
    """Convert an optional config scalar to a stripped string or ``None``."""
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _optional_path(val: Any) -> Path | None:
    """Convert an optional config path string to a ``Path`` or ``None``."""
    s = _optional_str(val)
    return Path(s) if s is not None else None


def _strip_inline_yaml_comment(raw: str) -> str:
    """Strip an unquoted trailing ``# comment`` from a YAML value string."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw[idx - 1].isspace():
                return raw[:idx].rstrip()
    return raw.strip()


def _parse_yaml_scalar(raw: str) -> Any:
    """Parse a YAML scalar value (str, int, float, bool, None, or inline list)."""
    val = _strip_inline_yaml_comment(raw).strip()
    if not val or val.lower() in {"null", "~"}:
        return None
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        inner = val[1:-1]
        if val[0] == '"':
            return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        return inner.replace("''", "'")
    if val == "{}":
        return {}
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(part) for part in inner.split(",") if part.strip()]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", val):
        return float(val)
    return val


def _parse_yaml_fallback(yaml_text: str) -> dict[str, Any]:
    """Pure-Python fallback parser for cairn-log's section-based ``config.yml``.

    Supports nested mappings, block lists, inline lists, empty ``{}`` dicts,
    comments, quoted strings, booleans, ints, floats, and ``null`` so
    ``config.py`` works cleanly even before ``pip install PyYAML``.
    """
    lines: list[tuple[int, str]] = []
    for raw_line in yaml_text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        lines.append((indent, raw_line.strip()))

    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for idx, (indent, stripped) in enumerate(lines):
        is_list_item = stripped.startswith("- ") or stripped == "-"
        while len(stack) > 1:
            top_indent, top_obj = stack[-1]
            if isinstance(top_obj, list) and is_list_item and indent >= top_indent:
                break
            if indent <= top_indent:
                stack.pop()
            else:
                break

        parent = stack[-1][1]

        if is_list_item:
            if not isinstance(parent, list):
                raise ValueError(f"Unexpected YAML list item without parent key: {stripped}")
            item_raw = stripped[2:] if stripped.startswith("- ") else ""
            parent.append(_parse_yaml_scalar(item_raw))
            continue

        if ":" not in stripped:
            raise ValueError(f"Invalid YAML line in config file: {stripped}")

        key_part, _, val_part = stripped.partition(":")
        raw_key = key_part.strip()
        if len(raw_key) >= 2 and (
            (raw_key[0] == '"' and raw_key[-1] == '"')
            or (raw_key[0] == "'" and raw_key[-1] == "'")
        ):
            key = raw_key[1:-1]
        else:
            key = raw_key

        val_clean = _strip_inline_yaml_comment(val_part).strip()
        if not isinstance(parent, dict):
            raise ValueError(f"YAML key '{key}' cannot appear directly inside a list.")

        if not val_clean:
            if idx + 1 < len(lines):
                next_indent, next_stripped = lines[idx + 1]
                next_is_list = next_stripped.startswith("- ") or next_stripped == "-"
                if next_is_list and next_indent >= indent:
                    new_list: list[Any] = []
                    parent[key] = new_list
                    stack.append((indent, new_list))
                elif next_indent > indent:
                    new_dict: dict[str, Any] = {}
                    parent[key] = new_dict
                    stack.append((indent, new_dict))
                else:
                    parent[key] = None
            else:
                parent[key] = None
        else:
            parent[key] = _parse_yaml_scalar(val_clean)

    return root


def _normalize_manual_splits(raw: Any) -> dict[str, list[str]]:
    """Validate and normalize ``story_units.manual_splits`` into ``{day_key: [filenames]}``."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            "story_units.manual_splits must be a mapping of day/date -> list of unit-start filenames."
        )
    out: dict[str, list[str]] = {}
    for k, v in raw.items():
        day_key = str(k).strip()
        if not day_key or v is None:
            continue
        if not isinstance(v, (list, tuple)):
            raise ValueError(
                f"story_units.manual_splits['{day_key}'] must be a list of unit-start filenames."
            )
        out[day_key] = [Path(str(fn).strip()).name for fn in v if str(fn).strip()]
    return out


# =============================================================================
# Public Loader Entry Point
# =============================================================================

def load_config(config_path: Path | str | None = None) -> CairnConfig:
    """Load, merge, and validate ``cairn-log`` settings from ``config.yml``.

    Args:
        config_path: Optional path to a YAML configuration file. When ``None``,
            looks for ``config.yml`` in the current working directory (and next
            to ``config.py``), falling back cleanly to built-in defaults if no
            file exists. If an explicit path is supplied and missing, raises
            ``FileNotFoundError``.

    Returns:
        Validated ``CairnConfig`` dataclass.
    """
    resolved_path: Path | None = None
    if config_path is not None:
        candidate = Path(config_path)
        if not candidate.is_file():
            raise FileNotFoundError(f"Configuration file not found: {candidate.resolve()}")
        resolved_path = candidate
    else:
        for cand in (DEFAULT_CONFIG_PATH, Path(__file__).resolve().parent / DEFAULT_CONFIG_PATH.name):
            if cand.is_file():
                resolved_path = cand
                break

    raw_overrides: dict[str, Any] = {}
    if resolved_path is not None:
        raw_text = resolved_path.read_text(encoding="utf-8-sig")
        loaded = yaml.safe_load(raw_text) if YAML_AVAILABLE else _parse_yaml_fallback(raw_text)
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise ValueError(f"{resolved_path}: Root YAML structure must be a mapping (key: value).")
            raw_overrides = loaded

    merged = _deep_merge_config(DEFAULT_CONFIG, raw_overrides)

    # --- Validate & construct typed sections ---
    t_sec = merged["trip"]
    tz_name, tz_obj, tz_label = resolve_timezone(
        t_sec["timezone"],
        fallback_offset_hours=float(t_sec["timezone_fallback_offset_hours"]),
        explicit_label=_optional_str(t_sec.get("timezone_label")),
    )
    raw_days = t_sec.get("default_days")
    if raw_days is None:
        default_days: list[str] | None = None
    elif isinstance(raw_days, (list, tuple)):
        default_days = [str(x).strip() for x in raw_days if str(x).strip()]
    else:
        default_days = [str(raw_days).strip()] if str(raw_days).strip() else None

    trip_cfg = TripConfig(
        timezone_name=tz_name,
        tz=tz_obj,
        tz_label=tz_label,
        default_days=default_days,
    )

    p_sec = merged["paths"]
    paths_cfg = PathsConfig(
        gpx_dir=Path(str(p_sec["gpx_dir"])),
        photos_dir=Path(str(p_sec["photos_dir"])),
        descriptions_dir=Path(str(p_sec["descriptions_dir"])),
        waypoints_csv=Path(str(p_sec["waypoints_csv"])),
        timeline_json=_optional_path(p_sec.get("timeline_json")),
        output_dir=Path(str(p_sec["output_dir"])),
        review_subdir=str(p_sec["review_subdir"] or "").strip(),
        output_xlsx=Path(str(p_sec["output_xlsx"])),
        credentials_path=Path(str(p_sec["credentials_path"])),
        token_path=Path(str(p_sec["token_path"])),
        ors_api_key_path=_optional_path(p_sec.get("ors_api_key_path")),
        exiftool_path=_optional_path(p_sec.get("exiftool_path")),
    )

    m_sec = merged["media"]
    media_cfg = MediaConfig(
        image_exts=_normalize_exts(m_sec["image_exts"], "media.image_exts"),
        video_exts=_normalize_exts(m_sec["video_exts"], "media.video_exts"),
    )

    tel_sec = merged["telemetry"]
    ele_win = int(tel_sec["ele_smooth_window"])
    if ele_win < 1:
        raise ValueError("telemetry.ele_smooth_window must be >= 1.")
    telemetry_cfg = TelemetryConfig(
        ele_smooth_window=ele_win,
        ele_deadband_ft=float(tel_sec["ele_deadband_ft"]),
        off_site_threshold_mi=float(tel_sec["off_site_threshold_mi"]),
        moving_min_speed_mph=float(tel_sec["moving_min_speed_mph"]),
        max_moving_gap_sec=float(tel_sec["max_moving_gap_sec"]),
        min_grade_step_ft=float(tel_sec["min_grade_step_ft"]),
        max_abs_grade_pct=float(tel_sec["max_abs_grade_pct"]),
    )

    u_sec = merged["story_units"]
    max_items = int(u_sec["max_items_per_unit"])
    min_unit = int(u_sec["min_unit_size"])
    lg_min_unit = int(u_sec["large_gap_min_unit_size"])
    if not (1 <= lg_min_unit <= min_unit <= max_items):
        raise ValueError(
            "story_units requires: 1 <= large_gap_min_unit_size <= min_unit_size <= max_items_per_unit."
        )
    units_cfg = StoryUnitsConfig(
        max_items_per_unit=max_items,
        min_unit_size=min_unit,
        large_gap_min_unit_size=lg_min_unit,
        large_gap_min=float(u_sec["large_gap_min"]),
        large_gap_mi=float(u_sec["large_gap_mi"]),
        unit_base_cost=float(u_sec["unit_base_cost"]),
        phase_change_bonus=float(u_sec["phase_change_bonus"]),
        large_gap_bonus=float(u_sec["large_gap_bonus"]),
        manual_splits=_normalize_manual_splits(u_sec.get("manual_splits")),
    )

    cs_sec = merged["contact_sheet"]
    cols = int(cs_sec["cols"])
    jpeg_q = int(cs_sec["jpeg_quality"])
    if cols < 1:
        raise ValueError("contact_sheet.cols must be >= 1.")
    if not (1 <= jpeg_q <= 95):
        raise ValueError("contact_sheet.jpeg_quality must be between 1 and 95.")
    sheet_cfg = ContactSheetConfig(
        enabled=bool(cs_sec["enabled"]),
        cols=cols,
        cell_img_w=int(cs_sec["cell_img_w"]),
        cell_img_h=int(cs_sec["cell_img_h"]),
        jpeg_quality=jpeg_q,
    )

    mp_sec = merged["maps"]
    map_w = int(mp_sec["width_px"])
    map_h = int(mp_sec["height_px"])
    map_dpi = int(mp_sec["dpi"])
    map_q = int(mp_sec["jpeg_quality"])
    min_span = float(mp_sec["min_unit_span_mi"])
    cluster_px = int(mp_sec["pin_cluster_px"])
    contour_source = str(mp_sec["contour_source"]).strip().lower()
    contour_mode = str(mp_sec["contour_mode"]).strip().lower()
    contour_label_spacing_px = int(mp_sec["contour_label_spacing_px"])
    contour_max_labels = int(mp_sec["contour_max_labels"])
    contour_color = str(mp_sec["contour_color"] or "original").strip()
    contour_casing = bool(mp_sec["contour_casing"])
    contour_casing_opacity = float(mp_sec["contour_casing_opacity"])
    contour_opacity = float(mp_sec["contour_opacity"])
    contour_max_density = float(mp_sec["contour_max_density"])
    if map_w < 400 or map_h < 300:
        raise ValueError("maps.width_px must be >= 400 and maps.height_px must be >= 300.")
    if map_dpi < 50:
        raise ValueError("maps.dpi must be >= 50.")
    if not (1 <= map_q <= 95):
        raise ValueError("maps.jpeg_quality must be between 1 and 95.")
    if min_span <= 0:
        raise ValueError("maps.min_unit_span_mi must be > 0.")
    if cluster_px < 0:
        raise ValueError("maps.pin_cluster_px must be >= 0.")
    if contour_source not in {"3dep_dem", "usgs_raster"}:
        raise ValueError("maps.contour_source must be one of: '3dep_dem', 'usgs_raster'.")
    if contour_mode not in {"auto", "index", "full", "off"}:
        raise ValueError("maps.contour_mode must be one of: 'auto', 'index', 'full', 'off'.")
    if contour_label_spacing_px < 20:
        raise ValueError("maps.contour_label_spacing_px must be >= 20.")
    if contour_max_labels < 0:
        raise ValueError("maps.contour_max_labels must be >= 0.")
    if not (0.0 <= contour_casing_opacity <= 1.0):
        raise ValueError("maps.contour_casing_opacity must be between 0.0 and 1.0.")
    if not (0.0 <= contour_opacity <= 1.0):
        raise ValueError("maps.contour_opacity must be between 0.0 and 1.0.")
    if not (0.01 <= contour_max_density <= 1.0):
        raise ValueError("maps.contour_max_density must be between 0.01 and 1.0.")
    maps_cfg = MapsConfig(
        output_subdir=str(mp_sec["output_subdir"] or "").strip(),
        archive_source_gpx=bool(mp_sec["archive_source_gpx"]),
        sync_units_from_output=bool(mp_sec["sync_units_from_output"]),
        basemap=str(mp_sec["basemap"]).strip() or "Esri.TopoHybrid",
        show_gnis_features=bool(mp_sec["show_gnis_features"]),
        contour_source=contour_source,
        contour_mode=contour_mode,
        contour_label_spacing_px=contour_label_spacing_px,
        contour_max_labels=contour_max_labels,
        contour_color=contour_color,
        contour_casing=contour_casing,
        contour_casing_opacity=contour_casing_opacity,
        contour_opacity=contour_opacity,
        contour_max_density=contour_max_density,
        tile_cache_dir=Path(str(mp_sec["tile_cache_dir"])),
        include_day_overview=bool(mp_sec["include_day_overview"]),
        include_elevation_profile=bool(mp_sec["include_elevation_profile"]),
        use_descriptions=bool(mp_sec["use_descriptions"]),
        parse_caption_directions=bool(mp_sec["parse_caption_directions"]),
        include_gps_status_pins=bool(mp_sec["include_gps_status_pins"]),
        min_unit_span_mi=min_span,
        pin_cluster_px=cluster_px,
        width_px=map_w,
        height_px=map_h,
        dpi=map_dpi,
        jpeg_quality=map_q,
        track_context_color=str(mp_sec["track_context_color"]).strip(),
        track_highlight_color=str(mp_sec["track_highlight_color"]).strip(),
        pin_photo_color=str(mp_sec["pin_photo_color"]).strip(),
        pin_video_color=str(mp_sec["pin_video_color"]).strip(),
        wedge_color=str(mp_sec["wedge_color"]).strip(),
    )

    ag_sec = merged["annotated_gpx"]
    annotated_gpx_cfg = AnnotatedGpxConfig(
        enabled=bool(ag_sec["enabled"]),
        include_full_day_track=bool(ag_sec["include_full_day_track"]),
        include_unit_tracks=bool(ag_sec["include_unit_tracks"]),
        include_unit_waypoints=bool(ag_sec["include_unit_waypoints"]),
        combine_trip_file=bool(ag_sec["combine_trip_file"]),
    )

    pg_sec = merged["photo_gpx"]
    pg_mode = str(pg_sec["mode"]).strip().lower()
    pg_profile = str(pg_sec["profile"]).strip().lower()
    pg_ele = str(pg_sec["elevation_source"]).strip().lower()
    pg_stop_r = float(pg_sec["stop_radius_ft"])
    pg_dwell = float(pg_sec["min_dwell_sec"])
    pg_tele = float(pg_sec["teleport_speed_mph"])
    pg_drv_spd = float(pg_sec["drive_speed_threshold_mph"])
    pg_drv_dist = float(pg_sec["drive_dist_threshold_mi"])
    pg_detour = float(pg_sec["max_detour_ratio"])
    pg_snap_h = int(pg_sec["snap_radius_hike_m"])
    pg_snap_d = int(pg_sec["snap_radius_drive_m"])
    pg_tl_acc = float(pg_sec["timeline_max_accuracy_m"])
    pg_tl_prio = float(pg_sec["timeline_photo_priority_sec"])
    raw_clip = pg_sec.get("timeline_clip_to_photos_min")
    pg_tl_clip = float(raw_clip) if raw_clip is not None else None
    if pg_mode not in {"breadcrumb", "routed"}:
        raise ValueError("photo_gpx.mode must be one of: 'breadcrumb', 'routed'.")
    if pg_profile not in {"auto", "hike", "drive"}:
        raise ValueError("photo_gpx.profile must be one of: 'auto', 'hike', 'drive'.")
    if pg_ele not in {"auto", "3dep", "ors", "exif", "none"}:
        raise ValueError("photo_gpx.elevation_source must be one of: 'auto', '3dep', 'ors', 'exif', 'none'.")
    if pg_stop_r < 0.0:
        raise ValueError("photo_gpx.stop_radius_ft must be >= 0.")
    if pg_dwell < 0.0:
        raise ValueError("photo_gpx.min_dwell_sec must be >= 0.")
    if pg_tele <= 0.0:
        raise ValueError("photo_gpx.teleport_speed_mph must be > 0.")
    if pg_drv_spd <= 0.0 or pg_drv_dist <= 0.0:
        raise ValueError("photo_gpx drive thresholds must be > 0.")
    if pg_detour < 1.0:
        raise ValueError("photo_gpx.max_detour_ratio must be >= 1.0.")
    if pg_snap_h < 10 or pg_snap_d < 10:
        raise ValueError("photo_gpx snap radii must be >= 10 meters.")
    if pg_tl_acc <= 0.0:
        raise ValueError("photo_gpx.timeline_max_accuracy_m must be > 0.")
    if pg_tl_prio < 0.0:
        raise ValueError("photo_gpx.timeline_photo_priority_sec must be >= 0.")
    if pg_tl_clip is not None and pg_tl_clip < 0.0:
        raise ValueError("photo_gpx.timeline_clip_to_photos_min must be >= 0 or null.")
    photo_gpx_cfg = PhotoGpxConfig(
        mode=pg_mode,
        profile=pg_profile,
        elevation_source=pg_ele,
        output_dir=Path(str(pg_sec["output_dir"])),
        cache_dir=Path(str(pg_sec["cache_dir"])),
        stop_radius_ft=pg_stop_r,
        min_dwell_sec=pg_dwell,
        teleport_speed_mph=pg_tele,
        drive_speed_threshold_mph=pg_drv_spd,
        drive_dist_threshold_mi=pg_drv_dist,
        max_detour_ratio=pg_detour,
        snap_radius_hike_m=pg_snap_h,
        snap_radius_drive_m=pg_snap_d,
        include_gps_status_photos=bool(pg_sec["include_gps_status_photos"]),
        include_stop_waypoints=bool(pg_sec["include_stop_waypoints"]),
        timeline_max_accuracy_m=pg_tl_acc,
        timeline_include_raw_signals=bool(pg_sec["timeline_include_raw_signals"]),
        timeline_photo_priority_sec=pg_tl_prio,
        timeline_use_activity_profiles=bool(pg_sec["timeline_use_activity_profiles"]),
        timeline_allow_photo_free_days=bool(pg_sec["timeline_allow_photo_free_days"]),
        timeline_clip_to_photos_min=pg_tl_clip,
    )

    gd_sec = merged["google_drive"]
    drive_cfg = GoogleDriveConfig(
        default_sheet_title=_optional_str(gd_sec.get("default_sheet_title")),
        default_drive_folder=_optional_str(gd_sec.get("default_drive_folder")),
    )

    tag_sec = merged["tagging"]
    tagging_cfg = TaggingConfig(
        sync_to_review=bool(tag_sec["sync_to_review"]),
        google_photos_warn_chars=int(tag_sec["google_photos_warn_chars"]),
        iptc_max_bytes=int(tag_sec["iptc_max_bytes"]),
        instagram_story_max_chars=int(tag_sec["instagram_story_max_chars"]),
    )

    aln_sec = merged["alignment"]
    alignment_cfg = AlignmentConfig(
        outlier_threshold_ft=float(aln_sec["outlier_threshold_ft"]),
        gpx_gap_warn_min=float(aln_sec["gpx_gap_warn_min"]),
        max_outliers_per_track=int(aln_sec["max_outliers_per_track"]),
    )

    return CairnConfig(
        source_path=resolved_path,
        trip=trip_cfg,
        paths=paths_cfg,
        media=media_cfg,
        telemetry=telemetry_cfg,
        story_units=units_cfg,
        contact_sheet=sheet_cfg,
        maps=maps_cfg,
        annotated_gpx=annotated_gpx_cfg,
        photo_gpx=photo_gpx_cfg,
        google_drive=drive_cfg,
        tagging=tagging_cfg,
        alignment=alignment_cfg,
    )
