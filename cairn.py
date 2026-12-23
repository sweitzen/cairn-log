"""
cairn-log :: Root CLI Entry Point
=================================

Thin launcher that prepends ``src/`` to ``sys.path`` and dispatches directly to
``cairn_log.cli:main`` so the CLI runs immediately after ``git clone`` without
requiring a package install::

    python cairn.py --help
    python cairn.py init 2026-11-21-chiricahua-np --tz America/Phoenix --tz-label MST
    python cairn.py synth --all --mode routed --clip-to-photos
    python cairn.py check
    python cairn.py units --all
    python cairn.py tag --day 1 --verify
    python cairn.py maps --all --gpx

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
