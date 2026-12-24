"""
cairn-log :: Shared Domain Constants & Regular Expressions
==========================================================

Centralizes regular expressions, metadata byte/character ceilings, and canonical
workspace filenames shared across configuration, core engines, renderers, and
CLI pipeline stages.
"""

from __future__ import annotations

import re

# Story-unit and day identifier patterns (e.g., "Day01_02", "Day01", "2026-11-22")
UNIT_FOLDER_RE = re.compile(r"^Day(\d+)_(\d+)$", re.IGNORECASE)
DAY_ID_RE = re.compile(r"^Day(\d+)$", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"^20\d{2}-\d{2}-\d{2}$")
ISO_DATE_DIR_RE = re.compile(r"^(20\d{2}-\d{2}-\d{2})$")

# Markdown section and review-bundle delimiter patterns
SECTION_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
BUNDLE_BEGIN_RE = re.compile(r"^<!--\s*BEGIN\s+FILE:\s*(.+?)\s*-->$")
BUNDLE_END_RE = re.compile(r"^<!--\s*END\s+FILE:\s*(.+?)\s*-->$")

# Metadata & social-posting length ceilings
DEFAULT_IPTC_MAX_BYTES = 2000
DEFAULT_INSTAGRAM_MAX_CHARS = 2200

# Canonical workspace & archival filenames
TRIP_CONFIG_FILENAMES: tuple[str, ...] = ("trip.yml", "trip.yaml")
USER_CONFIG_FILENAMES: tuple[str, ...] = ("user.yml", "user.yaml")
TRIP_LOCK_FILENAME = "trip.lock.yml"
RESOLVED_CONFIG_FILENAME = "_resolved_config.yml"
RESOLVED_ENERGY_RELPATH = "energy/resolved_energy.yml"
OUTPUT_ENERGY_FALLBACK_FILENAME = "_resolved_energy.yml"
