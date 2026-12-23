"""
cairn-log :: Unified Non-Destructive Media Source Discovery
===========================================================

Provides a single, strictly read-only media discovery layer used across
``check``, ``units``, ``maps``, and ``synth``.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cairn_log.core.geo import extract_date_str
from cairn_log.core.yaml_io import load_yaml_file

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig


DEFAULT_SOURCES_FILENAMES: tuple[str, ...] = ("sources.yml", "sources.yaml")
IGNORED_OS_FILES: frozenset[str] = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
DEFAULT_EXCLUDE_DIR_NAMES: frozenset[str] = frozenset({".git", ".thumbnails", "@eadir", "__pycache__"})
ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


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

    mode: str
    manifest_path: Path | None
    root_path: Path
    directories: tuple[SourceDirSpec, ...]
    date_range: tuple[str | None, str | None] | None
    duplicate_dirs_skipped: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiscoveredFile:
    """One non-destructively discovered media file with folder provenance."""

    path: Path
    source_dir: Path
    parent_folder_name: str
    folder_date: str | None


@dataclass
class MediaScanResult:
    """Complete file inventory returned by ``scan_media_files()``."""

    plan: PhotoSourcePlan
    media_files: list[DiscoveredFile] = field(default_factory=list)
    excluded_files: list[Path] = field(default_factory=list)
    unmatched_exclude_patterns: list[str] = field(default_factory=list)
    other_exts: Counter[str] = field(default_factory=Counter)
    other_exts_by_dir: dict[str, Counter[str]] = field(default_factory=dict)
    skipped_subdirs: list[str] = field(default_factory=list)
    duplicate_files_skipped: int = 0


def match_exclude_pattern(
    filename: str,
    parent_folder_name: str,
    patterns: tuple[str, ...] | list[str],
) -> str | None:
    """Return the first ``media.exclude_files`` pattern matching ``filename``, or ``None``.

    Matching is case-insensitive. Exact filenames are checked first (so literal
    brackets or parentheses like ``20261123_114954(0).jpg`` always match),
    falling back to ``fnmatch`` glob patterns (e.g., ``20261123_114954(*).jpg``).
    Patterns containing ``/`` or ``\\`` match against ``<parent_folder>/<filename>``.
    """
    if not patterns:
        return None
    low_fn = filename.lower()
    low_rel = f"{parent_folder_name}/{filename}".lower()
    for pat in patterns:
        norm_pat = pat.replace("\\", "/").strip()
        if not norm_pat:
            continue
        low_pat = norm_pat.lower()
        target = low_rel if "/" in low_pat else low_fn
        if target == low_pat or fnmatch.fnmatchcase(target, low_pat):
            return pat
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
    """Normalize an ``exclude_dirs`` list into lowercased folder names."""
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
    """Detect distinct source files sharing the same filename (case-insensitive) on the same date."""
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
    excl_part = f", {len(scan.excluded_files)} excluded" if scan.excluded_files else ""
    if plan.mode == "sources_yml" and plan.manifest_path is not None:
        parts = [f"{plan.manifest_path} ({len(plan.directories)} external dir(s), {n_files} media file(s){excl_part})"]
        if plan.date_range:
            s0, s1 = plan.date_range
            parts.append(f"date_range={s0 or '*'}..{s1 or '*'}")
        if plan.duplicate_dirs_skipped:
            parts.append(f"{len(plan.duplicate_dirs_skipped)} dup dir(s) deduplicated")
        return " | ".join(parts)
    return f"local directory {plan.root_path} ({len(plan.directories)} folder(s), {n_files} media file(s){excl_part})"


def _load_sources_yaml_data(manifest_path: Path) -> dict[str, Any]:
    """Read and parse a ``sources.yml`` manifest file."""
    loaded = load_yaml_file(manifest_path)
    if loaded is None:
        return {}
    if isinstance(loaded, list):
        return {"directories": loaded}
    if not isinstance(loaded, dict):
        raise ValueError(f"{manifest_path}: Expected a YAML mapping with a 'directories:' list.")
    return loaded


def resolve_photo_sources(photos_dir: Path) -> PhotoSourcePlan:
    """Resolve ``paths.photos_dir`` (manifest file or folder) into a validated ``PhotoSourcePlan``."""
    manifest_path: Path | None = None

    if photos_dir.is_file() and photos_dir.suffix.lower() in {".yml", ".yaml"}:
        manifest_path = photos_dir
    else:
        if not photos_dir.exists():
            raise FileNotFoundError(
                f"Photo source not found: {photos_dir.resolve()}\n"
                "Add external photo directory paths to sources.yml (or place photos in the folder)."
            )
        if not photos_dir.is_dir():
            raise ValueError(f"Configured photos_dir is not a directory or YAML manifest: {photos_dir}")
        for fname in DEFAULT_SOURCES_FILENAMES:
            cand = photos_dir / fname
            if cand.is_file():
                manifest_path = cand
                break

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
    apply_excludes: bool = True,
) -> MediaScanResult:
    """Scan all resolved photo/video sources non-destructively and return deduplicated files.

    When ``apply_excludes`` is ``True`` (default), any media file matching
    ``cfg.media.exclude_files`` is skipped as though it were not present, while
    unmatched patterns are recorded on ``result.unmatched_exclude_patterns`` so
    typos surface clearly.
    """
    plan = resolve_photo_sources(photos_dir)
    keep_exts = extensions if extensions is not None else cfg.media.all_media_exts
    all_media_exts = cfg.media.all_media_exts
    exclude_patterns = cfg.media.exclude_files if apply_excludes else ()
    manifest_key = _canonical_path_key(plan.manifest_path) if plan.manifest_path else None

    result = MediaScanResult(plan=plan)
    seen_file_keys: set[str] = set()
    skipped_subdirs_seen: set[str] = set()
    matched_patterns: set[str] = set()

    def _record_file(file_path: Path, source_dir: Path) -> None:
        """Record a non-excluded media file or track its exclusion match."""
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
        parent_name = file_path.parent.name
        if exclude_patterns and ext in all_media_exts:
            matched_pat = match_exclude_pattern(file_path.name, parent_name, exclude_patterns)
            if matched_pat is not None:
                seen_file_keys.add(fkey)
                matched_patterns.add(matched_pat)
                result.excluded_files.append(file_path)
                return

        if ext in keep_exts:
            seen_file_keys.add(fkey)
            result.media_files.append(
                DiscoveredFile(
                    path=file_path,
                    source_dir=source_dir,
                    parent_folder_name=parent_name,
                    folder_date=extract_date_str(parent_name),
                )
            )
        else:
            ext_lbl = ext or "<none>"
            result.other_exts[ext_lbl] += 1
            dir_key = parent_name
            if dir_key not in result.other_exts_by_dir:
                result.other_exts_by_dir[dir_key] = Counter()
            result.other_exts_by_dir[dir_key][ext_lbl] += 1

    def _scan_dir(spec: SourceDirSpec) -> None:
        """Scan a single configured directory (and optionally subdirectories) for media."""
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
        for entry in sorted(plan.root_path.iterdir()):
            if entry.is_file():
                _record_file(entry, plan.root_path)
        for spec in plan.directories:
            _scan_dir(spec)
    else:
        for spec in plan.directories:
            _scan_dir(spec)

    if exclude_patterns:
        result.unmatched_exclude_patterns = [p for p in exclude_patterns if p not in matched_patterns]

    return result
