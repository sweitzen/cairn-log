"""
cairn-log :: Declarative Configuration Schema (Layer 1)
=======================================================

Defines the single-source frozen dataclass schema for all 16 configuration
sections. Default dictionaries, type validation, and portable YAML lockfile
serialization are derived directly via ``dataclasses.fields`` introspection.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Sequence

from cairn_log.domain.constants import (
    DEFAULT_IMAGE_EXTS,
    DEFAULT_INSTAGRAM_MAX_CHARS,
    DEFAULT_IPTC_MAX_BYTES,
    DEFAULT_VIDEO_EXTS,
    JOURNAL_BASEMAP_CHOICES,
    STATIC_BASEMAP_CHOICES,
)
from cairn_log.domain.time_windows import format_tz_label, resolve_timezone


@dataclass(frozen=True)
class TripConfig:
    """Temporal and day-selection settings for the active trip."""

    timezone: str = "UTC"
    fallback_utc_offset_hours: float = 0.0
    timezone_label: str | None = None
    default_days: tuple[str, ...] | None = None
    reference_date: str | None = field(default=None, metadata={"internal": True})

    @property
    def tz(self) -> tzinfo:
        """Resolved ``tzinfo`` object for the trip's local timezone."""
        return resolve_timezone(self.timezone, self.fallback_utc_offset_hours)

    def tz_label_for(self, ref_dt: datetime | str | None = None) -> str:
        """Return a DST-aware timezone abbreviation or UTC offset at ``ref_dt`` (or ``reference_date``)."""
        probe = ref_dt if ref_dt is not None else self.reference_date
        return format_tz_label(self.timezone, self.tz, explicit_label=self.timezone_label, ref_dt=probe)

    def tz_label_for_dates(self, dates: Sequence[str]) -> str:
        """Return ``'/'``-joined distinct DST-aware timezone labels across ``dates`` (e.g. ``'MDT/MST'``)."""
        seen: list[str] = []
        for d_str in dates:
            lbl = self.tz_label_for(str(d_str))
            if lbl and lbl not in seen:
                seen.append(lbl)
        return "/".join(seen) if seen else self.tz_label

    @property
    def tz_label(self) -> str:
        """Human-readable timezone abbreviation or UTC offset string for the active trip."""
        return self.tz_label_for()


@dataclass(frozen=True)
class PathsConfig:
    """Resolved workspace, shared-store, and credential file locations."""

    trips_dir: Path = field(default=Path("trips"), metadata={"scope": "repo", "portable": False})
    shared_dir: Path = field(default=Path("shared"), metadata={"scope": "repo", "portable": False})
    gpx_dir: Path = field(default=Path("gpx"), metadata={"scope": "trip", "portable": True})
    photos_dir: Path = field(default=Path("sources.yml"), metadata={"scope": "trip_photos", "portable": True})
    descriptions_dir: Path = field(default=Path("descriptions"), metadata={"scope": "trip", "portable": True})
    field_notes: Path = field(default=Path("field_notes.md"), metadata={"scope": "trip", "portable": True})
    waypoints_csv: Path = field(default=Path("waypoints.csv"), metadata={"scope": "trip", "portable": True})
    weather_dir: Path = field(default=Path("weather"), metadata={"scope": "trip", "portable": True})
    biometrics_dir: Path = field(default=Path("biometrics"), metadata={"scope": "trip", "portable": True})
    energy_dir: Path = field(default=Path("energy"), metadata={"scope": "trip", "portable": True})
    fuel_log: Path = field(default=Path("fuel_log.yml"), metadata={"scope": "trip", "portable": True})
    output_dir: Path = field(default=Path("output"), metadata={"scope": "trip", "portable": True})
    shared_telemetry_db: Path = field(
        default=Path("shared/telemetry.sqlite"), metadata={"scope": "repo", "portable": False}
    )
    shared_timezone_windows: Path = field(
        default=Path("shared/timezone_windows.yml"), metadata={"scope": "repo", "portable": False}
    )
    shared_athlete_profile: Path = field(
        default=Path("shared/athlete_profile.yml"), metadata={"scope": "repo", "portable": False}
    )
    shared_food_catalog: Path = field(
        default=Path("shared/food_catalog.yml"), metadata={"scope": "repo", "portable": False}
    )
    timeline_json: Path | None = field(
        default=Path("shared/Timeline.json"), metadata={"scope": "timeline", "portable": False}
    )
    credentials_path: Path = field(
        default=Path("credentials/credentials.json"), metadata={"scope": "repo", "portable": False}
    )
    token_path: Path = field(
        default=Path("credentials/token.json"), metadata={"scope": "repo", "portable": False}
    )
    ors_api_key_path: Path = field(
        default=Path("credentials/ors_api_key.txt"), metadata={"scope": "repo", "portable": False}
    )
    exiftool_path: Path | None = field(default=None, metadata={"scope": "host_opt", "portable": False})


