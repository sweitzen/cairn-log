"""
cairn-log :: Non-Destructive External Photo Source Scanner (`photo_sources.py`)
===============================================================================

Resolves external master photo directories declared in ``trips/<slug>/sources.yml``
(or a direct photo folder), recursively scans matching media extensions, filters
``media.exclude_files`` exact/glob/date-keyed patterns with unmatched-pattern
diagnostics, and reports same-day duplicate filename collisions.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import fnmatch
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.domain.geo import extract_date_str
from cairn_log.domain.yaml_io import load_yaml_file


DEFAULT_EXCLUDE_DIRS: tuple[str, ...] = ("Edited", "RAW", "Rejects", "Trash")


@dataclass(frozen=True)
class SourcePlan:
    """Resolved source directories, recursion policy, skipped folder names, and date filter."""

    manifest_path: Path | None
    directories: tuple[Path, ...]
    recursive: bool = False
    exclude_dirs: tuple[str, ...] = DEFAULT_EXCLUDE_DIRS
    date_range: tuple[str | None, str | None] | None = None


@dataclass(frozen=True)
class DiscoveredMediaFile:
    """Single non-excluded media file discovered inside a configured photo source root."""

    path: Path
    source_root: Path
    parent_folder_name: str
    folder_date: str | None


@dataclass(frozen=True)
class MediaScanResult:
    """Complete media scan result, excluded files, and unmatched exclude patterns."""

    plan: SourcePlan
    media_files: list[DiscoveredMediaFile]
    excluded_files: list[Path]
    unmatched_exclude_patterns: list[str]


def in_date_range(date_str: str, date_range: tuple[str | None, str | None] | None) -> bool:
    """Return ``True`` if ISO ``date_str`` falls inside ``(start_date, end_date)``."""
    if date_range is None:
        return True
    lo, hi = date_range
    if lo and date_str < lo:
        return False
    if hi and date_str > hi:
        return False
    return True


def _coerce_manifest_bool(val: Any, label: str, *, default: bool = False) -> bool:
    """Strictly validate and coerce YAML boolean values in ``sources.yml``."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
    raise ValueError(f"Expected a boolean for '{label}', got {val!r}.")


def flatten_exclude_specs(
    exclude_files: tuple[str, ...] | dict[str, tuple[str, ...]],
) -> list[tuple[str | None, str]]:
    """Expand flat or date-keyed ``exclude_files`` into ``(optional_date, pattern)`` pairs."""
    if isinstance(exclude_files, dict):
        pairs: list[tuple[str | None, str]] = []
        for date_k, pats in exclude_files.items():
            for pat in pats:
                pairs.append((date_k, pat))
        return pairs
    return [(None, pat) for pat in exclude_files]


def match_exclude_pattern(
    filename: str,
    candidate_date: str | None,
    exclude_files: tuple[str, ...] | dict[str, tuple[str, ...]],
    *,
    allow_date_scoped: bool = True,
) -> str | None:
    """Return the first matching exclude pattern for ``filename`` (and ``candidate_date``), or ``None``."""
    low_name = filename.lower()
    fn_date = candidate_date or extract_date_str(filename)
    for req_date, pat in flatten_exclude_specs(exclude_files):
        if req_date is not None:
            if not allow_date_scoped or fn_date is None or req_date != fn_date:
                continue
        if fnmatch.fnmatch(low_name, pat.lower()):
            return pat
    return None


def resolve_photo_sources(photos_path: Path) -> SourcePlan:
    """Resolve ``photos_path`` (either a ``sources.yml`` file or a directory containing/being one)."""
    target = photos_path.expanduser()
    manifest_file: Path | None = None

    if target.is_file() and target.suffix.lower() in (".yml", ".yaml"):
        manifest_file = target
    elif target.is_dir():
        for name in ("sources.yml", "sources.yaml"):
            cand = target / name
            if cand.is_file():
                manifest_file = cand
                break

    if manifest_file is None:
        if not target.exists():
            raise FileNotFoundError(
                f"Photo source path not found: {target}. "
                "Create sources.yml or pass --photos-dir <dir>."
            )
        if not target.is_dir():
            raise FileNotFoundError(f"Photo source path is not a directory or YAML manifest: {target}")
        return SourcePlan(manifest_path=None, directories=(target.resolve(),), recursive=True, date_range=None)

    raw = load_yaml_file(manifest_file)
    if not isinstance(raw, dict):
        raise ValueError(f"Photo manifest {manifest_file} must be a YAML mapping.")

    raw_dirs = raw.get("directories")
    if not isinstance(raw_dirs, list) or not raw_dirs:
        raise ValueError(
            f"Photo manifest {manifest_file} has no 'directories:' entries configured. "
            "Add one or more photo folder paths under 'directories:'."
        )

    base_dir = manifest_file.parent.resolve()
    missing_dirs: list[str] = []
    not_dirs: list[str] = []
    resolved_dirs: list[Path] = []

    for entry in raw_dirs:
        raw_p = entry.get("path") if isinstance(entry, dict) else entry
        if raw_p is None or not str(raw_p).strip():
            continue
        p = Path(str(raw_p).strip()).expanduser()
        full = p if p.is_absolute() else (base_dir / p)
        if not full.exists():
            missing_dirs.append(str(full))
        elif not full.is_dir():
            not_dirs.append(str(full))
        else:
            resolved_dirs.append(full.resolve())

    if missing_dirs or not_dirs:
        parts = [f"Invalid directory entry in {manifest_file}:"]
        if missing_dirs:
            parts.append(f"  Missing or offline directories: {', '.join(missing_dirs)}")
        if not_dirs:
            parts.append(f"  Paths that are files instead of directories: {', '.join(not_dirs)}")
        raise FileNotFoundError("\n".join(parts))

    if not resolved_dirs:
        raise ValueError(f"No valid photo directories configured in {manifest_file}.")

    recursive = _coerce_manifest_bool(raw.get("recursive"), "sources.yml recursive", default=False)
    raw_excl_dirs = raw.get("exclude_dirs")
    if isinstance(raw_excl_dirs, list):
        excl_dirs = tuple(str(x).strip() for x in raw_excl_dirs if str(x).strip())
    else:
        excl_dirs = DEFAULT_EXCLUDE_DIRS

    dr_raw = raw.get("date_range")
    date_range: tuple[str | None, str | None] | None = None
    if isinstance(dr_raw, dict):
        s_d = str(dr_raw["start"]).strip() if dr_raw.get("start") else None
        e_d = str(dr_raw["end"]).strip() if dr_raw.get("end") else None
        if s_d or e_d:
            date_range = (s_d, e_d)
    elif isinstance(dr_raw, (list, tuple)):
        if len(dr_raw) != 2:
            raise ValueError(f"sources.yml 'date_range' list must have 2 items [start, end], got {len(dr_raw)}.")
        s_d = str(dr_raw[0]).strip() if dr_raw[0] else None
        e_d = str(dr_raw[1]).strip() if dr_raw[1] else None
        if s_d or e_d:
            date_range = (s_d, e_d)
    if date_range and date_range[0] and date_range[1] and date_range[0] > date_range[1]:
        raise ValueError(f"sources.yml 'date_range' start ({date_range[0]}) cannot be after end ({date_range[1]}).")

    return SourcePlan(
        manifest_path=manifest_file.resolve(),
        directories=tuple(resolved_dirs),
        recursive=recursive,
        exclude_dirs=excl_dirs,
        date_range=date_range,
    )


