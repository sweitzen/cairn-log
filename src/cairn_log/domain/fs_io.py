"""
cairn-log :: Cross-Platform Writable Copy & Read-Only Cleanup Helpers (`fs_io.py`)
==================================================================================

Normalizes disposable ``output/`` copies from read-only NAS/SMB archives to
owner-writable mode and removes read-only files/trees cleanly across Windows,
macOS, and Linux without mutating external master photo directories.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import sys
from typing import Any, Callable


def ensure_user_writable(path: Path) -> None:
    """Grant owner write permission on ``path`` when present (clearing Windows ReadOnly)."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        return
    want_bits = stat.S_IWRITE | stat.S_IREAD
    if stat.S_ISDIR(st.st_mode):
        want_bits |= stat.S_IXUSR
    if (st.st_mode & want_bits) == want_bits:
        return
    try:
        os.chmod(path, st.st_mode | want_bits)
    except OSError:
        return


def copy_writable(src: Path, dst: Path) -> Path:
    """Copy ``src`` to ``dst`` preserving timestamps while ensuring ``dst`` is owner-writable."""
    if dst.exists():
        ensure_user_writable(dst)
    shutil.copy2(src, dst)
    ensure_user_writable(dst)
    return dst


def unlink_force(path: Path) -> None:
    """Delete file ``path`` even if marked read-only on Windows or POSIX."""
    ensure_user_writable(path)
    path.unlink()


def _retry_readonly_remove(func: Callable[[Any], Any], failed_path: str, _exc: Any) -> None:
    """Clear read-only bits on ``failed_path`` (and parent dir) and retry ``func``."""
    p = Path(failed_path)
    ensure_user_writable(p.parent)
    ensure_user_writable(p)
    func(failed_path)


def rmtree_force(path: Path) -> None:
    """Recursively delete ``path``, clearing read-only file/folder flags automatically."""
    if not path.exists() and not path.is_symlink():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_retry_readonly_remove)
    else:  # pragma: no cover
        shutil.rmtree(path, onerror=_retry_readonly_remove)


__all__ = [
    "copy_writable",
    "ensure_user_writable",
    "rmtree_force",
    "unlink_force",
]