@dataclass(frozen=True)
class MediaConfig:
    """Supported image/video extensions, GPS Status detection, and non-destructive exclusions."""

    image_exts: tuple[str, ...] = DEFAULT_IMAGE_EXTS
    video_exts: tuple[str, ...] = DEFAULT_VIDEO_EXTS
    gps_status_token: str = "gps status"
    exclude_files: tuple[str, ...] | dict[str, tuple[str, ...]] = ()

    @property
    def all_media_exts(self) -> frozenset[str]:
        """Combined set of lowercase image and video file extensions."""
        return frozenset(ext.lower() for ext in (*self.image_exts, *self.video_exts))


@dataclass(frozen=True)
class TelemetryConfig:
    """GPX track smoothing, moving-speed threshold, and photo-to-GPX outlier tolerance."""

    outlier_threshold_ft: float = field(default=250.0, metadata={"min": 0.0})
    ele_smooth_window: int = field(default=5, metadata={"min": 1})
    moving_speed_min_mph: float = field(default=0.25, metadata={"min": 0.0})


@dataclass(frozen=True)
class GpxConfig:
    """Multi-source GPX priority ranking and gap-splicing controls."""

    source_priority: tuple[str, ...] = (
        "garmin_watch",
        "onx",
        "custom",
        "photo_routed",
        "photo_breadcrumb",
    )
    splice_gaps: bool = True
    min_gap_to_splice_sec: float = field(default=180.0, metadata={"min": 1.0})
    splice_buffer_sec: float = field(default=15.0, metadata={"min": 0.0})


@dataclass(frozen=True)
class WeatherSensorConfig:
    """Single thermo-hygrometer sensor mapping for ZIP ingestion and labeling."""

    id: str = "a"
    file: str = "thermo_hygro_a.csv"
    zip_glob: str = "thermo_hygro_a*.zip"
    label: str = "Sensor A"


def _default_weather_sensors() -> tuple[WeatherSensorConfig, ...]:
    """Return generic dual thermo-hygrometer sensor definitions without hardware serials."""
    return (
        WeatherSensorConfig(
            id="a",
            file="thermo_hygro_a.csv",
            zip_glob="thermo_hygro_a*.zip",
            label="Sensor A",
        ),
        WeatherSensorConfig(
            id="b",
            file="thermo_hygro_b.csv",
            zip_glob="thermo_hygro_b*.zip",
            label="Sensor B",
        ),
    )


@dataclass(frozen=True)
class WeatherConfig:
    """Dual/single thermo-hygrometer psychrometrics, calibration, and tent microclimate thresholds."""

    enabled: bool = True
    export_timezone: str = "UTC"
    fallback_utc_offset_hours: float = 0.0
    include_in_manifest: bool = True
    include_in_excel: bool = True
    include_hourly_sheet: bool = False
    auto_calibrate: bool = True
    calibration_temp_offset_f: float | None = None
    calibration_rh_offset_pct: float | None = None
    solar_divergence_f: float = field(default=4.0, metadata={"min": 0.5})
    tent_rh_excess_pct: float = field(default=6.0, metadata={"min": 0.5})
    tent_ah_excess_gm3: float = field(default=0.35, metadata={"min": 0.05})
    condensation_dew_spread_f: float = field(default=3.5, metadata={"min": 0.1})
    sensors: tuple[WeatherSensorConfig, ...] = field(default_factory=_default_weather_sensors)

    @property
    def export_tz(self) -> tzinfo:
        """Resolved ``tzinfo`` used when ingesting naive sensor CSV exports."""
        return resolve_timezone(self.export_timezone, self.fallback_utc_offset_hours)


