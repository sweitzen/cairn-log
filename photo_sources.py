r"""
cairn-log :: Unified Non-Destructive Media Source Discovery
===========================================================

Purpose
-------
Provides a single, shared media-discovery layer used across all ``cairn-log``
photo-reading scripts:

- ``check_alignment.py``
- ``export_units.py`` (and transitively ``export_maps.py``)
- ``photos_to_gpx.py``

Allows ``data/photos/`` to house a single lightweight **``sources.yml``**
pointer file listing your existing master photo directories on disk—eliminating
multi-gigabyte duplicate photo copies—while staying 100% backward-compatible
with the legacy layout where photo folders live directly inside ``data/photos/``.

Strictly Read-Only
------------------
This module never moves, renames, tags, or modifies any file inside listed
photo directories. Every downstream script only reads EXIF metadata or copies
selected story units into disposable ``output/`` subfolders.

``data/photos/sources.yml`` Schema
----------------------------------
Minimal example::

    directories:
      - C:\Users\scott\Pictures\Personal\Android\2026\2026-11-22
      - C:\Users\scott\Pictures\Personal\Android\2026\2026-11-23

Full example with optional global/per-directory knobs::

    recursive: false
    exclude_dirs:
      - Edited
      - RAW
      - Rejects
      - Trash
    date_range:
      - "2026-11-22"
      - "2026-11-29"
    directories:
      - C:\Users\scott\Pictures\Personal\Android\2026\2026-11-22
      - path: C:\Users\scott\Pictures\Personal\Camera\2026
        recursive: true
        exclude_dirs: ["RAW", "Rejects"]
        label: "Mirrorless"

Windows Path Note
-----------------
In YAML, double-quoted strings like ``"C:\Users\..."`` treat ``\U`` as a
Unicode escape and fail to parse. Always use **unquoted paths**, **single
quotes** (``'C:\Users\...'``), or **forward slashes** (``C:/Users/...``).
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from config import CairnConfig, _parse_yaml_scalar, _strip_inline_yaml_comment

try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


# =============================================================================
# Constants
# =============================================================================

DEFAULT_SOURCES_FILENAMES: tuple[str, ...] = ("sources.yml", "sources.yaml")
IGNORED_OS_FILES: frozenset[str] = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
DEFAULT_EXCLUDE_DIR_NAMES: frozenset[str] = frozenset({".git", ".thumbnails", "@eadir", "__pycache__"})
ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


# =============================================================================
# Data Models
# =============================================================================

@dataclass(frozen=True)
class SourceDirSpec:
    """One validated, deduplicated directory entry to scan non-destructively."""

    path: Path
    recursive: bool = False
    exclude_dirs: frozenset[str] = frozenset()
    label: str | None = None


@dataclass(frozen=True)
class PhotoSourcePlan:
    """Resolved media source plan from ``sources.yml`` or legacy local folder scan."""

    mode: str                                           # "sources_yml" or "local_dir"
    manifest_path: Path | None                          # Path to sources.yml when mode == "sources_yml"
    root_path: Path                                     # Configured paths.photos_dir
    directories: tuple[SourceDirSpec, ...]              # Validated directories to scan
    date_range: tuple[str | None, str | None] | None    # Optional inclusive (start_iso, end_iso)
    duplicate_dirs_skipped: tuple[str, ...] = ()        # Duplicate directory entries collapsed


@dataclass(frozen=True)
class DiscoveredFile:
    """One non-destructively discovered media file with folder provenance."""

    path: Path
    source_dir: Path                # Configured top-level directory this file came from
    parent_folder_name: str         # Immediate parent folder name
    folder_date: str | None         # Validated YYYY-MM-DD if parent_folder_name encodes a date


@dataclass
class MediaScanResult:
    """Complete file inventory returned by ``scan_media_files()``."""

    plan: PhotoSourcePlan
    media_files: list[DiscoveredFile] = field(default_factory=list)
    other_exts: Counter[str] = field(default_factory=Counter)
    other_exts_by_dir: dict[str, Counter[str]] = field(default_factory=dict)
    skipped_subdirs: list[str] = field(default_factory=list)
    duplicate_files_skipped: int = 0


# =============================================================================
# Date, Path & Collision Helpers
# =============================================================================

def extract_date_from_name(name: str) -> str | None:
    """Extract a validated ``YYYY-MM-DD`` calendar date from a folder or filename, if present."""
    m = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})", name)
    if not m:
        return None
    y, mo, d = m.groups()
    try:
        datetime(int(y), int(mo), int(d))
        return f"{y}-{mo}-{d}"
    except ValueError:
        return None


def _normalize_iso_date(val: Any, field_name: str) -> str | None:
    """Validate and normalize a date value (str or ``datetime.date``) into ``YYYY-MM-DD``."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    if not s or s.lower() in {"null", "none", "~"}:
        return None
    m = ISO_DATE_RE.match(s)
    if not m:
        raise ValueError(f"{field_name}: Expected YYYY-MM-DD date string, got '{val}'.")
    y, mo, d = (int(x) for x in m.groups())
    try:
        datetime(y, mo, d)
    except ValueError as exc:
        raise ValueError(f"{field_name}: Invalid calendar date '{val}'.") from exc
    return f"{y:04d}-{mo:02d}-{d:02d}"


