"""
cairn-log :: Vendor Telemetry & Location Adapters
=================================================

Pure vendor-specific parsers that normalize raw device exports (Govee CSV/ZIPs,
Google Fit Takeout archives, Google Maps Timeline JSON, Garmin Fenix ``.FIT``
files, and Abbott LibreView CGM CSVs) into canonical UTC records without
touching ``config``, ``sqlite3``, or ``pipeline/`` modules directly.
"""

from __future__ import annotations

from cairn_log.adapters.garmin_fit import (
    GarminFitParseResult,
    GarminFitTrackPoint,
    export_garmin_track_to_gpx,
    is_garmin_fit_file,
    is_garmin_fit_zip,
    parse_garmin_fit_file,
    parse_garmin_fit_messages,
    parse_garmin_fit_zip,
)
from cairn_log.adapters.google_fit import (
    GoogleFitParseResult,
    is_google_fit_takeout_zip,
    make_google_fit_device_record,
    normalize_google_fit_source,
    parse_google_fit_takeout_zip,
)
from cairn_log.adapters.google_timeline import (
    TimelineActivity,
    TimelineDayData,
    TimelineLoadResult,
    TimelinePoint,
    TimelineVisit,
    load_google_timeline,
    map_activity_type_to_profile,
    parse_timeline_latlon,
    parse_timeline_timestamp,
)
from cairn_log.adapters.govee import (
    GoveeParseResult,
    identify_govee_columns,
    infer_device_id_from_filename,
    parse_govee_csv_file,
    parse_govee_zip,
    parse_timestamp_to_utc_ms,
)
from cairn_log.adapters.libreview import (
    DEFAULT_LIBREVIEW_SOURCE_ID,
    LibreViewParseResult,
    LibreViewTzWindow,
    is_libreview_glucose_csv,
    make_libreview_device_record,
    parse_libreview_csv,
    parse_libreview_timestamp,
    parse_libreview_window_bound,
)

__all__ = [
    "DEFAULT_LIBREVIEW_SOURCE_ID",
    "GarminFitParseResult",
    "GarminFitTrackPoint",
    "GoogleFitParseResult",
    "GoveeParseResult",
    "LibreViewParseResult",
    "LibreViewTzWindow",
    "TimelineActivity",
    "TimelineDayData",
    "TimelineLoadResult",
    "TimelinePoint",
    "TimelineVisit",
    "export_garmin_track_to_gpx",
    "identify_govee_columns",
    "infer_device_id_from_filename",
    "is_garmin_fit_file",
    "is_garmin_fit_zip",
    "is_google_fit_takeout_zip",
    "is_libreview_glucose_csv",
    "load_google_timeline",
    "make_google_fit_device_record",
    "make_libreview_device_record",
    "map_activity_type_to_profile",
    "normalize_google_fit_source",
    "parse_garmin_fit_file",
    "parse_garmin_fit_messages",
    "parse_garmin_fit_zip",
    "parse_google_fit_takeout_zip",
    "parse_govee_csv_file",
    "parse_govee_zip",
    "parse_libreview_csv",
    "parse_libreview_timestamp",
    "parse_libreview_window_bound",
    "parse_timeline_latlon",
    "parse_timeline_timestamp",
    "parse_timestamp_to_utc_ms",
]