@dataclass(frozen=True)
class LibreViewConfig:
    """Abbott FreeStyle LibreView CGM ingestion and naive device-clock settings."""

    enabled: bool = True
    file_glob: str = "*_glucose_*.csv"
    source_id: str = "libreview_cgm"
    home_timezone: str = "UTC"
    fallback_utc_offset_hours: float = 0.0
    timezone_windows: tuple[str, ...] = ()

    @property
    def home_tz(self) -> tzinfo:
        """Resolved ``tzinfo`` for the user's home LibreView device clock."""
        return resolve_timezone(self.home_timezone, self.fallback_utc_offset_hours)


@dataclass(frozen=True)
class BiometricsConfig:
    """Multi-source biometrics resolution, vehicle screening, and glucose range thresholds."""

    enabled: bool = True
    include_in_manifest: bool = True
    include_in_excel: bool = True
    include_hourly_sheet: bool = False
    source_priority: tuple[str, ...] = (
        "garmin_watch",
        "health_connect",
        "fitbit",
        "ifit",
        "omron_connect",
        "libreview_cgm",
    )
    takeout_zip_glob: str = "takeout*.zip"
    garmin_fit_glob: str = "*.fit"
    rest_cadence_max_spm: float = field(default=15.0, metadata={"min": 0.0})
    vehicle_speed_mph: float = field(default=7.5, metadata={"min": 1.0})
    vehicle_max_steps_per_mi: float = field(default=300.0, metadata={"min": 0.0})
    glucose_low_mg_dl: float = field(default=70.0, metadata={"min": 20.0})
    glucose_high_mg_dl: float = field(default=180.0, metadata={"min": 70.0})
    glucose_very_high_mg_dl: float = field(default=250.0, metadata={"min": 100.0})
    libreview: LibreViewConfig = field(default_factory=LibreViewConfig)


@dataclass(frozen=True)
class EnergyConfig:
    """Looney LCDA metabolic model, Keytel heart-rate energy, and pack-weight settings."""

    enabled: bool = True
    include_in_manifest: bool = True
    include_in_excel: bool = True
    include_hourly_sheet: bool = False
    include_tef: bool = True
    tef_fraction: float = field(default=0.10, metadata={"min": 0.0, "max": 0.35})
    default_terrain_factor: float = field(default=1.20, metadata={"min": 0.8, "max": 3.0})
    camp_active_kcal_per_step: float = field(default=0.045, metadata={"min": 0.0})
    min_grade_window_m: float = field(default=25.0, metadata={"min": 1.0})
    grade_clamp_pct: float = field(default=45.0, metadata={"min": 5.0, "max": 80.0})


@dataclass(frozen=True)
class PhotoGpxConfig:
    """Photo-to-GPX track synthesis, Google Timeline fusion, and OpenRouteService settings."""

    mode: str = field(default="breadcrumb", metadata={"choices": ("breadcrumb", "routed")})
    profile: str = field(default="auto", metadata={"choices": ("auto", "hike", "drive")})
    elevation_source: str = field(
        default="auto", metadata={"choices": ("auto", "3dep", "ors", "exif", "none")}
    )
    output_dir: Path = field(default=Path("gpx"), metadata={"scope": "trip", "portable": True})
    cache_dir: Path = field(default=Path(".cache/ors"), metadata={"scope": "repo", "portable": False})
    stop_radius_ft: float = field(default=125.0, metadata={"min": 0.0})
    min_dwell_sec: float = field(default=90.0, metadata={"min": 0.0})
    teleport_speed_mph: float = field(default=85.0, metadata={"min": 0.0})
    drive_speed_threshold_mph: float = field(default=7.5, metadata={"min": 0.5})
    drive_dist_threshold_mi: float = field(default=8.0, metadata={"min": 0.1})
    snap_radius_hike_m: int = field(default=1500, metadata={"min": 50})
    snap_radius_drive_m: int = field(default=3000, metadata={"min": 50})
    max_detour_ratio: float = field(default=3.5, metadata={"min": 1.1})
    include_gps_status_photos: bool = True
    include_stop_waypoints: bool = False
    timeline_max_accuracy_m: float = field(default=100.0, metadata={"min": 5.0})
    timeline_photo_priority_sec: float = field(default=120.0, metadata={"min": 0.0})
    timeline_include_raw_signals: bool = True
    timeline_use_activity_profiles: bool = True
    timeline_allow_photo_free_days: bool = False
    timeline_clip_to_photos_min: float | None = None


