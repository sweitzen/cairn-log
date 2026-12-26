"""
cairn-log :: Layer 2 Vendor File & Archive Adapters
===================================================

Pure vendor parsers for thermo-hygrometer CSV/ZIP exports, Google Fit Takeout
archives, Abbott FreeStyle LibreView CGM CSVs, Garmin ``.FIT`` binary activity
and wellness files, and Google Maps Timeline JSON exports. Adapters depend
exclusively on ``cairn_log.domain``.
"""

from __future__ import annotations

from cairn_log.adapters.garmin_fit import (
    GarminFitParseResult,
    is_garmin_fit_file,
    parse_garmin_fit_file,
    parse_garmin_fit_messages,
)
from cairn_log.adapters.google_fit import (
    GoogleFitParseResult,
    is_google_fit_takeout_zip,
    normalize_google_fit_source,
    parse_google_fit_takeout_zip,
)
from cairn_log.adapters.google_timeline import (
    TimelineActivity,
    TimelineDayData,
    TimelineLoadResult,
    TimelinePoint,
    TimelineVisit,
    extract_timeline_offset_points,
    load_google_timeline,
)
from cairn_log.adapters.govee import (
    GoveeParseResult,
    infer_govee_device_id,
    is_govee_csv_file,
    is_govee_zip_file,
    parse_govee_csv_file,
    parse_govee_zip_file,
)
from cairn_log.adapters.libreview import (
    LibreViewParseResult,
    is_libreview_glucose_csv,
    parse_libreview_csv,
)

__all__ = [
    "GarminFitParseResult",
    "GoogleFitParseResult",
    "GoveeParseResult",
    "LibreViewParseResult",
    "TimelineActivity",
    "TimelineDayData",
    "TimelineLoadResult",
    "TimelinePoint",
    "TimelineVisit",
    "extract_timeline_offset_points",
    "infer_govee_device_id",
    "is_garmin_fit_file",
    "is_google_fit_takeout_zip",
    "is_govee_csv_file",
    "is_govee_zip_file",
    "is_libreview_glucose_csv",
    "load_google_timeline",
    "normalize_google_fit_source",
    "parse_garmin_fit_file",
    "parse_garmin_fit_messages",
    "parse_google_fit_takeout_zip",
    "parse_govee_csv_file",
    "parse_govee_zip_file",
    "parse_libreview_csv",
]
