r"""
cairn-log :: Central Configuration Loader, Multi-Trip Resolver & Snapshot Writer
================================================================================

Layers configuration cleanly in order of precedence (highest to lowest):

1. Command-line flags passed to each ``cairn`` subcommand
2. Per-trip overrides in ``<trip_root>/trip.yml`` (when a trip workspace is active)
3. Global tool defaults in root ``config.yml`` (or an explicit ``--config`` path)
4. Built-in defaults in ``DEFAULT_CONFIG`` below

Multi-Trip Workspace Resolution
-------------------------------
``--trip <target>`` accepts **either**:
  - A trip slug inside ``paths.trips_dir`` (e.g., ``--trip 2026-11-21_chiricahua``), OR
  - Any direct filesystem or NAS path (e.g., ``--trip Z:\Archives\2026-11-21_chiricahua``).

When ``--trip`` is omitted:
  - If ``trips/`` contains **exactly one** trip directory, it is auto-selected.
  - If ``trips/`` contains **multiple** trip directories, raises a helpful error
    listing available slugs.
  - If ``trips/`` is absent or empty, falls back cleanly to legacy ``data/`` + ``output/``.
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

from cairn_log import __version__
from cairn_log.core.yaml_io import dump_yaml_text, load_yaml_file


DEFAULT_CONFIG_PATH = Path("config.yml")

DEFAULT_CONFIG: dict[str, Any] = {
    "trip": {
        "timezone": "America/Phoenix",
        "timezone_fallback_offset_hours": -7,
        "timezone_label": "MST",
        "default_days": ["1"],
    },
    "paths": {
        "trips_dir": "trips",
        "shared_timeline_json": "shared/Timeline.json",
        "shared_timezone_windows": "shared/timezone_windows.yml",
        "shared_athlete_profile": "shared/athlete_profile.yml",
        "shared_food_catalog": "shared/food_catalog.yml",
        "shared_weather_dir": "shared",
        "shared_biometrics_dir": "shared",
        "telemetry_db": "shared/telemetry.sqlite",
        "gpx_dir": "data/gpx",
        "photos_dir": "data/photos",
        "descriptions_dir": "data/descriptions",
        "waypoints_csv": "data/waypoints.csv",
        "field_notes": "data/field_notes.md",
        "fuel_log": "data/fuel_log.yml",
        "weather_dir": "data/weather",
        "biometrics_dir": "data/biometrics",
        "timeline_json": None,
        "output_dir": "output",
        "review_subdir": "_review",
        "bundles_subdir": "_bundles",
        "journal_subdir": "_journal",
        "output_xlsx": "output/gpx_tracks.xlsx",
        "credentials_path": "credentials/client_secret.json",
        "token_path": "credentials/token.json",
        "ors_api_key_path": "credentials/ors_api_key.txt",
        "exiftool_path": None,
    },
    "media": {
        "image_exts": [".jpg", ".jpeg", ".heic", ".heif", ".tif", ".tiff", ".webp", ".png"],
        "video_exts": [".mp4", ".mov", ".m4v"],
        "exclude_files": [],
    },
    "gpx": {
        "source_priority": [
            "garmin_fenix",
            "onx",
            "gps_logger",
            "timeline",
            "routed",
            "breadcrumb",
            "recorded",
        ],
        "splice_gaps": True,
        "gap_splice_min": 5.0,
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
        "archive_source_gpx": False,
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
        "output_dir": None,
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
        "sync_to_review": False,
        "tag_overview_maps": False,
        "google_photos_warn_chars": 1000,
        "iptc_max_bytes": 2000,
        "instagram_story_max_chars": 2200,
    },
    "alignment": {
        "outlier_threshold_ft": 100.0,
        "gpx_gap_warn_min": 15.0,
        "max_outliers_per_track": 10,
    },
    "telemetry_db": {
        "journal_mode": "WAL",
        "archive_slice_format": "csv",
    },
    "weather": {
        "enabled": True,
        "export_timezone": "America/Chicago",
        "export_timezone_fallback_offset_hours": -6,
        "sensors": [
            {"id": "a", "name": "Thermo-Hygrometer", "file": "thermo_hygro_a.csv"},
            {"id": "b", "name": "H5074_BA7B", "file": "thermo_hygro_b.csv"},
        ],
        "calibration": {
            "auto_detect": True,
            "window": None,
            "search_days": 14,
            "indoor_temp_range_f": [62.0, 80.0],
            "max_hourly_drift_f": 0.5,
        },
        "windows": {
            "deep_sleep": ["00:00", "05:30"],
            "overnight": ["20:00", "07:00"],
        },
        "classification": {
            "tent_delta_ah_g_m3": 0.45,
            "tent_min_fraction": 0.70,
            "near_gear_delta_t_f": 1.0,
            "daytime_spike_delta_f": 8.0,
            "camp_pulse_jump_f": 5.0,
            "camp_pulse_window_min": 10,
        },
        "manifest_injection": True,
        "summary_injection": True,
        "excel_summary": True,
        "excel_hourly": False,
        "nights": {},
    },
    "biometrics": {
        "enabled": True,
        "source_priority": [
            "garmin_fenix9",
            "fitbit",
            "samsung_SM-S938U_healthconnect",
            "samsung_SM-S908U",
            "samsung_SM-N960U",
            "ifit",
            "omron_connect",
            "libreview_cgm",
        ],
        "google_fit": {
            "include_historical_hr": True,
            "include_historical_sleep": True,
            "drop_zero_step_intervals": True,
        },
        "libreview": {
            "home_timezone": "America/Chicago",
            "home_timezone_fallback_offset_hours": -6.0,
            "include_scans": True,
            "source_id": "libreview_cgm",
            "use_timeline_tz": True,
            "timezone_windows": [],
        },
        "analysis": {
            "active_window_min": 2.0,
            "active_min_cadence_spm": 15.0,
            "vehicle_min_speed_mph": 8.0,
            "vehicle_max_steps_per_mile": 400.0,
            "roughness_window_min": 3.0,
            "archive_buffer_days": 1,
            "pack_weight_lbs": None,
        },
        "manifest_injection": True,
        "summary_injection": True,
        "excel_summary": True,
        "excel_hourly": False,
    },
    "energy": {
        "enabled": True,
        "default_terrain_factor": 1.20,
        "standing_cost_w_per_kg": 0.21,
        "sleep_bmr_multiplier": 0.95,
        "camp_rest_bmr_multiplier": 1.05,
        "vehicle_bmr_multiplier": 1.10,
        "include_tef": True,
        "tef_fraction": 0.10,
        "default_sleep_window": ["21:30", "06:00"],
        "default_drink_l_per_hr_trail": 0.45,
        "default_drink_l_per_hr_camp": 0.15,
        "grade_clamp_pct": [-40.0, 45.0],
        "max_walk_speed_mps": 2.2,
        "manifest_injection": True,
        "summary_injection": True,
        "excel_summary": True,
        "excel_hourly": False,
    },
    "journal": {
        "media_mode": "web",
        "thumb_max_px": 480,
        "thumb_webp_quality": 80,
        "full_max_px": 1920,
        "full_webp_quality": 84,
        "map_webp_quality": 86,
        "transcode_video": False,
        "video_warn_mb": 25.0,
        "video_hard_warn_mb": 100.0,
        "default_basemap": "Esri.Hybrid",
        "show_gps_status_default": True,
        "include_weather": True,
        "include_notes": False,
        "include_private_notes": False,
        "include_biometrics": False,
        "include_energy": False,
        "base_url": None,
        "og_image": None,
    },
}

FIXED_OFFSET_RE = re.compile(r"^(?:UTC)?\s*([+-]?)(\d{1,2})(?::(\d{2}))?$", re.IGNORECASE)

KNOWN_NO_DST_OFFSETS: dict[str, float] = {
    "america/phoenix": -7.0,
    "us/arizona": -7.0,
    "utc": 0.0,
    "etc/utc": 0.0,
    "etc/gmt": 0.0,
    "pacific/honolulu": -10.0,
}

FREEFORM_DICT_KEYS: frozenset[str] = frozenset({"story_units.manual_splits", "weather.nights"})
ADDITIVE_EXCLUDE_KEYS: frozenset[str] = frozenset({"media.exclude_files"})


@dataclass(frozen=True)
class TripConfig:
    """Trip-level timezone and default day-selection settings."""

    timezone_name: str
    tz: tzinfo
    tz_label: str
    default_days: list[str] | None
    timezone_fallback_offset_hours: float = -7.0


@dataclass(frozen=True)
class PathsConfig:
    """Shared and trip-scoped input, output, credential, and ExifTool paths."""

    trips_dir: Path
    shared_timeline_json: Path | None
    shared_timezone_windows: Path
    shared_athlete_profile: Path
    shared_food_catalog: Path
    shared_weather_dir: Path
    shared_biometrics_dir: Path
    telemetry_db: Path
    gpx_dir: Path
    photos_dir: Path
    descriptions_dir: Path
    waypoints_csv: Path
    field_notes: Path
    fuel_log: Path
    weather_dir: Path
    biometrics_dir: Path
    timeline_json: Path | None
    output_dir: Path
    review_subdir: str
    bundles_subdir: str
    journal_subdir: str
    output_xlsx: Path
    credentials_path: Path
    token_path: Path
    ors_api_key_path: Path | None
    exiftool_path: Path | None


@dataclass(frozen=True)
class MediaConfig:
    """Supported photo/video extensions and per-trip excluded filename patterns."""

    image_exts: frozenset[str]
    video_exts: frozenset[str]
    exclude_files: tuple[str, ...] = ()

    @property
    def all_media_exts(self) -> frozenset[str]:
        """Return the union of supported image and video extensions."""
        return self.image_exts | self.video_exts


@dataclass(frozen=True)
class GpxConfig:
    """Multi-source GPX track priority and gap-splicing settings."""

    source_priority: tuple[str, ...] = (
        "garmin_fenix",
        "onx",
        "gps_logger",
        "timeline",
        "routed",
        "breadcrumb",
        "recorded",
    )
    splice_gaps: bool = True
    gap_splice_min: float = 5.0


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
    """Dynamic programming (DP) and manual story-unit partitioning knobs."""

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
    """Photo-to-GPX breadcrumb, Google Timeline, and OpenRouteService routed knobs."""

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
    """Metadata length thresholds, overview-map tagging, and optional ``_review/`` copy controls."""

    sync_to_review: bool
    tag_overview_maps: bool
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
class TelemetryDbConfig:
    """Unified SQLite telemetry database pragmas and archive-slice settings."""

    journal_mode: str = "WAL"
    archive_slice_format: str = "csv"


@dataclass(frozen=True)
class WeatherSensorConfig:
    """Configuration for one thermo-hygrometer CSV sensor."""

    id: str
    name: str
    file: str


@dataclass(frozen=True)
class WeatherNightOverride:
    """Optional per-night shelter label or placement override from ``trip.yml``."""

    shelter: str | None = None
    placement_override: str | None = None
    camp_name: str | None = None


@dataclass(frozen=True)
class WeatherConfig:
    """Thermo-hygrometer CSV ingestion, calibration, psychrometrics, and pipeline hooks."""

    enabled: bool
    export_timezone: str
    export_timezone_fallback_offset_hours: float
    export_tz: tzinfo
    sensors: tuple[WeatherSensorConfig, ...]
    calibration_auto_detect: bool
    calibration_window: tuple[str, str] | None
    calibration_search_days: int
    calibration_indoor_temp_range_f: tuple[float, float]
    calibration_max_hourly_drift_f: float
    deep_sleep_window: tuple[str, str]
    overnight_window: tuple[str, str]
    tent_delta_ah_g_m3: float
    tent_min_fraction: float
    near_gear_delta_t_f: float
    daytime_spike_delta_f: float
    camp_pulse_jump_f: float
    camp_pulse_window_min: int
    manifest_injection: bool
    summary_injection: bool
    excel_summary: bool
    excel_hourly: bool
    nights: dict[str, WeatherNightOverride]


@dataclass(frozen=True)
class LibreViewTimezoneWindowConfig:
    """Wall-clock travel window overriding ``biometrics.libreview.home_timezone``."""

    start: str
    end: str
    timezone_name: str
    tz: tzinfo
    fallback_offset_hours: float = -7.0


@dataclass(frozen=True)
class BiometricsConfig:
    """Fenix-9-shaped biometrics ingestion, priority resolution, trail analysis, and pipeline hooks."""

    enabled: bool
    source_priority: tuple[str, ...]
    google_fit_include_hr: bool
    google_fit_include_sleep: bool
    google_fit_drop_zero_steps: bool
    libreview_home_timezone: str
    libreview_home_timezone_fallback_offset_hours: float
    libreview_home_tz: tzinfo
    libreview_include_scans: bool
    libreview_source_id: str
    libreview_use_timeline_tz: bool
    libreview_timezone_windows: tuple[LibreViewTimezoneWindowConfig, ...]
    active_window_min: float
    active_min_cadence_spm: float
    vehicle_min_speed_mph: float
    vehicle_max_steps_per_mile: float
    roughness_window_min: float
    archive_buffer_days: int
    pack_weight_lbs: float | None
    manifest_injection: bool
    summary_injection: bool
    excel_summary: bool
    excel_hourly: bool


@dataclass(frozen=True)
class EnergyConfig:
    """Looney LCDA metabolic burn, pack-weight, TEF, and downstream integration settings."""

    enabled: bool
    default_terrain_factor: float
    standing_cost_w_per_kg: float
    sleep_bmr_multiplier: float
    camp_rest_bmr_multiplier: float
    vehicle_bmr_multiplier: float
    include_tef: bool
    tef_fraction: float
    default_sleep_window: tuple[str, str]
    default_drink_l_per_hr_trail: float
    default_drink_l_per_hr_camp: float
    grade_clamp_pct: tuple[float, float]
    max_walk_speed_mps: float
    manifest_injection: bool
    summary_injection: bool
    excel_summary: bool
    excel_hourly: bool


@dataclass(frozen=True)
class JournalConfig:
    """Interactive static HTML & Leaflet 2D trip journal settings."""

    media_mode: str
    thumb_max_px: int
    thumb_webp_quality: int
    full_max_px: int
    full_webp_quality: int
    map_webp_quality: int
    transcode_video: bool
    video_warn_mb: float
    video_hard_warn_mb: float
    default_basemap: str
    show_gps_status_default: bool
    include_weather: bool
    include_notes: bool
    include_private_notes: bool
    include_biometrics: bool
    include_energy: bool
    base_url: str | None = None
    og_image: str | None = None


@dataclass(frozen=True)
class CairnConfig:
    """Complete, validated ``cairn-log`` configuration object."""

    source_path: Path | None
    trip_root: Path | None
    trip_config_path: Path | None
    trip_auto_selected: bool
    trip: TripConfig
    paths: PathsConfig
    media: MediaConfig
    gpx: GpxConfig
    telemetry: TelemetryConfig
    story_units: StoryUnitsConfig
    contact_sheet: ContactSheetConfig
    maps: MapsConfig
    annotated_gpx: AnnotatedGpxConfig
    photo_gpx: PhotoGpxConfig
    google_drive: GoogleDriveConfig
    tagging: TaggingConfig
    alignment: AlignmentConfig
    telemetry_db: TelemetryDbConfig
    weather: WeatherConfig
    biometrics: BiometricsConfig
    energy: EnergyConfig
    journal: JournalConfig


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
    """Resolve an IANA timezone name or fixed UTC offset into ``(name, tzinfo, label)``."""
    if isinstance(tz_spec, (int, float)) and not isinstance(tz_spec, bool):
        delta = timedelta(hours=float(tz_spec))
        tz_obj: tzinfo = timezone(delta)
        off_str = format_utc_offset(delta)
        label = explicit_label or f"UTC{off_str}"
        return f"UTC{off_str}", tz_obj, label

    raw = str(tz_spec).strip()
    if not raw:
        raise ValueError("trip.timezone cannot be empty.")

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
        elif full_key in ADDITIVE_EXCLUDE_KEYS:
            base_list = list(_normalize_exclude_files(merged.get(key)))
            extra_list = list(_normalize_exclude_files(val))
            seen_low = {s.lower() for s in base_list}
            for item in extra_list:
                if item.lower() not in seen_low:
                    base_list.append(item)
                    seen_low.add(item.lower())
            merged[key] = base_list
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


def _normalize_exclude_files(raw: Any) -> tuple[str, ...]:
    """Normalize ``media.exclude_files`` (flat list or date-grouped mapping) into a deduplicated tuple."""
    if raw is None:
        return ()

    items: list[str] = []
    if isinstance(raw, str):
        s = raw.strip()
        if s:
            items.append(s)
    elif isinstance(raw, (list, tuple, set, frozenset)):
        for x in raw:
            if x is None:
                continue
            s = str(x).strip()
            if s:
                items.append(s)
    elif isinstance(raw, dict):
        for group_key, group_val in raw.items():
            if group_val is None:
                continue
            if isinstance(group_val, str):
                s = group_val.strip()
                if s:
                    items.append(s)
            elif isinstance(group_val, (list, tuple, set, frozenset)):
                for x in group_val:
                    if x is None:
                        continue
                    s = str(x).strip()
                    if s:
                        items.append(s)
            else:
                raise ValueError(
                    f"media.exclude_files['{group_key}'] must be a filename/pattern string or list."
                )
    else:
        raise ValueError(
            "media.exclude_files must be a list of filenames/glob patterns or a date-grouped mapping."
        )

    out: list[str] = []
    seen_low: set[str] = set()
    for pat in items:
        low = pat.lower()
        if low not in seen_low:
            seen_low.add(low)
            out.append(pat)
    return tuple(out)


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


def list_trip_dirs(trips_dir: Path) -> list[Path]:
    """Return sorted non-hidden trip directories inside ``trips_dir``."""
    if not trips_dir.is_dir():
        return []
    return sorted(
        p for p in trips_dir.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def resolve_trip_workspace(
    trip_spec: str | Path | None,
    trips_dir: Path,
    allow_auto_select: bool = True,
) -> tuple[Path | None, bool]:
    """Resolve ``--trip`` (slug under ``trips/`` OR full/NAS path) or auto-select a sole trip."""
    if trip_spec is not None:
        spec_str = str(trip_spec).strip()
        if not spec_str:
            return None, False

        direct = Path(spec_str).expanduser()
        if direct.is_dir():
            return direct, False

        under_trips = trips_dir / spec_str
        if under_trips.is_dir():
            return under_trips, False

        avail = [p.name for p in list_trip_dirs(trips_dir)]
        avail_hint = f"\nAvailable trips in '{trips_dir}': {', '.join(avail)}" if avail else (
            f"\nNo trips found in '{trips_dir}'. Create one with: python cairn.py init {spec_str}"
        )
        raise FileNotFoundError(
            f"Trip workspace not found: '{spec_str}' "
            f"(checked direct path '{direct}' and '{under_trips}').{avail_hint}"
        )

    if not allow_auto_select:
        return None, False

    trip_dirs = list_trip_dirs(trips_dir)
    if len(trip_dirs) == 1:
        return trip_dirs[0], True
    if len(trip_dirs) > 1:
        names = ", ".join(p.name for p in trip_dirs)
        raise ValueError(
            f"Multiple trip workspaces found in '{trips_dir}': {names}\n"
            "Specify which trip to target with --trip <slug> (or --trip <full/path>)."
        )
    return None, False


def _find_trip_config_file(trip_root: Path) -> Path | None:
    """Locate ``trip.yml``, ``trip.yaml``, or a legacy ``config.yml`` inside ``trip_root``."""
    for name in ("trip.yml", "trip.yaml", "config.yml"):
        cand = trip_root / name
        if cand.is_file():
            return cand
    return None


def _resolve_trip_relative_path(raw_val: Any, trip_root: Path, default_path: Path) -> Path:
    """Resolve an optional path from ``trip.yml`` relative to ``trip_root``."""
    s = _optional_str(raw_val)
    if s is None:
        return default_path
    p = Path(s).expanduser()
    return p if p.is_absolute() else (trip_root / p)


def _discover_trip_photos_source(trip_root: Path) -> Path:
    """Locate ``sources.yml``/``sources.yaml`` or ``photos/`` inside ``trip_root``."""
    for name in ("sources.yml", "sources.yaml"):
        cand = trip_root / name
        if cand.is_file():
            return cand
    photos_sub = trip_root / "photos"
    if photos_sub.is_dir():
        return photos_sub
    return trip_root / "sources.yml"


def _resolve_effective_timeline_path(
    explicit_timeline: Path | None,
    trip_root: Path | None,
    shared_timeline: Path | None,
) -> Path | None:
    """Resolve active Google Timeline JSON path across trip, shared, and legacy locations."""
    if explicit_timeline is not None:
        return explicit_timeline
    if trip_root is not None:
        local_tl = trip_root / "Timeline.json"
        if local_tl.is_file():
            return local_tl
    if shared_timeline is not None and shared_timeline.is_file():
        return shared_timeline
    legacy_tl = Path("data/Timeline.json")
    if legacy_tl.is_file():
        return legacy_tl
    return shared_timeline


def config_to_serializable_dict(cfg: CairnConfig) -> dict[str, Any]:
    """Convert a resolved ``CairnConfig`` into a clean, secret-free YAML-ready dictionary."""
    def _p(path_val: Path | None) -> str | None:
        """Serialize an optional ``Path`` into a POSIX-normalized string."""
        return path_val.as_posix() if path_val is not None else None

    return {
        "cairn_log_version": __version__,
        "resolved_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trip_root": _p(cfg.trip_root),
        "trip": {
            "timezone": cfg.trip.timezone_name,
            "timezone_fallback_offset_hours": cfg.trip.timezone_fallback_offset_hours,
            "timezone_label": cfg.trip.tz_label,
            "default_days": list(cfg.trip.default_days) if cfg.trip.default_days is not None else None,
        },
        "paths": {
            "trips_dir": _p(cfg.paths.trips_dir),
            "shared_timeline_json": _p(cfg.paths.shared_timeline_json),
            "shared_timezone_windows": _p(cfg.paths.shared_timezone_windows),
            "shared_athlete_profile": _p(cfg.paths.shared_athlete_profile),
            "shared_food_catalog": _p(cfg.paths.shared_food_catalog),
            "shared_weather_dir": _p(cfg.paths.shared_weather_dir),
            "shared_biometrics_dir": _p(cfg.paths.shared_biometrics_dir),
            "telemetry_db": _p(cfg.paths.telemetry_db),
            "gpx_dir": _p(cfg.paths.gpx_dir),
            "photos_dir": _p(cfg.paths.photos_dir),
            "descriptions_dir": _p(cfg.paths.descriptions_dir),
            "waypoints_csv": _p(cfg.paths.waypoints_csv),
            "field_notes": _p(cfg.paths.field_notes),
            "fuel_log": _p(cfg.paths.fuel_log),
            "weather_dir": _p(cfg.paths.weather_dir),
            "biometrics_dir": _p(cfg.paths.biometrics_dir),
            "timeline_json": _p(cfg.paths.timeline_json),
            "output_dir": _p(cfg.paths.output_dir),
            "review_subdir": cfg.paths.review_subdir,
            "bundles_subdir": cfg.paths.bundles_subdir,
            "journal_subdir": cfg.paths.journal_subdir,
            "output_xlsx": _p(cfg.paths.output_xlsx),
            "credentials_path": _p(cfg.paths.credentials_path),
            "token_path": _p(cfg.paths.token_path),
            "ors_api_key_path": _p(cfg.paths.ors_api_key_path),
            "exiftool_path": _p(cfg.paths.exiftool_path),
        },
        "media": {
            "image_exts": sorted(cfg.media.image_exts),
            "video_exts": sorted(cfg.media.video_exts),
            "exclude_files": list(cfg.media.exclude_files),
        },
        "gpx": {
            "source_priority": list(cfg.gpx.source_priority),
            "splice_gaps": cfg.gpx.splice_gaps,
            "gap_splice_min": cfg.gpx.gap_splice_min,
        },
        "telemetry": {
            "ele_smooth_window": cfg.telemetry.ele_smooth_window,
            "ele_deadband_ft": cfg.telemetry.ele_deadband_ft,
            "off_site_threshold_mi": cfg.telemetry.off_site_threshold_mi,
            "moving_min_speed_mph": cfg.telemetry.moving_min_speed_mph,
            "max_moving_gap_sec": cfg.telemetry.max_moving_gap_sec,
            "min_grade_step_ft": cfg.telemetry.min_grade_step_ft,
            "max_abs_grade_pct": cfg.telemetry.max_abs_grade_pct,
        },
        "story_units": {
            "max_items_per_unit": cfg.story_units.max_items_per_unit,
            "min_unit_size": cfg.story_units.min_unit_size,
            "large_gap_min_unit_size": cfg.story_units.large_gap_min_unit_size,
            "large_gap_min": cfg.story_units.large_gap_min,
            "large_gap_mi": cfg.story_units.large_gap_mi,
            "unit_base_cost": cfg.story_units.unit_base_cost,
            "phase_change_bonus": cfg.story_units.phase_change_bonus,
            "large_gap_bonus": cfg.story_units.large_gap_bonus,
            "manual_splits": {k: list(v) for k, v in cfg.story_units.manual_splits.items()},
        },
        "contact_sheet": {
            "enabled": cfg.contact_sheet.enabled,
            "cols": cfg.contact_sheet.cols,
            "cell_img_w": cfg.contact_sheet.cell_img_w,
            "cell_img_h": cfg.contact_sheet.cell_img_h,
            "jpeg_quality": cfg.contact_sheet.jpeg_quality,
        },
        "maps": {
            "output_subdir": cfg.maps.output_subdir,
            "archive_source_gpx": cfg.maps.archive_source_gpx,
            "sync_units_from_output": cfg.maps.sync_units_from_output,
            "basemap": cfg.maps.basemap,
            "show_gnis_features": cfg.maps.show_gnis_features,
            "contour_source": cfg.maps.contour_source,
            "contour_mode": cfg.maps.contour_mode,
            "contour_label_spacing_px": cfg.maps.contour_label_spacing_px,
            "contour_max_labels": cfg.maps.contour_max_labels,
            "contour_color": cfg.maps.contour_color,
            "contour_casing": cfg.maps.contour_casing,
            "contour_casing_opacity": cfg.maps.contour_casing_opacity,
            "contour_opacity": cfg.maps.contour_opacity,
            "contour_max_density": cfg.maps.contour_max_density,
            "tile_cache_dir": _p(cfg.maps.tile_cache_dir),
            "include_day_overview": cfg.maps.include_day_overview,
            "include_elevation_profile": cfg.maps.include_elevation_profile,
            "use_descriptions": cfg.maps.use_descriptions,
            "parse_caption_directions": cfg.maps.parse_caption_directions,
            "include_gps_status_pins": cfg.maps.include_gps_status_pins,
            "min_unit_span_mi": cfg.maps.min_unit_span_mi,
            "pin_cluster_px": cfg.maps.pin_cluster_px,
            "width_px": cfg.maps.width_px,
            "height_px": cfg.maps.height_px,
            "dpi": cfg.maps.dpi,
            "jpeg_quality": cfg.maps.jpeg_quality,
            "track_context_color": cfg.maps.track_context_color,
            "track_highlight_color": cfg.maps.track_highlight_color,
            "pin_photo_color": cfg.maps.pin_photo_color,
            "pin_video_color": cfg.maps.pin_video_color,
            "wedge_color": cfg.maps.wedge_color,
        },
        "annotated_gpx": {
            "enabled": cfg.annotated_gpx.enabled,
            "include_full_day_track": cfg.annotated_gpx.include_full_day_track,
            "include_unit_tracks": cfg.annotated_gpx.include_unit_tracks,
            "include_unit_waypoints": cfg.annotated_gpx.include_unit_waypoints,
            "combine_trip_file": cfg.annotated_gpx.combine_trip_file,
        },
        "photo_gpx": {
            "mode": cfg.photo_gpx.mode,
            "profile": cfg.photo_gpx.profile,
            "elevation_source": cfg.photo_gpx.elevation_source,
            "output_dir": _p(cfg.photo_gpx.output_dir),
            "cache_dir": _p(cfg.photo_gpx.cache_dir),
            "stop_radius_ft": cfg.photo_gpx.stop_radius_ft,
            "min_dwell_sec": cfg.photo_gpx.min_dwell_sec,
            "teleport_speed_mph": cfg.photo_gpx.teleport_speed_mph,
            "drive_speed_threshold_mph": cfg.photo_gpx.drive_speed_threshold_mph,
            "drive_dist_threshold_mi": cfg.photo_gpx.drive_dist_threshold_mi,
            "max_detour_ratio": cfg.photo_gpx.max_detour_ratio,
            "snap_radius_hike_m": cfg.photo_gpx.snap_radius_hike_m,
            "snap_radius_drive_m": cfg.photo_gpx.snap_radius_drive_m,
            "include_gps_status_photos": cfg.photo_gpx.include_gps_status_photos,
            "include_stop_waypoints": cfg.photo_gpx.include_stop_waypoints,
            "timeline_max_accuracy_m": cfg.photo_gpx.timeline_max_accuracy_m,
            "timeline_include_raw_signals": cfg.photo_gpx.timeline_include_raw_signals,
            "timeline_photo_priority_sec": cfg.photo_gpx.timeline_photo_priority_sec,
            "timeline_use_activity_profiles": cfg.photo_gpx.timeline_use_activity_profiles,
            "timeline_allow_photo_free_days": cfg.photo_gpx.timeline_allow_photo_free_days,
            "timeline_clip_to_photos_min": cfg.photo_gpx.timeline_clip_to_photos_min,
        },
        "google_drive": {
            "default_sheet_title": cfg.google_drive.default_sheet_title,
            "default_drive_folder": cfg.google_drive.default_drive_folder,
        },
        "tagging": {
            "sync_to_review": cfg.tagging.sync_to_review,
            "tag_overview_maps": cfg.tagging.tag_overview_maps,
            "google_photos_warn_chars": cfg.tagging.google_photos_warn_chars,
            "iptc_max_bytes": cfg.tagging.iptc_max_bytes,
            "instagram_story_max_chars": cfg.tagging.instagram_story_max_chars,
        },
        "alignment": {
            "outlier_threshold_ft": cfg.alignment.outlier_threshold_ft,
            "gpx_gap_warn_min": cfg.alignment.gpx_gap_warn_min,
            "max_outliers_per_track": cfg.alignment.max_outliers_per_track,
        },
        "telemetry_db": {
            "journal_mode": cfg.telemetry_db.journal_mode,
            "archive_slice_format": cfg.telemetry_db.archive_slice_format,
        },
        "weather": {
            "enabled": cfg.weather.enabled,
            "export_timezone": cfg.weather.export_timezone,
            "export_timezone_fallback_offset_hours": cfg.weather.export_timezone_fallback_offset_hours,
            "sensors": [
                {"id": s.id, "name": s.name, "file": s.file}
                for s in cfg.weather.sensors
            ],
            "calibration": {
                "auto_detect": cfg.weather.calibration_auto_detect,
                "window": list(cfg.weather.calibration_window) if cfg.weather.calibration_window else None,
                "search_days": cfg.weather.calibration_search_days,
                "indoor_temp_range_f": list(cfg.weather.calibration_indoor_temp_range_f),
                "max_hourly_drift_f": cfg.weather.calibration_max_hourly_drift_f,
            },
            "windows": {
                "deep_sleep": list(cfg.weather.deep_sleep_window),
                "overnight": list(cfg.weather.overnight_window),
            },
            "classification": {
                "tent_delta_ah_g_m3": cfg.weather.tent_delta_ah_g_m3,
                "tent_min_fraction": cfg.weather.tent_min_fraction,
                "near_gear_delta_t_f": cfg.weather.near_gear_delta_t_f,
                "daytime_spike_delta_f": cfg.weather.daytime_spike_delta_f,
                "camp_pulse_jump_f": cfg.weather.camp_pulse_jump_f,
                "camp_pulse_window_min": cfg.weather.camp_pulse_window_min,
            },
            "manifest_injection": cfg.weather.manifest_injection,
            "summary_injection": cfg.weather.summary_injection,
            "excel_summary": cfg.weather.excel_summary,
            "excel_hourly": cfg.weather.excel_hourly,
            "nights": {
                d_key: {
                    k: v
                    for k, v in (
                        ("shelter", ov.shelter),
                        ("placement_override", ov.placement_override),
                        ("camp_name", ov.camp_name),
                    )
                    if v is not None
                }
                for d_key, ov in sorted(cfg.weather.nights.items())
            },
        },
        "biometrics": {
            "enabled": cfg.biometrics.enabled,
            "source_priority": list(cfg.biometrics.source_priority),
            "google_fit": {
                "include_historical_hr": cfg.biometrics.google_fit_include_hr,
                "include_historical_sleep": cfg.biometrics.google_fit_include_sleep,
                "drop_zero_step_intervals": cfg.biometrics.google_fit_drop_zero_steps,
            },
            "libreview": {
                "home_timezone": cfg.biometrics.libreview_home_timezone,
                "home_timezone_fallback_offset_hours": cfg.biometrics.libreview_home_timezone_fallback_offset_hours,
                "include_scans": cfg.biometrics.libreview_include_scans,
                "source_id": cfg.biometrics.libreview_source_id,
                "use_timeline_tz": cfg.biometrics.libreview_use_timeline_tz,
                "timezone_windows": [
                    {"start": w.start, "end": w.end, "timezone": w.timezone_name}
                    for w in cfg.biometrics.libreview_timezone_windows
                ],
            },
            "analysis": {
                "active_window_min": cfg.biometrics.active_window_min,
                "active_min_cadence_spm": cfg.biometrics.active_min_cadence_spm,
                "vehicle_min_speed_mph": cfg.biometrics.vehicle_min_speed_mph,
                "vehicle_max_steps_per_mile": cfg.biometrics.vehicle_max_steps_per_mile,
                "roughness_window_min": cfg.biometrics.roughness_window_min,
                "archive_buffer_days": cfg.biometrics.archive_buffer_days,
                "pack_weight_lbs": cfg.biometrics.pack_weight_lbs,
            },
            "manifest_injection": cfg.biometrics.manifest_injection,
            "summary_injection": cfg.biometrics.summary_injection,
            "excel_summary": cfg.biometrics.excel_summary,
            "excel_hourly": cfg.biometrics.excel_hourly,
        },
        "energy": {
            "enabled": cfg.energy.enabled,
            "default_terrain_factor": cfg.energy.default_terrain_factor,
            "standing_cost_w_per_kg": cfg.energy.standing_cost_w_per_kg,
            "sleep_bmr_multiplier": cfg.energy.sleep_bmr_multiplier,
            "camp_rest_bmr_multiplier": cfg.energy.camp_rest_bmr_multiplier,
            "vehicle_bmr_multiplier": cfg.energy.vehicle_bmr_multiplier,
            "include_tef": cfg.energy.include_tef,
            "tef_fraction": cfg.energy.tef_fraction,
            "default_sleep_window": list(cfg.energy.default_sleep_window),
            "default_drink_l_per_hr_trail": cfg.energy.default_drink_l_per_hr_trail,
            "default_drink_l_per_hr_camp": cfg.energy.default_drink_l_per_hr_camp,
            "grade_clamp_pct": list(cfg.energy.grade_clamp_pct),
            "max_walk_speed_mps": cfg.energy.max_walk_speed_mps,
            "manifest_injection": cfg.energy.manifest_injection,
            "summary_injection": cfg.energy.summary_injection,
            "excel_summary": cfg.energy.excel_summary,
            "excel_hourly": cfg.energy.excel_hourly,
        },
        "journal": {
            "media_mode": cfg.journal.media_mode,
            "thumb_max_px": cfg.journal.thumb_max_px,
            "thumb_webp_quality": cfg.journal.thumb_webp_quality,
            "full_max_px": cfg.journal.full_max_px,
            "full_webp_quality": cfg.journal.full_webp_quality,
            "map_webp_quality": cfg.journal.map_webp_quality,
            "transcode_video": cfg.journal.transcode_video,
            "video_warn_mb": cfg.journal.video_warn_mb,
            "video_hard_warn_mb": cfg.journal.video_hard_warn_mb,
            "default_basemap": cfg.journal.default_basemap,
            "show_gps_status_default": cfg.journal.show_gps_status_default,
            "include_weather": cfg.journal.include_weather,
            "include_notes": cfg.journal.include_notes,
            "include_private_notes": cfg.journal.include_private_notes,
            "include_biometrics": cfg.journal.include_biometrics,
            "include_energy": cfg.journal.include_energy,
            "base_url": cfg.journal.base_url,
            "og_image": cfg.journal.og_image,
        },
    }


def save_resolved_config(cfg: CairnConfig, command_name: str | None = None) -> Path:
    """Save an archival snapshot of the effective configuration to ``<output_dir>/_resolved_config.yml``."""
    out_path = cfg.paths.output_dir / "_resolved_config.yml"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "# =============================================================================",
        "# cairn-log :: Auto-Saved Resolved Configuration Snapshot",
        "# =============================================================================",
        "# Captures the exact effective settings (global config.yml + trip.yml + CLI)",
        "# used to generate outputs in this folder so archived trips on a NAS drive",
        "# remain reproducible years later even if global config.yml defaults evolve.",
        f"# Last updated by command: {command_name or 'cairn'}",
        "# =============================================================================",
        "",
    ]
    yaml_body = dump_yaml_text(config_to_serializable_dict(cfg))
    out_path.write_text("\n".join(header) + yaml_body, encoding="utf-8")
    return out_path



def _parse_trip_config(t_sec: dict[str, Any]) -> TripConfig:
    """Parse and validate the ``trip`` configuration section."""
    fb_offset = float(t_sec["timezone_fallback_offset_hours"])
    tz_name, tz_obj, tz_label = resolve_timezone(
        t_sec["timezone"],
        fallback_offset_hours=fb_offset,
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
        timezone_fallback_offset_hours=fb_offset,
    )
    return trip_cfg


def _parse_paths_config(
    p_sec: dict[str, Any],
    trips_dir: Path,
    trip_root: Path | None,
    trip_overrides: dict[str, Any],
) -> PathsConfig:
    """Parse and resolve global, shared, and trip-scoped filesystem paths."""
    trip_path_overrides = trip_overrides.get("paths") if isinstance(trip_overrides.get("paths"), dict) else {}
    shared_tl_path = _optional_path(p_sec.get("shared_timeline_json"))
    shared_tz_win_path = Path(str(p_sec.get("shared_timezone_windows") or "shared/timezone_windows.yml"))
    shared_athlete_path = Path(str(p_sec.get("shared_athlete_profile") or "shared/athlete_profile.yml"))
    shared_food_cat_path = Path(str(p_sec.get("shared_food_catalog") or "shared/food_catalog.yml"))
    shared_weather_dir = Path(str(p_sec.get("shared_weather_dir") or "shared"))
    shared_biometrics_dir = Path(str(p_sec.get("shared_biometrics_dir") or "shared"))
    telemetry_db_path = Path(str(p_sec.get("telemetry_db") or "shared/telemetry.sqlite"))

    if trip_root is not None:
        gpx_dir = _resolve_trip_relative_path(trip_path_overrides.get("gpx_dir"), trip_root, trip_root / "gpx")
        photos_dir = _resolve_trip_relative_path(
            trip_path_overrides.get("photos_dir"), trip_root, _discover_trip_photos_source(trip_root)
        )
        descriptions_dir = _resolve_trip_relative_path(
            trip_path_overrides.get("descriptions_dir"), trip_root, trip_root / "descriptions"
        )
        waypoints_csv = _resolve_trip_relative_path(
            trip_path_overrides.get("waypoints_csv"), trip_root, trip_root / "waypoints.csv"
        )
        field_notes = _resolve_trip_relative_path(
            trip_path_overrides.get("field_notes"), trip_root, trip_root / "field_notes.md"
        )
        fuel_log = _resolve_trip_relative_path(
            trip_path_overrides.get("fuel_log"), trip_root, trip_root / "fuel_log.yml"
        )
        weather_dir = _resolve_trip_relative_path(
            trip_path_overrides.get("weather_dir"), trip_root, trip_root / "weather"
        )
        biometrics_dir = _resolve_trip_relative_path(
            trip_path_overrides.get("biometrics_dir"), trip_root, trip_root / "biometrics"
        )
        output_dir = _resolve_trip_relative_path(
            trip_path_overrides.get("output_dir"), trip_root, trip_root / "output"
        )
        output_xlsx = _resolve_trip_relative_path(
            trip_path_overrides.get("output_xlsx"), trip_root, output_dir / "gpx_tracks.xlsx"
        )
        explicit_tl = (
            _resolve_trip_relative_path(trip_path_overrides.get("timeline_json"), trip_root, trip_root / "Timeline.json")
            if trip_path_overrides.get("timeline_json") is not None
            else _optional_path(p_sec.get("timeline_json"))
        )
        timeline_json = _resolve_effective_timeline_path(explicit_tl, trip_root, shared_tl_path)
    else:
        gpx_dir = Path(str(p_sec["gpx_dir"]))
        photos_dir = Path(str(p_sec["photos_dir"]))
        descriptions_dir = Path(str(p_sec["descriptions_dir"]))
        waypoints_csv = Path(str(p_sec["waypoints_csv"]))
        field_notes = Path(str(p_sec["field_notes"]))
        fuel_log = Path(str(p_sec.get("fuel_log") or "data/fuel_log.yml"))
        weather_dir = Path(str(p_sec.get("weather_dir") or "data/weather"))
        biometrics_dir = Path(str(p_sec.get("biometrics_dir") or "data/biometrics"))
        output_dir = Path(str(p_sec["output_dir"]))
        output_xlsx = Path(str(p_sec["output_xlsx"]))
        timeline_json = _resolve_effective_timeline_path(
            _optional_path(p_sec.get("timeline_json")), None, shared_tl_path
        )

    paths_cfg = PathsConfig(
        trips_dir=trips_dir,
        shared_timeline_json=shared_tl_path,
        shared_timezone_windows=shared_tz_win_path,
        shared_athlete_profile=shared_athlete_path,
        shared_food_catalog=shared_food_cat_path,
        shared_weather_dir=shared_weather_dir,
        shared_biometrics_dir=shared_biometrics_dir,
        telemetry_db=telemetry_db_path,
        gpx_dir=gpx_dir,
        photos_dir=photos_dir,
        descriptions_dir=descriptions_dir,
        waypoints_csv=waypoints_csv,
        field_notes=field_notes,
        fuel_log=fuel_log,
        weather_dir=weather_dir,
        biometrics_dir=biometrics_dir,
        timeline_json=timeline_json,
        output_dir=output_dir,
        review_subdir=str(p_sec["review_subdir"] or "").strip(),
        bundles_subdir=str(p_sec["bundles_subdir"] or "_bundles").strip(),
        journal_subdir=str(p_sec.get("journal_subdir") or "_journal").strip(),
        output_xlsx=output_xlsx,
        credentials_path=Path(str(p_sec["credentials_path"])),
        token_path=Path(str(p_sec["token_path"])),
        ors_api_key_path=_optional_path(p_sec.get("ors_api_key_path")),
        exiftool_path=_optional_path(p_sec.get("exiftool_path")),
    )
    return paths_cfg


def _parse_media_config(m_sec: dict[str, Any]) -> MediaConfig:
    """Parse supported media extensions and exclusion patterns."""
    media_cfg = MediaConfig(
        image_exts=_normalize_exts(m_sec["image_exts"], "media.image_exts"),
        video_exts=_normalize_exts(m_sec["video_exts"], "media.video_exts"),
        exclude_files=_normalize_exclude_files(m_sec.get("exclude_files")),
    )
    return media_cfg


def _parse_gpx_config(gpx_sec: dict[str, Any]) -> GpxConfig:
    """Parse multi-source GPX priority order and gap-splicing settings."""
    raw_gpx_prio = gpx_sec.get("source_priority") or DEFAULT_CONFIG["gpx"]["source_priority"]
    gpx_prio = tuple(str(x).strip().lower() for x in raw_gpx_prio if str(x).strip()) if isinstance(raw_gpx_prio, list) else ()
    gpx_cfg = GpxConfig(
        source_priority=gpx_prio or tuple(DEFAULT_CONFIG["gpx"]["source_priority"]),
        splice_gaps=bool(gpx_sec.get("splice_gaps", True)),
        gap_splice_min=max(0.5, float(gpx_sec.get("gap_splice_min", 5.0))),
    )
    return gpx_cfg


def _parse_telemetry_config(tel_sec: dict[str, Any]) -> TelemetryConfig:
    """Parse trail elevation smoothing and pace/grade telemetry thresholds."""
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
    return telemetry_cfg


def _parse_story_units_config(u_sec: dict[str, Any]) -> StoryUnitsConfig:
    """Parse dynamic-programming story-unit partitioning and manual splits."""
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
    return units_cfg


def _parse_contact_sheet_config(cs_sec: dict[str, Any]) -> ContactSheetConfig:
    """Parse contact-sheet layout and JPEG quality settings."""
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
    return sheet_cfg


def _parse_maps_config(mp_sec: dict[str, Any]) -> MapsConfig:
    """Parse topo map card basemap, contour, pin, and styling settings."""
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
    return maps_cfg


def _parse_annotated_gpx_config(ag_sec: dict[str, Any]) -> AnnotatedGpxConfig:
    """Parse annotated GPX export options."""
    annotated_gpx_cfg = AnnotatedGpxConfig(
        enabled=bool(ag_sec["enabled"]),
        include_full_day_track=bool(ag_sec["include_full_day_track"]),
        include_unit_tracks=bool(ag_sec["include_unit_tracks"]),
        include_unit_waypoints=bool(ag_sec["include_unit_waypoints"]),
        combine_trip_file=bool(ag_sec["combine_trip_file"]),
    )
    return annotated_gpx_cfg


def _parse_photo_gpx_config(pg_sec: dict[str, Any], gpx_dir: Path) -> PhotoGpxConfig:
    """Parse photo-to-GPX synthesis, ORS routing, and Timeline fusion settings."""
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

    raw_pg_out = _optional_path(pg_sec.get("output_dir"))
    if raw_pg_out is None:
        pg_out_dir = gpx_dir
    elif trip_root is not None and not raw_pg_out.is_absolute():
        pg_out_dir = trip_root / raw_pg_out
    else:
        pg_out_dir = raw_pg_out

    photo_gpx_cfg = PhotoGpxConfig(
        mode=pg_mode,
        profile=pg_profile,
        elevation_source=pg_ele,
        output_dir=pg_out_dir,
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
    return photo_gpx_cfg


def _parse_google_drive_config(gd_sec: dict[str, Any]) -> GoogleDriveConfig:
    """Parse Google Drive/Sheets upload defaults."""
    drive_cfg = GoogleDriveConfig(
        default_sheet_title=_optional_str(gd_sec.get("default_sheet_title")),
        default_drive_folder=_optional_str(gd_sec.get("default_drive_folder")),
    )
    return drive_cfg


def _parse_tagging_config(tag_sec: dict[str, Any]) -> TaggingConfig:
    """Parse ExifTool media-tagging limits and overview-map options."""
    tagging_cfg = TaggingConfig(
        sync_to_review=bool(tag_sec["sync_to_review"]),
        tag_overview_maps=bool(tag_sec["tag_overview_maps"]),
        google_photos_warn_chars=int(tag_sec["google_photos_warn_chars"]),
        iptc_max_bytes=int(tag_sec["iptc_max_bytes"]),
        instagram_story_max_chars=int(tag_sec["instagram_story_max_chars"]),
    )
    return tagging_cfg


def _parse_alignment_config(aln_sec: dict[str, Any]) -> AlignmentConfig:
    """Parse EXIF vs. GPX alignment diagnostic thresholds."""
    alignment_cfg = AlignmentConfig(
        outlier_threshold_ft=float(aln_sec["outlier_threshold_ft"]),
        gpx_gap_warn_min=float(aln_sec["gpx_gap_warn_min"]),
        max_outliers_per_track=int(aln_sec["max_outliers_per_track"]),
    )
    return alignment_cfg


def _parse_telemetry_db_config(tdb_sec: dict[str, Any]) -> TelemetryDbConfig:
    """Parse unified SQLite telemetry database journal and slice settings."""
    tdb_jmode = str(tdb_sec.get("journal_mode") or "WAL").strip().upper()
    if tdb_jmode not in {"WAL", "DELETE"}:
        raise ValueError(f"telemetry_db.journal_mode must be WAL or DELETE (got {tdb_jmode!r}).")
    tdb_slice_fmt = str(tdb_sec.get("archive_slice_format") or "csv").strip().lower()
    if tdb_slice_fmt not in {"csv"}:
        raise ValueError(f"telemetry_db.archive_slice_format must be 'csv' (got {tdb_slice_fmt!r}).")
    telemetry_db_cfg = TelemetryDbConfig(
        journal_mode=tdb_jmode,
        archive_slice_format=tdb_slice_fmt,
    )
    return telemetry_db_cfg


def _parse_weather_config(w_sec: dict[str, Any]) -> WeatherConfig:
    """Parse thermo-hygrometer weather sensors, calibration, and classification settings."""
    w_exp_fb = float(w_sec.get("export_timezone_fallback_offset_hours", -6.0))
    w_exp_name, w_exp_tz, _ = resolve_timezone(
        w_sec.get("export_timezone", "America/Chicago"),
        fallback_offset_hours=w_exp_fb,
    )

    raw_sensors = w_sec.get("sensors") or []
    sensors_list: list[WeatherSensorConfig] = []
    if isinstance(raw_sensors, list):
        for idx_s, s_item in enumerate(raw_sensors, start=1):
            if not isinstance(s_item, dict):
                continue
            sid = str(s_item.get("id") or f"s{idx_s}").strip().lower()
            sname = str(s_item.get("name") or sid).strip()
            sfile = str(s_item.get("file") or "").strip()
            if sfile:
                sensors_list.append(WeatherSensorConfig(id=sid, name=sname, file=sfile))

    w_cal = w_sec.get("calibration") if isinstance(w_sec.get("calibration"), dict) else {}
    raw_cal_win = w_cal.get("window")
    cal_win: tuple[str, str] | None = None
    if isinstance(raw_cal_win, (list, tuple)) and len(raw_cal_win) == 2:
        cal_win = (str(raw_cal_win[0]).strip(), str(raw_cal_win[1]).strip())

    raw_temp_rng = w_cal.get("indoor_temp_range_f", [62.0, 80.0])
    if isinstance(raw_temp_rng, (list, tuple)) and len(raw_temp_rng) == 2:
        cal_temp_rng = (float(raw_temp_rng[0]), float(raw_temp_rng[1]))
    else:
        cal_temp_rng = (62.0, 80.0)

    w_win = w_sec.get("windows") if isinstance(w_sec.get("windows"), dict) else {}
    raw_ds = w_win.get("deep_sleep", ["00:00", "05:30"])
    ds_win = (str(raw_ds[0]).strip(), str(raw_ds[1]).strip()) if isinstance(raw_ds, (list, tuple)) and len(raw_ds) == 2 else ("00:00", "05:30")
    raw_ov = w_win.get("overnight", ["20:00", "07:00"])
    ov_win = (str(raw_ov[0]).strip(), str(raw_ov[1]).strip()) if isinstance(raw_ov, (list, tuple)) and len(raw_ov) == 2 else ("20:00", "07:00")

    w_cls = w_sec.get("classification") if isinstance(w_sec.get("classification"), dict) else {}

    raw_nights = w_sec.get("nights") if isinstance(w_sec.get("nights"), dict) else {}
    valid_placements = {"a_inside", "b_inside", "open_air", "converged", None}
    nights_map: dict[str, WeatherNightOverride] = {}
    for d_key, n_val in raw_nights.items():
        if not isinstance(n_val, dict):
            continue
        pl_ov = _optional_str(n_val.get("placement_override"))
        if pl_ov is not None:
            pl_ov = pl_ov.lower()
            if pl_ov not in valid_placements:
                raise ValueError(
                    f"weather.nights.{d_key}.placement_override must be one of "
                    f"a_inside, b_inside, open_air, converged (got {pl_ov!r})."
                )
        nights_map[str(d_key).strip()] = WeatherNightOverride(
            shelter=_optional_str(n_val.get("shelter")),
            placement_override=pl_ov,
            camp_name=_optional_str(n_val.get("camp_name")),
        )

    weather_cfg = WeatherConfig(
        enabled=bool(w_sec.get("enabled", True)),
        export_timezone=w_exp_name,
        export_timezone_fallback_offset_hours=w_exp_fb,
        export_tz=w_exp_tz,
        sensors=tuple(sensors_list),
        calibration_auto_detect=bool(w_cal.get("auto_detect", True)),
        calibration_window=cal_win,
        calibration_search_days=max(1, int(w_cal.get("search_days", 14))),
        calibration_indoor_temp_range_f=cal_temp_rng,
        calibration_max_hourly_drift_f=float(w_cal.get("max_hourly_drift_f", 0.5)),
        deep_sleep_window=ds_win,
        overnight_window=ov_win,
        tent_delta_ah_g_m3=float(w_cls.get("tent_delta_ah_g_m3", 0.45)),
        tent_min_fraction=float(w_cls.get("tent_min_fraction", 0.70)),
        near_gear_delta_t_f=float(w_cls.get("near_gear_delta_t_f", 1.0)),
        daytime_spike_delta_f=float(w_cls.get("daytime_spike_delta_f", 8.0)),
        camp_pulse_jump_f=float(w_cls.get("camp_pulse_jump_f", 5.0)),
        camp_pulse_window_min=max(1, int(w_cls.get("camp_pulse_window_min", 10))),
        manifest_injection=bool(w_sec.get("manifest_injection", True)),
        summary_injection=bool(w_sec.get("summary_injection", True)),
        excel_summary=bool(w_sec.get("excel_summary", True)),
        excel_hourly=bool(w_sec.get("excel_hourly", False)),
        nights=nights_map,
    )
    return weather_cfg


def _parse_biometrics_config(b_sec: dict[str, Any]) -> BiometricsConfig:
    """Parse biometrics source priority, Google Fit, LibreView CGM, and trail analysis settings."""
    b_gf = b_sec.get("google_fit") if isinstance(b_sec.get("google_fit"), dict) else {}
    b_lr = b_sec.get("libreview") if isinstance(b_sec.get("libreview"), dict) else {}
    b_an = b_sec.get("analysis") if isinstance(b_sec.get("analysis"), dict) else {}
    raw_prio = b_sec.get("source_priority") or []
    src_prio = tuple(str(x).strip() for x in raw_prio if str(x).strip()) if isinstance(raw_prio, list) else ()
    raw_pack_lbs = b_an.get("pack_weight_lbs")
    pack_lbs = float(raw_pack_lbs) if raw_pack_lbs is not None else None

    lr_home_fb = float(b_lr.get("home_timezone_fallback_offset_hours", -6.0))
    lr_home_name, lr_home_tz, _lr_home_lbl = resolve_timezone(
        b_lr.get("home_timezone", "America/Chicago"),
        fallback_offset_hours=lr_home_fb,
    )
    lr_windows: list[LibreViewTimezoneWindowConfig] = []
    raw_lr_wins = b_lr.get("timezone_windows") or []
    if isinstance(raw_lr_wins, list):
        for w_item in raw_lr_wins:
            if not isinstance(w_item, dict):
                continue
            w_start = str(w_item.get("start") or "").strip()
            w_end = str(w_item.get("end") or "").strip()
            w_tz_raw = w_item.get("timezone")
            if not w_start or not w_end or w_tz_raw is None:
                continue
            w_fb = float(w_item.get("fallback_offset_hours", -7.0))
            w_tz_name, w_tz_obj, _w_lbl = resolve_timezone(w_tz_raw, fallback_offset_hours=w_fb)
            lr_windows.append(
                LibreViewTimezoneWindowConfig(
                    start=w_start,
                    end=w_end,
                    timezone_name=w_tz_name,
                    tz=w_tz_obj,
                    fallback_offset_hours=w_fb,
                )
            )

    biometrics_cfg = BiometricsConfig(
        enabled=bool(b_sec.get("enabled", True)),
        source_priority=src_prio,
        google_fit_include_hr=bool(b_gf.get("include_historical_hr", True)),
        google_fit_include_sleep=bool(b_gf.get("include_historical_sleep", True)),
        google_fit_drop_zero_steps=bool(b_gf.get("drop_zero_step_intervals", True)),
        libreview_home_timezone=lr_home_name,
        libreview_home_timezone_fallback_offset_hours=lr_home_fb,
        libreview_home_tz=lr_home_tz,
        libreview_include_scans=bool(b_lr.get("include_scans", True)),
        libreview_source_id=str(b_lr.get("source_id") or "libreview_cgm").strip() or "libreview_cgm",
        libreview_use_timeline_tz=bool(b_lr.get("use_timeline_tz", True)),
        libreview_timezone_windows=tuple(lr_windows),
        active_window_min=max(0.5, float(b_an.get("active_window_min", 2.0))),
        active_min_cadence_spm=max(1.0, float(b_an.get("active_min_cadence_spm", 15.0))),
        vehicle_min_speed_mph=max(1.0, float(b_an.get("vehicle_min_speed_mph", 8.0))),
        vehicle_max_steps_per_mile=max(0.0, float(b_an.get("vehicle_max_steps_per_mile", 400.0))),
        roughness_window_min=max(0.5, float(b_an.get("roughness_window_min", 3.0))),
        archive_buffer_days=max(0, int(b_an.get("archive_buffer_days", 1))),
        pack_weight_lbs=pack_lbs,
        manifest_injection=bool(b_sec.get("manifest_injection", True)),
        summary_injection=bool(b_sec.get("summary_injection", True)),
        excel_summary=bool(b_sec.get("excel_summary", True)),
        excel_hourly=bool(b_sec.get("excel_hourly", False)),
    )
    return biometrics_cfg


def _parse_energy_config(e_sec: dict[str, Any]) -> EnergyConfig:
    """Parse Looney LCDA metabolic burn, TEF, hydration, and integration settings."""
    raw_sleep = e_sec.get("default_sleep_window")
    if isinstance(raw_sleep, (list, tuple)) and len(raw_sleep) == 2:
        sleep_win = (str(raw_sleep[0]).strip(), str(raw_sleep[1]).strip())
    else:
        sleep_win = ("21:30", "06:00")
    raw_gc = e_sec.get("grade_clamp_pct")
    if isinstance(raw_gc, (list, tuple)) and len(raw_gc) == 2:
        grade_clamp = (float(raw_gc[0]), float(raw_gc[1]))
    else:
        grade_clamp = (-40.0, 45.0)
    return EnergyConfig(
        enabled=bool(e_sec.get("enabled", True)),
        default_terrain_factor=max(0.5, float(e_sec.get("default_terrain_factor", 1.20))),
        standing_cost_w_per_kg=max(0.0, float(e_sec.get("standing_cost_w_per_kg", 0.21))),
        sleep_bmr_multiplier=max(0.5, float(e_sec.get("sleep_bmr_multiplier", 0.95))),
        camp_rest_bmr_multiplier=max(0.5, float(e_sec.get("camp_rest_bmr_multiplier", 1.05))),
        vehicle_bmr_multiplier=max(0.5, float(e_sec.get("vehicle_bmr_multiplier", 1.10))),
        include_tef=bool(e_sec.get("include_tef", True)),
        tef_fraction=max(0.0, min(0.30, float(e_sec.get("tef_fraction", 0.10)))),
        default_sleep_window=sleep_win,
        default_drink_l_per_hr_trail=max(0.0, float(e_sec.get("default_drink_l_per_hr_trail", 0.45))),
        default_drink_l_per_hr_camp=max(0.0, float(e_sec.get("default_drink_l_per_hr_camp", 0.15))),
        grade_clamp_pct=grade_clamp,
        max_walk_speed_mps=max(0.5, float(e_sec.get("max_walk_speed_mps", 2.2))),
        manifest_injection=bool(e_sec.get("manifest_injection", True)),
        summary_injection=bool(e_sec.get("summary_injection", True)),
        excel_summary=bool(e_sec.get("excel_summary", True)),
        excel_hourly=bool(e_sec.get("excel_hourly", False)),
    )


def _normalize_journal_base_url(raw_val: Any) -> str | None:
    """Validate and normalize an optional public ``http(s)://`` base URL for OpenGraph tags."""
    s = _optional_str(raw_val)
    if s is None:
        return None
    if not (s.startswith("https://") or s.startswith("http://")):
        raise ValueError("journal.base_url must start with 'https://' or 'http://'.")
    return s.rstrip("/")