def _parse_date_range(raw: Any) -> tuple[str | None, str | None] | None:
    """Parse optional ``date_range`` (2-item list or ``{start, end}`` mapping)."""
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        if len(raw) != 2:
            raise ValueError("sources.yml 'date_range' list must have exactly 2 entries: [start_date, end_date].")
        start_s = _normalize_iso_date(raw[0], "date_range[0]")
        end_s = _normalize_iso_date(raw[1], "date_range[1]")
    elif isinstance(raw, dict):
        start_s = _normalize_iso_date(raw.get("start"), "date_range.start")
        end_s = _normalize_iso_date(raw.get("end"), "date_range.end")
    else:
        raise ValueError("sources.yml 'date_range' must be a 2-item list [start, end] or mapping {start, end}.")

    if start_s is None and end_s is None:
        return None
    if start_s is not None and end_s is not None and start_s > end_s:
        raise ValueError(f"sources.yml 'date_range' start ({start_s}) cannot be after end ({end_s}).")
    return (start_s, end_s)


def in_date_range(
    local_date: str | None,
    date_range: tuple[str | None, str | None] | None,
) -> bool:
    """Return ``True`` if ``local_date`` falls inclusively inside ``date_range``."""
    if date_range is None:
        return True
    if local_date is None:
        return False
    start_s, end_s = date_range
    if start_s is not None and local_date < start_s:
        return False
    if end_s is not None and local_date > end_s:
        return False
    return True


