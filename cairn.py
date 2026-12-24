"""
cairn-log :: Root CLI Entry Point
=================================

Thin launcher that prepends ``src/`` to ``sys.path`` and dispatches directly to
``cairn_log.cli:main`` so the CLI runs immediately from a source checkout
without requiring an editable install::

    python cairn.py --help
    python cairn.py init 2026-11-21-canyon-trek --timezone America/Denver --timezone-label MST
    python cairn.py ingest
    python cairn.py synth --mode routed
    python cairn.py check
    python cairn.py units
    python cairn.py tag --day 1 --verify
    python cairn.py maps --export-gpx
    python cairn.py journal
    python cairn.py archive

Editable installs (``pip install -e .``) expose the same entry point as ``cairn``.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from cairn_log.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
