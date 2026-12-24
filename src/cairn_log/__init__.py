"""
cairn-log :: Package Root
=========================

Non-destructive hiking and travel photo/GPX storytelling pipeline, unified
SQLite telemetry and metabolic energy engine, topographic map card renderer,
static HTML trip journal bundler, and ExifTool metadata tagger.
"""

from __future__ import annotations

from cairn_log.domain.constants import PACKAGE_VERSION, USER_AGENT

__version__ = PACKAGE_VERSION
__all__ = ["USER_AGENT", "__version__"]