@dataclass(frozen=True)
class StoryUnitsConfig:
    """Dynamic-programming story-unit segmentation weights, caps, and manual split anchors."""

    target_min_items: int = field(default=6, metadata={"min": 1})
    target_ideal_low: int = field(default=12, metadata={"min": 1})
    target_ideal_high: int = field(default=24, metadata={"min": 1})
    max_items_per_unit: int = field(default=24, metadata={"min": 1})
    hard_break_minutes: float = field(default=90.0, metadata={"min": 1.0})
    hard_break_miles: float = field(default=5.0, metadata={"min": 0.01})
    hard_break_ele_ft: float = field(default=3000.0, metadata={"min": 10.0})
    burst_merge_seconds: float = field(default=0.0, metadata={"min": 0.0})
    burst_merge_feet: float = field(default=50.0, metadata={"min": 0.0})
    offsite_distance_miles: float = field(default=1.0, metadata={"min": 0.05})
    boundary_reward_scale: float = field(default=1.0, metadata={"min": 0.0})
    w_time: float = field(default=1.4, metadata={"min": 0.0})
    w_dist: float = field(default=4.0, metadata={"min": 0.0})
    w_ele: float = field(default=0.0, metadata={"min": 0.0})
    w_phase: float = field(default=6.0, metadata={"min": 0.0})
    waypoint_match_feet: float = field(default=600.0, metadata={"min": 0.0})
    copy_descriptions_to_review: bool = False
    include_field_notes: bool = True
    include_private_notes: bool = False
    manual_splits: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class ContactSheetConfig:
    """Thumbnail contact-sheet grid layout and JPEG quality settings."""

    columns: int = field(default=5, metadata={"min": 1, "max": 12})
    thumb_width: int = field(default=360, metadata={"min": 80})
    thumb_height: int = field(default=270, metadata={"min": 60})
    label_height: int = field(default=48, metadata={"min": 24})
    header_height: int = field(default=58, metadata={"min": 28})
    padding: int = field(default=12, metadata={"min": 2})
    jpeg_quality: int = field(default=85, metadata={"min": 30, "max": 100})


@dataclass(frozen=True)
class ExcelUploadConfig:
    """Excel workbook generation and optional Google Drive / Sheets upload settings."""

    output_filename: str = "gpx_tracks.xlsx"
    drive_sheet_title: str = "cairn-log GPX Tracks"
    drive_folder_id: str | None = None
    include_waypoints_sheet: bool = True


@dataclass(frozen=True)
class MapsConfig:
    """Annotated topographic map card dimensions, basemap, contours, and pin styling."""

    basemap: str = field(default="usgs_imagery_topo", metadata={"choices": STATIC_BASEMAP_CHOICES})
    show_gnis_features: bool = True
    contour_source: str = field(
        default="3dep_dem", metadata={"choices": ("3dep_dem", "usgs_raster")}
    )
    contour_mode: str = field(
        default="auto", metadata={"choices": ("auto", "index", "full", "off")}
    )
    contour_color: str = "#BAE6FD"
    contour_casing: bool = True
    contour_casing_opacity: float = field(default=0.72, metadata={"min": 0.0, "max": 1.0})
    contour_opacity: float = field(default=0.88, metadata={"min": 0.0, "max": 1.0})
    contour_max_density: float = field(default=0.22, metadata={"min": 0.01, "max": 1.0})
    contour_labels: bool = True
    contour_max_labels: int = field(default=12, metadata={"min": 0, "max": 60})
    tile_cache_dir: Path = field(
        default=Path(".cache/tiles"), metadata={"scope": "repo", "portable": False}
    )
    output_subdir: str = "_maps"
    archive_source_gpx: bool = False
    width_px: int = field(default=1600, metadata={"min": 400})
    height_px: int = field(default=1100, metadata={"min": 300})
    dpi: int = field(default=150, metadata={"min": 72})
    jpeg_quality: int = field(default=90, metadata={"min": 30, "max": 100})
    min_unit_span_mi: float = field(default=0.18, metadata={"min": 0.02})
    pin_cluster_px: int = field(default=26, metadata={"min": 0})
    include_day_overview: bool = True
    include_elevation_profile: bool = True
    include_gps_status_pins: bool = False
    use_descriptions: bool = True
    sync_units_from_output: bool = True
    parse_caption_directions: bool = True
    track_highlight_color: str = "#FF6B2B"
    track_context_color: str = "#94A3B8"
    pin_photo_color: str = "#2563EB"
    pin_video_color: str = "#9333EA"
    wedge_color: str = "#FACC15"


