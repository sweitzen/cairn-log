"""
cairn-log :: Layer 2 External I/O & Binary Service Clients
==========================================================

Network clients, tile/DEM/GNIS cache managers, OpenRouteService v2 routing,
Google Drive OAuth workbook uploading, and cross-platform ExifTool batch
execution. Modules in ``cairn_log.services`` never import ``core/``,
``renderers/``, ``pipeline/``, or ``matplotlib``.
"""

from __future__ import annotations

from cairn_log.domain.geo import coords_in_us_3dep_bounds
from cairn_log.services.dem import bilinear_sample_dem_m, fetch_cached_dem_grid
from cairn_log.services.exiftool import (
    build_exiftool_record,
    resolve_exiftool_binary,
    run_exiftool_batch,
    verify_exiftool_readback,
)
from cairn_log.services.gnis import fetch_gnis_features
from cairn_log.services.google_drive import upload_workbook_to_google_sheet
from cairn_log.services.ors_routing import (
    PhotoStop,
    RoutedLeg,
    TrackPointRec,
    classify_leg_profile,
    enrich_track_elevations,
    infer_leg_profile_from_timeline,
    resolve_ors_api_key,
    route_stops_ors,
)
from cairn_log.services.tiles import (
    BASEMAP_PRESETS,
    BasemapPreset,
    TileLayerDef,
    export_journal_basemaps_dict,
    fetch_basemap_image,
    preset_supports_usgs_contours,
    resolve_basemap_preset,
)

__all__ = [
    "BASEMAP_PRESETS",
    "BasemapPreset",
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