def _parse_journal_config(j_sec: dict[str, Any]) -> JournalConfig:
    """Parse and validate ``journal`` static HTML & WebP exporter settings."""
    media_mode = str(j_sec.get("media_mode") or "web").strip().lower()
    if media_mode not in {"web", "link-local"}:
        raise ValueError("journal.media_mode must be 'web' or 'link-local'.")
    thumb_max_px = int(j_sec.get("thumb_max_px", 480))
    full_max_px = int(j_sec.get("full_max_px", 1920))
    thumb_q = int(j_sec.get("thumb_webp_quality", 80))
    full_q = int(j_sec.get("full_webp_quality", 84))
    map_q = int(j_sec.get("map_webp_quality", 86))
    if thumb_max_px < 120 or full_max_px < 320:
        raise ValueError("journal.thumb_max_px must be >= 120 and journal.full_max_px must be >= 320.")
    for q_name, q_val in (
        ("thumb_webp_quality", thumb_q),
        ("full_webp_quality", full_q),
        ("map_webp_quality", map_q),
    ):
        if not (1 <= q_val <= 100):
            raise ValueError(f"journal.{q_name} must be between 1 and 100.")
    default_basemap = str(j_sec.get("default_basemap") or "Esri.Hybrid").strip()
    valid_basemaps = {"Esri.Hybrid", "USGS.USTopo", "USGS.USImagery", "OpenTopoMap", "Offline.Grid"}
    if default_basemap not in valid_basemaps:
        raise ValueError(f"journal.default_basemap must be one of: {', '.join(sorted(valid_basemaps))}.")
    return JournalConfig(
        media_mode=media_mode,
        thumb_max_px=thumb_max_px,
        thumb_webp_quality=thumb_q,
        full_max_px=full_max_px,
        full_webp_quality=full_q,
        map_webp_quality=map_q,
        transcode_video=bool(j_sec.get("transcode_video", False)),
        video_warn_mb=max(1.0, float(j_sec.get("video_warn_mb", 25.0))),
        video_hard_warn_mb=max(1.0, float(j_sec.get("video_hard_warn_mb", 100.0))),
        default_basemap=default_basemap,
        show_gps_status_default=bool(j_sec.get("show_gps_status_default", True)),
        include_weather=bool(j_sec.get("include_weather", True)),
        include_notes=bool(j_sec.get("include_notes", False)),
        include_private_notes=bool(j_sec.get("include_private_notes", False)),
        include_biometrics=bool(j_sec.get("include_biometrics", False)),
        include_energy=bool(j_sec.get("include_energy", False)),
        base_url=_normalize_journal_base_url(j_sec.get("base_url")),
        og_image=_optional_str(j_sec.get("og_image")),
    )


