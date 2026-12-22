"""
cairn-log :: Vendor Telemetry Adapters
======================================

Pure vendor-specific parsers that normalize raw device exports (Govee CSV/ZIPs,
Google Fit Takeout archives, and Garmin Fenix .FIT files) into canonical UTC
telemetry rows without touching SQLite or pipeline modules directly.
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
from cairn_log.adapters.govee import (
    GoveeParseResult,
    identify_govee_columns,
    infer_device_id_from_filename,
    parse_govee_csv_file,
    parse_govee_zip,
    parse_timestamp_to_utc_ms,
)

__all__ = [
    "GarminFitParseResult",
    "GarminFitTrackPoint",
    "GoogleFitParseResult",
    "GoveeParseResult",
    "export_garmin_track_to_gpx",
    "identify_govee_columns",
    "infer_device_id_from_filename",
    "is_garmin_fit_file",
    "is_garmin_fit_zip",
    "is_google_fit_takeout_zip",
    "make_google_fit_device_record",
    "normalize_google_fit_source",
    "parse_garmin_fit_file",
    "parse_garmin_fit_messages",
    "parse_garmin_fit_zip",
    "parse_google_fit_takeout_zip",
    "parse_govee_csv_file",
    "parse_govee_zip",
    "parse_timestamp_to_utc_ms",
]
