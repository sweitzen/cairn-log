"""
cairn-log :: Layer 1 Configuration Package
==========================================

Re-exports the frozen ``CairnConfig`` schema dataclasses, ``DEFAULT_CONFIG``,
``load_config``, CLI path normalizers, starter templates, and portable lockfile
serializers.
"""

from __future__ import annotations

from cairn_log.config.loader import (
    DEFAULT_CONFIG_PATH,
    REPO_ROOT,
    build_portable_lock_payload,
    deep_merge_dicts,
    discover_trips_in_dir,
    load_config,
    resolve_cli_path,
    resolve_trip_workspace,
    save_resolved_config,
    save_trip_lock,
)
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
    build_shared_starter_templates,
    serialize_dataclass_to_dict,
)

__all__ = [
    "AnnotatedGpxConfig",
    "BiometricsConfig",
    "CairnConfig",
    "ContactSheetConfig",
    "DEFAULT_CONFIG",
    "DEFAULT_CONFIG_PATH",
    "EnergyConfig",
    "ExcelUploadConfig",
    "GpxConfig",
    "JournalConfig",
    "LibreViewConfig",
    "MapsConfig",
    "MediaConfig",
    "PathsConfig",
    "PhotoGpxConfig",
    "REPO_ROOT",
    "StoryUnitsConfig",
    "TaggingConfig",
    "TelemetryConfig",
    "TripConfig",
    "WeatherConfig",
    "WeatherSensorConfig",
    "build_portable_lock_payload",
    "build_shared_starter_templates",
    "deep_merge_dicts",
    "discover_trips_in_dir",
    "load_config",
    "resolve_cli_path",
    "resolve_trip_workspace",
    "save_resolved_config",
    "save_trip_lock",
    "serialize_dataclass_to_dict",
]
