"""
cairn-log :: Layer 0 Domain Primitives
======================================

Zero-dependency domain constants, spherical and Web Mercator geometry, DST-safe
UTC time-window arithmetic, telemetry value models, and YAML frontmatter I/O.
Modules inside ``cairn_log.domain`` never import higher package layers.
"""

from __future__ import annotations

from cairn_log.domain.constants import (
    BUNDLE_BEGIN_RE,
    BUNDLE_END_RE,
    DAY_ID_RE,
    DEFAULT_IMAGE_EXTS,
    DEFAULT_INSTAGRAM_MAX_CHARS,
    DEFAULT_IPTC_MAX_BYTES,
    DEFAULT_VIDEO_EXTS,
    DEM_CACHE_SUBDIR,
    GNIS_CACHE_SUBDIR,
    IPTC_OBJECT_NAME_MAX_BYTES,
    ISO_DATE_DIR_RE,
    ISO_DATE_RE,
    JOURNAL_BASEMAP_ALIASES,
    JOURNAL_BASEMAP_CHOICES,
    ORS_PROFILE_DRIVE,
    ORS_PROFILE_HIKE,
    OVERVIEW_MAP_RE,
    PACKAGE_VERSION,
    RESOLVED_CONFIG_FILENAME,
    RESOLVED_ENERGY_FILENAME,
    RESOLVED_ENERGY_RELPATH,
    ROUTE_PROFILE_BREADCRUMB,
    SECTION_HEADING_RE,
    STATIC_BASEMAP_ALIASES,
    STATIC_BASEMAP_CHOICES,
    TIMELINE_PROFILE_FLY,
    TRIP_CONFIG_FILENAMES,
    TRIP_LOCK_FILENAME,
    UNIT_FOLDER_RE,
    USER_AGENT,
    USER_CONFIG_FILENAMES,
    normalize_journal_basemap,
    normalize_static_basemap,
)

__all__ = [
    "BUNDLE_BEGIN_RE",
    "BUNDLE_END_RE",
    "DAY_ID_RE",
    "DEFAULT_IMAGE_EXTS",
    "DEFAULT_INSTAGRAM_MAX_CHARS",
    "DEFAULT_IPTC_MAX_BYTES",
    "DEFAULT_VIDEO_EXTS",
    "DEM_CACHE_SUBDIR",
    "GNIS_CACHE_SUBDIR",
    "IPTC_OBJECT_NAME_MAX_BYTES",
    "ISO_DATE_DIR_RE",
    "ISO_DATE_RE",
    "JOURNAL_BASEMAP_ALIASES",
    "JOURNAL_BASEMAP_CHOICES",
    "ORS_PROFILE_DRIVE",
    "ORS_PROFILE_HIKE",
    "OVERVIEW_MAP_RE",
    "PACKAGE_VERSION",
    "RESOLVED_CONFIG_FILENAME",
    "RESOLVED_ENERGY_FILENAME",
    "RESOLVED_ENERGY_RELPATH",
    "ROUTE_PROFILE_BREADCRUMB",
    "SECTION_HEADING_RE",
    "STATIC_BASEMAP_ALIASES",
    "STATIC_BASEMAP_CHOICES",
    "TIMELINE_PROFILE_FLY",
    "TRIP_CONFIG_FILENAMES",
    "TRIP_LOCK_FILENAME",
    "UNIT_FOLDER_RE",
    "USER_AGENT",
    "USER_CONFIG_FILENAMES",
    "normalize_journal_basemap",
    "normalize_static_basemap",
]