@dataclass(frozen=True)
class AnnotatedGpxConfig:
    """onX Backcountry annotated GPX 1.1 export settings."""

    enabled: bool = False
    combine_trip_file: bool = False
    track_color: str = "orange"
    start_waypoint_color: str = "green"
    photo_waypoint_color: str = "blue"
    camp_waypoint_color: str = "yellow"


@dataclass(frozen=True)
class JournalConfig:
    """Interactive static HTML trip journal bundle, WebP media, and privacy settings."""

    output_subdir: str = "_journal"
    base_url: str | None = None
    og_image: str | None = None
    media_mode: str = field(default="web", metadata={"choices": ("web", "link-local")})
    default_basemap: str = field(default="Esri.Hybrid", metadata={"choices": JOURNAL_BASEMAP_CHOICES})
    thumb_max_px: int = field(default=480, metadata={"min": 120})
    full_max_px: int = field(default=1920, metadata={"min": 320})
    webp_quality: int = field(default=84, metadata={"min": 30, "max": 100})
    track_max_points_per_day: int = field(default=900, metadata={"min": 50})
    show_gps_status_default: bool = True
    include_weather: bool = True
    include_biometrics: bool = False
    include_energy: bool = False
    include_field_notes: bool = False
    include_private_notes: bool = False


@dataclass(frozen=True)
class TaggingConfig:
    """ExifTool XMP/IPTC/EXIF/QuickTime metadata writing and length limits."""

    iptc_max_bytes: int = field(default=DEFAULT_IPTC_MAX_BYTES, metadata={"min": 64})
    instagram_max_chars: int = field(default=DEFAULT_INSTAGRAM_MAX_CHARS, metadata={"min": 100})
    write_title: bool = True
    write_tags: bool = True
    tag_overview_maps: bool = True
    verify_after_write: bool = False