def scan_media_files(
    photos_path: Path,
    cfg: CairnConfig,
    *,
    extensions: tuple[str, ...] | frozenset[str] | None = None,
    allow_date_scoped: bool = True,
) -> MediaScanResult:
    """Scan all configured photo source directories and apply ``media.exclude_files``."""
    plan = resolve_photo_sources(photos_path)
    want_exts = frozenset(e.lower() for e in (extensions if extensions is not None else cfg.media.all_media_exts))

    all_Specs = flatten_exclude_specs(cfg.media.exclude_files)
    matched_patterns: set[str] = set()
    kept: list[DiscoveredMediaFile] = []
    excluded: list[Path] = []
    seen_resolved: set[Path] = set()

    skip_dir_low = {d.lower() for d in plan.exclude_dirs}
    for root in plan.directories:
        iterator = root.rglob("*") if plan.recursive else root.iterdir()
        for p in sorted(iterator):
            if plan.recursive and skip_dir_low:
                rel_parents = p.relative_to(root).parts[:-1]
                if any(part.lower() in skip_dir_low for part in rel_parents):
                    continue
            if not p.is_file() or p.name.startswith(".") or p.name.endswith("_original"):
                continue
            if p.suffix.lower() not in want_exts:
                continue
            rp = p.resolve()
            if rp in seen_resolved:
                continue
            seen_resolved.add(rp)

            folder_date = extract_date_str(p.parent.name)
            cand_date = folder_date or extract_date_str(p.name)
            hit_pat = match_exclude_pattern(
                p.name, cand_date, cfg.media.exclude_files, allow_date_scoped=allow_date_scoped
            )
            if hit_pat is not None:
                matched_patterns.add(hit_pat.lower())
                excluded.append(rp)
                continue

            kept.append(
                DiscoveredMediaFile(
                    path=rp,
                    source_root=root,
                    parent_folder_name=p.parent.name,
                    folder_date=folder_date,
                )
            )

    unmatched: list[str] = []
    seen_unmatched: set[str] = set()
    for _, pat in all_Specs:
        if pat.lower() not in matched_patterns and pat not in seen_unmatched:
            unmatched.append(pat)
            seen_unmatched.add(pat)

    return MediaScanResult(
        plan=plan,
        media_files=kept,
        excluded_files=excluded,
        unmatched_exclude_patterns=unmatched,
    )


def find_filename_collisions(by_date: dict[str, list[dict[str, Any]]]) -> dict[str, list[tuple[str, list[Path]]]]:
    """Detect duplicate media basenames landing on the same local date across directories."""
    collisions: dict[str, list[tuple[str, list[Path]]]] = {}
    for date_str, items in by_date.items():
        by_name: dict[str, list[Path]] = defaultdict(list)
        for it in items:
            by_name[it["filename"].lower()].append(it["path"])
        dups = [(paths[0].name, paths) for _, paths in sorted(by_name.items()) if len(paths) > 1]
        if dups:
            collisions[date_str] = dups
    return collisions


def format_source_summary(scan: MediaScanResult) -> str:
    """Format a concise one-line human-readable summary of scanned photo sources."""
    dirs_str = ", ".join(str(d) for d in scan.plan.directories)
    excl_note = f", {len(scan.excluded_files)} excluded" if scan.excluded_files else ""
    if scan.plan.manifest_path is not None:
        return f"{scan.plan.manifest_path.name} -> [{dirs_str}] ({len(scan.media_files)} media files{excl_note})"
    return f"{dirs_str} ({len(scan.media_files)} media files{excl_note})"
