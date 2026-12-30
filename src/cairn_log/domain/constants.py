"""
cairn-log :: Shared Domain Constants & Regular Expressions
==========================================================

Centralizes package version/User-Agent metadata, regular expressions, canonical
media extensions, basemap choices and alias normalizers, metadata length
ceilings, and workspace filenames shared across all package layers.
"""

from __future__ import annotations

import re

PACKAGE_VERSION = "3.0.0"
USER_AGENT = f"cairn-log/{PACKAGE_VERSION} (+https://github.com/sweitzen/cairn-log)"

# Canonical supported image and video extensions
DEFAULT_IMAGE_EXTS: tuple[str, ...] = (
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".heif",
    ".webp",
    ".tif",
    ".tiff",
)
DEFAULT_VIDEO_EXTS: tuple[str, ...] = (".mp4", ".mov", ".m4v")

# Canonical static map and interactive journal basemap choices + alias maps
STATIC_BASEMAP_CHOICES: tuple[str, ...] = (
    "esri_topo_hybrid",
    "usgs_imagery_topo",
    "usgs_topo",
    "esri_hybrid",
    "opentopomap",
    "offline_grid",
)
STATIC_BASEMAP_ALIASES: dict[str, str] = {
    "esri_topo_hybrid": "esri_topo_hybrid",
    "esri.topohybrid": "esri_topo_hybrid",
    "esri_topo": "esri_topo_hybrid",
    "usgs_imagery_topo": "usgs_imagery_topo",
    "usgs_imagery": "usgs_imagery_topo",
    "usgs.usimagery": "usgs_imagery_topo",
    "usgs_topo": "usgs_topo",
    "usgs.ustopo": "usgs_topo",
    "esri_hybrid": "esri_hybrid",
    "esri.hybrid": "esri_hybrid",
    "opentopomap": "opentopomap",
    "opentopo": "opentopomap",
    "open_topo": "opentopomap",
    "offline_grid": "offline_grid",
    "offline.grid": "offline_grid",
    "offline": "offline_grid",
}

JOURNAL_BASEMAP_CHOICES: tuple[str, ...] = (
    "Esri.Hybrid",
    "USGS.USTopo",
    "USGS.USImagery",
    "OpenTopoMap",
    "Offline.Grid",
)
JOURNAL_BASEMAP_ALIASES: dict[str, str] = {
    "esri.hybrid": "Esri.Hybrid",
    "esri_hybrid": "Esri.Hybrid",
    "esri_topo_hybrid": "Esri.Hybrid",
    "esri.topohybrid": "Esri.Hybrid",
    "esri_topo": "Esri.Hybrid",
    "usgs.ustopo": "USGS.USTopo",
    "usgs_topo": "USGS.USTopo",
    "usgs.usimagery": "USGS.USImagery",
    "usgs_imagery": "USGS.USImagery",
    "usgs_imagery_topo": "USGS.USImagery",
    "opentopomap": "OpenTopoMap",
    "opentopo": "OpenTopoMap",
    "open_topo": "OpenTopoMap",
    "offline.grid": "Offline.Grid",
    "offline_grid": "Offline.Grid",
    "offline": "Offline.Grid",
}

# Canonical OpenRouteService & Timeline routing profile tokens
ORS_PROFILE_HIKE = "foot-hiking"
ORS_PROFILE_DRIVE = "driving-car"
TIMELINE_PROFILE_FLY = "flying"
ROUTE_PROFILE_BREADCRUMB = "breadcrumb"

# Story-unit, overview-map, and day identifier patterns (e.g., "Day01_02", "Day01", "2026-11-22")
UNIT_FOLDER_RE = re.compile(r"^Day(\d+)_(\d+)$", re.IGNORECASE)
DAY_ID_RE = re.compile(r"^Day(\d+)$", re.IGNORECASE)
OVERVIEW_MAP_RE = re.compile(r"^Day(\d+)_overview_map\.jpg$", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"^20\d{2}-\d{2}-\d{2}$")
ISO_DATE_DIR_RE = re.compile(r"^(20\d{2}-\d{2}-\d{2})$")

# Markdown section and review-bundle delimiter patterns
SECTION_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
BUNDLE_BEGIN_RE = re.compile(r"^<!--\s*BEGIN\s+FILE:\s*(.+?)\s*-->$")
BUNDLE_END_RE = re.compile(r"^<!--\s*END\s+FILE:\s*(.+?)\s*-->$")

# Metadata & social-posting length ceilings
DEFAULT_IPTC_MAX_BYTES = 2000
IPTC_OBJECT_NAME_MAX_BYTES = 64
DEFAULT_INSTAGRAM_MAX_CHARS = 2200

# Canonical workspace & archival filenames
TRIP_CONFIG_FILENAMES: tuple[str, ...] = ("trip.yml", "trip.yaml")
USER_CONFIG_FILENAMES: tuple[str, ...] = ("user.yml", "user.yaml")
TRIP_LOCK_FILENAME = "trip.lock.yml"
RESOLVED_CONFIG_FILENAME = "_resolved_config.yml"
RESOLVED_ENERGY_FILENAME = "resolved_energy.yml"
RESOLVED_ENERGY_RELPATH = "energy/resolved_energy.yml"
DEM_CACHE_SUBDIR = "3dep_dem"
GNIS_CACHE_SUBDIR = "gnis"


def normalize_static_basemap(name: str) -> str:
    """Normalize a static-map basemap identifier or alias to its canonical key."""
    cleaned = name.strip()
    return STATIC_BASEMAP_ALIASES.get(cleaned.lower(), cleaned)


def normalize_journal_basemap(name: str) -> str:
    """Normalize an interactive-journal basemap identifier or alias to its canonical key."""
    cleaned = name.strip()
    return JOURNAL_BASEMAP_ALIASES.get(cleaned.lower(), cleaned)
