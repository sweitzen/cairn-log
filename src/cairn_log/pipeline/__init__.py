"""
cairn-log :: Pipeline Stage Orchestrators (`cairn_log.pipeline`)
================================================================

Thin orchestration stages dispatched exclusively by ``cairn_log.cli``.
Pipeline modules never import each other sideways and contain no standalone
``__main__`` entrypoints.
"""

from __future__ import annotations

__all__: list[str] = []