def _canonical_path_key(path: Path) -> str:
    """Return a normalized, OS-case-aware string key for deduplicating paths."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path.absolute()
    return os.path.normcase(str(resolved))


def _expand_source_path(raw_path: str, base_dir: Path) -> Path:
    """Expand env vars and ``~``; resolve relative paths against ``base_dir``."""
    expanded = os.path.expandvars(raw_path.strip())
    p = Path(expanded).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p


def _normalize_exclude_dirs(raw: Any) -> frozenset[str]:
    """Normalize an exclude_dirs list into lowercased folder names."""
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        raise ValueError("sources.yml 'exclude_dirs' must be a list of folder names.")
    return frozenset(str(x).strip().lower() for x in items if str(x).strip())


def find_filename_collisions(
    items_by_date: dict[str, list[dict]],
) -> dict[str, list[tuple[str, list[Path]]]]:
    """Detect distinct source files sharing the same filename (case-insensitive) on the same date.

    Returns:
        Mapping ``date_str -> [(display_filename, [path1, path2, ...]), ...]``
        containing only dates with at least one collision.
    """
    collisions: dict[str, list[tuple[str, list[Path]]]] = {}
    for date_str, items in sorted(items_by_date.items()):
        by_low: dict[str, list[Path]] = defaultdict(list)
        display_name: dict[str, str] = {}
        for it in items:
            fn = str(it.get("filename") or "")
            p = it.get("path")
            if not fn or not isinstance(p, Path):
                continue
            low = fn.lower()
            display_name.setdefault(low, fn)
            by_low[low].append(p)

        day_dups: list[tuple[str, list[Path]]] = []
        for low, paths in sorted(by_low.items()):
            # Only flag if at least two distinct resolved paths share the filename
            uniq_keys = {_canonical_path_key(p) for p in paths}
            if len(uniq_keys) > 1:
                day_dups.append((display_name[low], paths))
        if day_dups:
            collisions[date_str] = day_dups
    return collisions


def format_source_summary(scan: MediaScanResult) -> str:
    """Return a concise single-line summary of the resolved media source plan."""
    plan = scan.plan
    n_files = len(scan.media_files)
    if plan.mode == "sources_yml" and plan.manifest_path is not None:
        parts = [f"{plan.manifest_path} ({len(plan.directories)} external dir(s), {n_files} media file(s))"]
        if plan.date_range:
            s0, s1 = plan.date_range
            parts.append(f"date_range={s0 or '*'}..{s1 or '*'}")
        if plan.duplicate_dirs_skipped:
            parts.append(f"{len(plan.duplicate_dirs_skipped)} dup dir(s) deduplicated")
        return " | ".join(parts)
    return f"local directory {plan.root_path} ({len(plan.directories)} folder(s), {n_files} media file(s))"


# =============================================================================
# YAML Manifest Parsing (PyYAML + Pure-Python Fallback)
# =============================================================================

def _parse_sources_yaml_fallback(yaml_text: str) -> dict[str, Any]:
    """Pure-Python fallback parser for ``sources.yml`` when PyYAML is not installed.

    Supports top-level scalars, simple block lists (``exclude_dirs``, ``date_range``),
    and ``directories`` containing plain path strings or nested mappings
    (``- path: ...``, ``recursive: ...``, ``exclude_dirs: ...``, ``label: ...``).
    """
    root: dict[str, Any] = {}
    current_key: str | None = None
    current_dict_item: dict[str, Any] | None = None
    nested_list_key: str | None = None

    for raw_line in yaml_text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()

        if indent == 0 and not stripped.startswith("-"):
            current_dict_item = None
            nested_list_key = None
            if ":" not in stripped:
                raise ValueError(f"Invalid YAML line in sources.yml: {raw_line}")
            k, _, v = stripped.partition(":")
            key = k.strip()
            val_clean = _strip_inline_yaml_comment(v).strip()
            if not val_clean:
                root[key] = []
                current_key = key
            else:
                root[key] = _parse_yaml_scalar(val_clean)
                current_key = None
            continue

        if current_key is None:
            raise ValueError(f"Unexpected indented line in sources.yml: {raw_line}")

        # List item under current_key (or nested list inside a directory mapping)
        if stripped.startswith("- ") or stripped == "-":
            item_body = stripped[2:].strip() if stripped.startswith("- ") else ""
            if current_dict_item is not None and nested_list_key is not None and indent >= 4:
                current_dict_item[nested_list_key].append(_parse_yaml_scalar(item_body))
                continue

            current_dict_item = None
            nested_list_key = None

            # Check if this list item starts a mapping (e.g., "- path: C:\Photos")
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*:(?:\s|$)", item_body):
                mk, _, mv = item_body.partition(":")
                mk = mk.strip()
                mv_clean = _strip_inline_yaml_comment(mv).strip()
                entry: dict[str, Any] = {}
                if not mv_clean:
                    entry[mk] = []
                    nested_list_key = mk
                else:
                    entry[mk] = _parse_yaml_scalar(mv_clean)
                root[current_key].append(entry)
                current_dict_item = entry
            else:
                root[current_key].append(_parse_yaml_scalar(item_body))
            continue

        # Additional key: value inside a mapping item under directories
        if current_dict_item is not None and ":" in stripped:
            mk, _, mv = stripped.partition(":")
            mk = mk.strip()
            mv_clean = _strip_inline_yaml_comment(mv).strip()
            if not mv_clean:
                current_dict_item[mk] = []
                nested_list_key = mk
            else:
                current_dict_item[mk] = _parse_yaml_scalar(mv_clean)
                nested_list_key = None
            continue

        raise ValueError(f"Could not parse line in sources.yml: {raw_line}")

    return root


def _load_sources_yaml_data(manifest_path: Path) -> dict[str, Any]:
    """Read and parse a ``sources.yml`` manifest file with helpful Windows path diagnostics."""
    raw_text = manifest_path.read_text(encoding="utf-8-sig")
    if YAML_AVAILABLE:
        try:
            loaded = yaml.safe_load(raw_text)
        except Exception as exc:
            hint = ""
            if re.search(r'"[^"\n]*\\[A-Za-z0-9]', raw_text):
                hint = (
                    "\n\nHint: Windows paths inside double quotes (e.g. \"C:\\Users\\...\") "
                    "fail in YAML because \\U is parsed as a Unicode escape.\n"
                    "Use unquoted paths (C:\\Users\\...), single quotes ('C:\\Users\\...'), "
                    "or forward slashes (C:/Users/...)."
                )
            raise ValueError(f"Failed to parse {manifest_path}: {exc}{hint}") from exc
    else:
        loaded = _parse_sources_yaml_fallback(raw_text)

    if loaded is None:
        return {}
    if isinstance(loaded, list):
        # Convenience: allow a bare YAML list of directory paths
        return {"directories": loaded}
    if not isinstance(loaded, dict):
        raise ValueError(
            f"{manifest_path}: Expected a YAML mapping with a 'directories:' list."
        )
    return loaded


# =============================================================================
# Source Resolution & Unified Non-Destructive Scanning
# =============================================================================

def resolve_photo_sources(photos_dir: Path) -> PhotoSourcePlan:
    """Resolve ``paths.photos_dir`` into a validated ``PhotoSourcePlan``.

    Resolution rules:
      1. If ``photos_dir`` is itself a ``.yml`` / ``.yaml`` file, load it as a
         sources manifest.
      2. Else if ``photos_dir`` is a directory containing ``sources.yml`` (or
         ``sources.yaml``), load that manifest.
      3. Otherwise, fall back to scanning ``photos_dir`` directly (legacy
         layout of per-day subfolders and/or loose files inside ``data/photos/``).

    Raises:
        FileNotFoundError: If ``photos_dir`` or any directory listed in
            ``sources.yml`` does not exist on disk.
        ValueError: If ``sources.yml`` is malformed or lists zero directories.
    """
    manifest_path: Path | None = None

    if photos_dir.is_file() and photos_dir.suffix.lower() in {".yml", ".yaml"}:
        manifest_path = photos_dir
    else:
        if not photos_dir.exists():
            raise FileNotFoundError(f"Photos directory not found: {photos_dir.resolve()}")
        if not photos_dir.is_dir():
            raise ValueError(f"Configured photos_dir is not a directory or YAML manifest: {photos_dir}")
        for fname in DEFAULT_SOURCES_FILENAMES:
            cand = photos_dir / fname
            if cand.is_file():
                manifest_path = cand
                break

    # --- Mode A: External directories listed in sources.yml ---
    if manifest_path is not None:
        data = _load_sources_yaml_data(manifest_path)

        raw_dirs = data.get("directories")
        if raw_dirs is None:
            raw_dirs = data.get("paths") or data.get("folders")
        if not isinstance(raw_dirs, list) or not raw_dirs:
            raise ValueError(
                f"{manifest_path}: Must define a non-empty 'directories:' list of photo folder paths."
            )

        global_recursive = bool(data.get("recursive", False))
        global_excludes = DEFAULT_EXCLUDE_DIR_NAMES | _normalize_exclude_dirs(data.get("exclude_dirs"))
        date_range = _parse_date_range(data.get("date_range"))

        base_dir = manifest_path.parent
        specs: list[SourceDirSpec] = []
        seen_keys: set[str] = set()
        dup_dirs: list[str] = []
        missing_entries: list[str] = []
        not_a_dir_entries: list[str] = []

        for idx, entry in enumerate(raw_dirs, start=1):
            if isinstance(entry, str):
                raw_p = entry
                rec = global_recursive
                excl = global_excludes
                label = None
            elif isinstance(entry, dict):
                raw_p = str(entry.get("path") or entry.get("dir") or "").strip()
                if not raw_p:
                    raise ValueError(f"{manifest_path}: directories[{idx}] mapping is missing required 'path'.")
                rec = bool(entry.get("recursive", global_recursive))
                excl = global_excludes | _normalize_exclude_dirs(entry.get("exclude_dirs"))
                raw_lbl = entry.get("label")
                label = str(raw_lbl).strip() if raw_lbl else None
            else:
                raise ValueError(
                    f"{manifest_path}: directories[{idx}] must be a path string or mapping, got {type(entry).__name__}."
                )

            if not raw_p.strip():
                continue

            resolved = _expand_source_path(raw_p, base_dir)
            if not resolved.exists():
                missing_entries.append(f"  - {raw_p} (resolved: {resolved})")
                continue
            if not resolved.is_dir():
                not_a_dir_entries.append(f"  - {raw_p} (not a directory)")
                continue

            key = _canonical_path_key(resolved)
            if key in seen_keys:
                dup_dirs.append(str(resolved))
                continue
            seen_keys.add(key)
            specs.append(SourceDirSpec(path=resolved, recursive=rec, exclude_dirs=excl, label=label))

        if missing_entries or not_a_dir_entries:
            msg_parts = [f"Invalid directory path(s) in {manifest_path}:"]
            if missing_entries:
                msg_parts.append("Missing or offline directories (check external drives or typos):")
                msg_parts.extend(missing_entries)
            if not_a_dir_entries:
                msg_parts.append("Paths that are files instead of directories:")
                msg_parts.extend(not_a_dir_entries)
            raise FileNotFoundError("\n".join(msg_parts))

        if not specs:
            raise ValueError(f"{manifest_path}: No valid directories listed under 'directories:'.")

        return PhotoSourcePlan(
            mode="sources_yml",
            manifest_path=manifest_path,
            root_path=photos_dir,
            directories=tuple(specs),
            date_range=date_range,
            duplicate_dirs_skipped=tuple(dup_dirs),
        )

    # --- Mode B: Backward-compatible local scan of data/photos/ ---
    subdirs = sorted(p for p in photos_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    specs_local = [SourceDirSpec(path=sd, recursive=False, exclude_dirs=DEFAULT_EXCLUDE_DIR_NAMES) for sd in subdirs]
    return PhotoSourcePlan(
        mode="local_dir",
        manifest_path=None,
        root_path=photos_dir,
        directories=tuple(specs_local),
        date_range=None,
        duplicate_dirs_skipped=(),
    )


def scan_media_files(
    photos_dir: Path,
    cfg: CairnConfig,
    extensions: frozenset[str] | None = None,
) -> MediaScanResult:
    """Scan all resolved photo/video sources non-destructively and return deduplicated files.

    Args:
        photos_dir: ``paths.photos_dir`` (directory or direct ``sources.yml`` path).
        cfg: Loaded ``CairnConfig`` providing supported image/video extensions.
        extensions: Optional explicit set of lowercased dotted extensions to keep
            (defaults to ``cfg.media.all_media_exts``).

    Returns:
        ``MediaScanResult`` containing deduplicated ``DiscoveredFile`` entries,
        non-media extension counts, skipped subdirectories, and source metadata.
    """
    plan = resolve_photo_sources(photos_dir)
    keep_exts = extensions if extensions is not None else cfg.media.all_media_exts
    manifest_key = _canonical_path_key(plan.manifest_path) if plan.manifest_path else None

    result = MediaScanResult(plan=plan)
    seen_file_keys: set[str] = set()
    skipped_subdirs_seen: set[str] = set()

    def _record_file(file_path: Path, source_dir: Path) -> None:
        low_name = file_path.name.lower()
        if low_name in IGNORED_OS_FILES:
            return
        fkey = _canonical_path_key(file_path)
        if manifest_key and fkey == manifest_key:
            return
        if fkey in seen_file_keys:
            result.duplicate_files_skipped += 1
            return

        ext = file_path.suffix.lower()
        if ext in keep_exts:
            seen_file_keys.add(fkey)
            parent_name = file_path.parent.name
            result.media_files.append(
                DiscoveredFile(
                    path=file_path,
                    source_dir=source_dir,
                    parent_folder_name=parent_name,
                    folder_date=extract_date_from_name(parent_name),
                )
            )
        else:
            ext_lbl = ext or "<none>"
            result.other_exts[ext_lbl] += 1
            dir_key = file_path.parent.name
            if dir_key not in result.other_exts_by_dir:
                result.other_exts_by_dir[dir_key] = Counter()
            result.other_exts_by_dir[dir_key][ext_lbl] += 1

    def _scan_dir(spec: SourceDirSpec) -> None:
        if not spec.recursive:
            for entry in sorted(spec.path.iterdir()):
                if entry.is_file():
                    _record_file(entry, spec.path)
                elif entry.is_dir():
                    disp = f"{spec.path.name}/{entry.name}"
                    if disp not in skipped_subdirs_seen:
                        skipped_subdirs_seen.add(disp)
                        result.skipped_subdirs.append(disp)
            return

        # Recursive walk with exclude_dirs pruning
        for root_str, dirnames, filenames in os.walk(spec.path):
            root_p = Path(root_str)
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d.startswith(".") or d.lower() in spec.exclude_dirs:
                    disp = f"{root_p.name}/{d}"
                    if disp not in skipped_subdirs_seen:
                        skipped_subdirs_seen.add(disp)
                        result.skipped_subdirs.append(disp)
                else:
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fn in sorted(filenames):
                _record_file(root_p / fn, spec.path)

    if plan.mode == "local_dir":
        # Legacy mode: scan loose files directly in photos_dir AND 1-level day subdirectories
        for entry in sorted(plan.root_path.iterdir()):
            if entry.is_file():
                _record_file(entry, plan.root_path)
        for spec in plan.directories:
            _scan_dir(spec)
    else:
        for spec in plan.directories:
            _scan_dir(spec)

    return result