def load_config(
    config_path: Path | str | None = None,
    trip: str | Path | None = None,
    allow_auto_trip: bool = True,
) -> CairnConfig:
    """Load, layer (global ``config.yml`` + per-trip ``trip.yml``), and validate ``CairnConfig``."""
    resolved_global: Path | None = None
    if config_path is not None:
        candidate = Path(config_path)
        if not candidate.is_file():
            raise FileNotFoundError(f"Configuration file not found: {candidate.resolve()}")
        resolved_global = candidate
    else:
        repo_root_cfg = Path(__file__).resolve().parents[2] / DEFAULT_CONFIG_PATH.name
        for cand in (DEFAULT_CONFIG_PATH, repo_root_cfg):
            if cand.is_file():
                resolved_global = cand
                break

    global_overrides: dict[str, Any] = {}
    if resolved_global is not None:
        loaded = load_yaml_file(resolved_global)
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise ValueError(f"{resolved_global}: Root YAML structure must be a mapping.")
            global_overrides = loaded

    merged = _deep_merge_config(DEFAULT_CONFIG, global_overrides)
    trips_dir = Path(str(merged["paths"]["trips_dir"]))

    effective_auto_trip = allow_auto_trip and (config_path is None)
    trip_root, auto_selected = resolve_trip_workspace(
        trip_spec=trip,
        trips_dir=trips_dir,
        allow_auto_select=effective_auto_trip,
    )

    trip_config_path: Path | None = None
    trip_overrides: dict[str, Any] = {}
    if trip_root is not None:
        trip_config_path = _find_trip_config_file(trip_root)
        if trip_config_path is not None:
            loaded_trip = load_yaml_file(trip_config_path)
            if loaded_trip is not None:
                if not isinstance(loaded_trip, dict):
                    raise ValueError(f"{trip_config_path}: Root YAML structure must be a mapping.")
                trip_overrides = loaded_trip
                merged = _deep_merge_config(merged, trip_overrides)

    trip_cfg = _parse_trip_config(merged["trip"])
    paths_cfg = _parse_paths_config(merged["paths"], trips_dir, trip_root, trip_overrides)
    media_cfg = _parse_media_config(merged["media"])
    gpx_sec = merged.get("gpx") if isinstance(merged.get("gpx"), dict) else {}
    gpx_cfg = _parse_gpx_config(gpx_sec)
    telemetry_cfg = _parse_telemetry_config(merged["telemetry"])
    units_cfg = _parse_story_units_config(merged["story_units"])
    sheet_cfg = _parse_contact_sheet_config(merged["contact_sheet"])
    maps_cfg = _parse_maps_config(merged["maps"])
    annotated_gpx_cfg = _parse_annotated_gpx_config(merged["annotated_gpx"])
    photo_gpx_cfg = _parse_photo_gpx_config(merged["photo_gpx"], paths_cfg.gpx_dir)
    drive_cfg = _parse_google_drive_config(merged["google_drive"])
    tagging_cfg = _parse_tagging_config(merged["tagging"])
    alignment_cfg = _parse_alignment_config(merged["alignment"])
    tdb_sec = merged.get("telemetry_db") if isinstance(merged.get("telemetry_db"), dict) else {}
    telemetry_db_cfg = _parse_telemetry_db_config(tdb_sec)
    weather_cfg = _parse_weather_config(merged["weather"])
    b_sec = merged.get("biometrics") if isinstance(merged.get("biometrics"), dict) else {}
    biometrics_cfg = _parse_biometrics_config(b_sec)
    e_sec = merged.get("energy") if isinstance(merged.get("energy"), dict) else {}
    energy_cfg = _parse_energy_config(e_sec)
    j_sec = merged.get("journal") if isinstance(merged.get("journal"), dict) else {}
    journal_cfg = _parse_journal_config(j_sec)

    return CairnConfig(
        source_path=resolved_global,
        trip_root=trip_root,
        trip_config_path=trip_config_path,
        trip_auto_selected=auto_selected,
        trip=trip_cfg,
        paths=paths_cfg,
        media=media_cfg,
        gpx=gpx_cfg,
        telemetry=telemetry_cfg,
        story_units=units_cfg,
        contact_sheet=sheet_cfg,
        maps=maps_cfg,
        annotated_gpx=annotated_gpx_cfg,
        photo_gpx=photo_gpx_cfg,
        google_drive=drive_cfg,
        tagging=tagging_cfg,
        alignment=alignment_cfg,
        telemetry_db=telemetry_db_cfg,
        weather=weather_cfg,
        biometrics=biometrics_cfg,
        energy=energy_cfg,
        journal=journal_cfg,
    )
