"""
cairn-log :: Layer 2 External I/O & Binary Service Clients
==========================================================

Network clients, tile/DEM/GNIS cache managers, OpenRouteService v2 routing,
Google Drive OAuth workbook uploading, and cross-platform ExifTool batch
execution. Uses PEP 562 lazy attribute loading so lightweight binary/REST
helpers never trigger eager ``Pillow`` or ``numpy`` imports.
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BASEMAP_PRESETS": ("cairn_log.services.tiles", "BASEMAP_PRESETS"),
    "BasemapPreset": ("cairn_log.services.tiles", "BasemapPreset"),
    "OrsRateLimiter": ("cairn_log.services.ors_routing", "OrsRateLimiter"),
    "PhotoStop": ("cairn_log.services.ors_routing", "PhotoStop"),
    "RoutedLeg": ("cairn_log.services.ors_routing", "RoutedLeg"),
    "TileLayerDef": ("cairn_log.services.tiles", "TileLayerDef"),
    "TrackPointRec": ("cairn_log.services.ors_routing", "TrackPointRec"),
    "bilinear_sample_dem_m": ("cairn_log.services.dem", "bilinear_sample_dem_m"),
    "build_exiftool_record": ("cairn_log.services.exiftool", "build_exiftool_record"),
    "classify_leg_profile": ("cairn_log.services.ors_routing", "classify_leg_profile"),
    "coords_in_us_3dep_bounds": ("cairn_log.domain.geo", "coords_in_us_3dep_bounds"),
    "enrich_track_elevations": ("cairn_log.services.ors_routing", "enrich_track_elevations"),
    "export_journal_basemaps_dict": ("cairn_log.services.tiles", "export_journal_basemaps_dict"),
    "fetch_basemap_image": ("cairn_log.services.tiles", "fetch_basemap_image"),
    "fetch_cached_dem_grid": ("cairn_log.services.dem", "fetch_cached_dem_grid"),
    "fetch_gnis_features": ("cairn_log.services.gnis", "fetch_gnis_features"),
    "infer_leg_profile_from_timeline": ("cairn_log.services.ors_routing", "infer_leg_profile_from_timeline"),
    "preset_supports_usgs_contours": ("cairn_log.services.tiles", "preset_supports_usgs_contours"),
    "resolve_basemap_preset": ("cairn_log.services.tiles", "resolve_basemap_preset"),
    "resolve_exiftool_binary": ("cairn_log.services.exiftool", "resolve_exiftool_binary"),
    "resolve_ors_api_key": ("cairn_log.services.ors_routing", "resolve_ors_api_key"),
    "route_stops_ors": ("cairn_log.services.ors_routing", "route_stops_ors"),
    "run_exiftool_batch": ("cairn_log.services.exiftool", "run_exiftool_batch"),
    "upload_workbook_to_google_sheet": ("cairn_log.services.google_drive", "upload_workbook_to_google_sheet"),
    "verify_exiftool_readback": ("cairn_log.services.exiftool", "verify_exiftool_readback"),
}

__all__ = [
    "BASEMAP_PRESETS",
    "BasemapPreset",
    "OrsRateLimiter",
    "PhotoStop",
    "RoutedLeg",
    "TileLayerDef",
    "TrackPointRec",
    "bilinear_sample_dem_m",
    "build_exiftool_record",
    "classify_leg_profile",
    "coords_in_us_3dep_bounds",
    "enrich_track_elevations",
    "export_journal_basemaps_dict",
    "fetch_basemap_image",
    "fetch_cached_dem_grid",
    "fetch_gnis_features",
    "infer_leg_profile_from_timeline",
    "preset_supports_usgs_contours",
    "resolve_basemap_preset",
    "resolve_exiftool_binary",
    "resolve_ors_api_key",
    "route_stops_ors",
    "run_exiftool_batch",
    "upload_workbook_to_google_sheet",
    "verify_exiftool_readback",
]


def __getattr__(name: str) -> Any:
    """Lazily import and return public service symbols on first access."""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr_name)


def __dir__() -> list[str]:
    """Return sorted module attributes including lazily exported service symbols."""
    return sorted({*globals().keys(), *__all__})
