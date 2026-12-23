"""
cairn-log :: Package Root
=========================

Non-destructive hiking and travel photo/GPX storytelling pipeline, topo map
card renderer, unified SQLite telemetry store, and ExifTool metadata tagger.
"""

from __future__ import annotations

__version__ = "2.0.0"
USER_AGENT = f"cairn-log/{__version__} (+https://github.com/sweitzen/cairn-log)"
__all__ = ["USER_AGENT", "__version__"]
