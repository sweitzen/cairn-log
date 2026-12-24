"""
cairn-log :: Layer 0 Domain Primitives
======================================

Zero-dependency domain constants, spherical and Web Mercator geometry, DST-safe
UTC time-window arithmetic, telemetry value models, and YAML frontmatter I/O.
Modules inside ``cairn_log.domain`` never import higher package layers.
"""

from __future__ import annotations

from cairn_log.domain.constants import (
    DAY_ID_RE,
    DEFAULT_IMAGE_EXTS,
    DEFAULT_INSTAGRAM_MAX_CHARS,
    DEFAULT_IPTC_MAX_BYTES,
    DEFAULT_VIDEO_EXTS,
    ISO_DATE_DIR_RE,
    ISO_DATE_RE,
    JOURNAL_BASEMAP_CHOICES,
    PACKAGE_VERSION,
    RESOLVED_CONFIG_FILENAME,
    RESOLVED_ENERGY_FILENAME,
    RESOLVED_ENERGY_RELPATH,
    STATIC_BASEMAP_CHOICES,
    TRIP_CONFIG_FILENAMES,
    TRIP_LOCK_FILENAME,
    UNIT_FOLDER_RE,
    USER_AGENT,
    normalize_journal_basemap,
    normalize_static_basemap,
)

__all__ = [
    "DAY_ID_RE",
    "DEFAULT_IMAGE_EXTS",
    "DEFAULT_INSTAGRAM_MAX_CHARS",
    "DEFAULT_IPTC_MAX_BYTES",
    "DEFAULT_VIDEO_EXTS",
    "ISO_DATE_DIR_RE",
    "ISO_DATE_RE",
    "JOURNAL_BASEMAP_CHOICES",
    "PACKAGE_VERSION",
    "RESOLVED_CONFIG_FILENAME",
    "RESOLVED_ENERGY_FILENAME",
    "RESOLVED_ENERGY_RELPATH",
    "STATIC_BASEMAP_CHOICES",
    "TRIP_CONFIG_FILENAMES",
    "TRIP_LOCK_FILENAME",
    "UNIT_FOLDER_RE",
    "USER_AGENT",
    "normalize_journal_basemap",
    "normalize_static_basemap",
]