@dataclass(frozen=True)
class CairnConfig:
    """Immutable top-level configuration resolved across project, user, and trip layers."""

    trip: TripConfig = field(default_factory=TripConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    gpx: GpxConfig = field(default_factory=GpxConfig)
    weather: WeatherConfig = field(default_factory=WeatherConfig)
    biometrics: BiometricsConfig = field(default_factory=BiometricsConfig)
    energy: EnergyConfig = field(default_factory=EnergyConfig)
    photo_gpx: PhotoGpxConfig = field(default_factory=PhotoGpxConfig)
    story_units: StoryUnitsConfig = field(default_factory=StoryUnitsConfig)
    contact_sheets: ContactSheetConfig = field(default_factory=ContactSheetConfig)
    excel_upload: ExcelUploadConfig = field(default_factory=ExcelUploadConfig)
    maps: MapsConfig = field(default_factory=MapsConfig)
    annotated_gpx: AnnotatedGpxConfig = field(default_factory=AnnotatedGpxConfig)
    journal: JournalConfig = field(default_factory=JournalConfig)
    tagging: TaggingConfig = field(default_factory=TaggingConfig)
    repo_root: Path = field(default=Path("."), metadata={"internal": True})
    source_path: Path | None = field(default=None, metadata={"internal": True})
    user_config_path: Path | None = field(default=None, metadata={"internal": True})
    trip_root: Path | None = field(default=None, metadata={"internal": True})
    trip_slug: str | None = field(default=None, metadata={"internal": True})
    trip_config_path: Path | None = field(default=None, metadata={"internal": True})

    def with_paths(self, **path_overrides: Any) -> CairnConfig:
        """Return a copy of ``self`` with non-``None`` ``PathsConfig`` fields overridden."""
        active = {k: v for k, v in path_overrides.items() if v is not None}
        if not active:
            return self
        return replace(self, paths=replace(self.paths, **active))


def serialize_dataclass_to_dict(
    obj: Any,
    *,
    portable_only: bool = False,
    trip_root: Path | None = None,
) -> dict[str, Any]:
    """Convert a frozen config dataclass hierarchy into a YAML-ready Python dict."""
    out: dict[str, Any] = {}
    for fld in fields(obj):
        if fld.metadata.get("internal"):
            continue
        if portable_only and fld.metadata.get("portable") is False:
            continue
        yaml_key = fld.metadata.get("yaml_key", fld.name)
        val = getattr(obj, fld.name)
        out[yaml_key] = _serialize_value(val, portable_only=portable_only, trip_root=trip_root)
    return out


def _serialize_value(val: Any, *, portable_only: bool, trip_root: Path | None) -> Any:
    """Recursively convert ``Path``, tuple, and dataclass values to plain YAML types."""
    if is_dataclass(val):
        return serialize_dataclass_to_dict(val, portable_only=portable_only, trip_root=trip_root)
    if isinstance(val, Path):
        if portable_only and trip_root is not None:
            try:
                return val.resolve().relative_to(trip_root.resolve()).as_posix()
            except ValueError:
                return val.name
        return val.as_posix()
    if isinstance(val, tuple):
        return [_serialize_value(item, portable_only=portable_only, trip_root=trip_root) for item in val]
    if isinstance(val, dict):
        return {
            str(k): _serialize_value(v, portable_only=portable_only, trip_root=trip_root)
            for k, v in val.items()
        }
    return val


DEFAULT_CONFIG: dict[str, Any] = serialize_dataclass_to_dict(CairnConfig())


def build_shared_starter_templates() -> dict[str, str]:
    """Return canonical starter YAML templates for ``shared/*.yml`` aligned with ``examples/*.example.yml``."""
    return {
        "user.yml": (
            "# Workstation & personal overrides (gitignored; sits between config.yml and trip.lock.yml / trip.yml)\n"
            "trip:\n"
            '  timezone: "UTC"\n'
            "  fallback_utc_offset_hours: 0.0\n\n"
            "paths:\n"
            "  exiftool_path: null\n"
            '  credentials_path: "credentials/credentials.json"\n'
            '  token_path: "credentials/token.json"\n'
            '  ors_api_key_path: "credentials/ors_api_key.txt"\n\n'
            "weather:\n"
            '  export_timezone: "UTC"\n'
            "  fallback_utc_offset_hours: 0.0\n\n"
            "biometrics:\n"
            "  source_priority:\n"
            '    - "garmin_watch"\n'
            '    - "health_connect"\n'
            '    - "fitbit"\n'
            '    - "ifit"\n'
            '    - "omron_connect"\n'
            '    - "libreview_cgm"\n'
            "  libreview:\n"
            '    home_timezone: "UTC"\n'
            "    fallback_utc_offset_hours: 0.0\n"
        ),
        "athlete_profile.yml": (
            "# Personal athlete baseline for metabolic modeling (gitignored)\n"
            "body_weight_lb: 170.0\n"
            "height_in: 70.0\n"
            "age: 35\n"
            'sex: "male"\n'
            "rmr_kcal_day: null\n"
            "vo2_max: null\n"
        ),
        "food_catalog.yml": (
            "# Reusable backcountry ration catalog (gitignored)\n"
            "items:\n"
            "  trail_meal_pouch:\n"
            '    label: "Freeze-Dried Trail Meal Pouch"\n'
            "    gross_g: 163.0\n"
            "    net_g: 145.0\n"
            "    kcal: 650\n"
            "    carbs_g: 82.0\n"
            "    fat_g: 22.0\n"
            "    protein_g: 28.0\n"
            "    sodium_mg: 580.0\n"
            "    caffeine_mg: 0.0\n"
            "    water_mix_ml: 350.0\n\n"
            "  energy_bar:\n"
            '    label: "Oat & Nut Energy Bar"\n'
            "    gross_g: 71.0\n"
            "    net_g: 68.0\n"
            "    kcal: 260\n"
            "    carbs_g: 42.0\n"
            "    fat_g: 8.0\n"
            "    protein_g: 10.0\n"
            "    sodium_mg: 190.0\n"
            "    caffeine_mg: 0.0\n"
            "    water_mix_ml: 0.0\n\n"
            "  electrolyte_mix:\n"
            '    label: "Electrolyte Carb Drink Mix"\n'
            "    gross_g: 34.0\n"
            "    net_g: 32.0\n"
            "    kcal: 120\n"
            "    carbs_g: 30.0\n"
            "    fat_g: 0.0\n"
            "    protein_g: 0.0\n"
            "    sodium_mg: 380.0\n"
            "    caffeine_mg: 35.0\n"
            "    water_mix_ml: 500.0\n"
        ),
        "timezone_windows.yml": (
            "# Travel timezone windows for naive-local sensor exports such as LibreView CGM (gitignored)\n"
            "timezone_windows: []\n"
        ),
    }
