"""
cairn-log :: Package Root
=========================

Non-destructive hiking and travel photo/GPX storytelling pipeline, unified
SQLite telemetry and metabolic energy engine, topographic map card renderer,
static HTML trip journal bundler, and ExifTool metadata tagger.
"""

from __future__ import annotations

__version__ = "3.0.0"
USER_AGENT = f"cairn-log/{__version__} (+https://github.com/sweitzen/cairn-log)"
__all__ = ["USER_AGENT", "__version__"]
