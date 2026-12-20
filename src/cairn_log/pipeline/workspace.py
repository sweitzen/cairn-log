"""
cairn-log :: Trip Workspace Lifecycle & Maintenance Commands
============================================================

Implements the four Tier 3 workspace-management commands:
  - ``init``        : Scaffold a self-contained trip directory under ``trips/<slug>/``
  - ``status``      : Show per-day pipeline progress across GPX, units, descriptions, and maps
  - ``sync-splits`` : Capture manual ``output/<date>/DayXX_YY/`` folder splits into ``trip.yml``
  - ``clean-cache`` : Report or wipe disposable ``.cache/`` map tiles & ORS routes
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig, load_config
from cairn_log.core.descriptions import discover_description_files, parse_description_file
from cairn_log.core.photo_sources import format_source_summary, scan_media_files
from cairn_log.core.yaml_io import dump_yaml_text, load_yaml_file

UNIT_DIR_RE = re.compile(r"^Day(\d+)_(\d+)$", re.IGNORECASE)
ISO_DATE_DIR_RE = re.compile(r"^20\d{2}-\d{2}-\d{2}$")


def _format_bytes(num_bytes: int) -> str:
    """Format a byte count cleanly (KB / MB / GB)."""
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


def _dir_size_and_count(root: Path) -> tuple[int, int]:
    """Return ``(total_bytes, file_count)`` recursively under ``root``."""
    if not root.exists():
        return 0, 0
    total_b = 0
    count = 0
    for p in root.rglob("*"):
        if p.is_file():
            count += 1
            try:
                total_b += p.stat().st_size
            except OSError:
                pass
    return total_b, count


def init_trip_workspace(
    trip_target: str,
    cfg: CairnConfig,
    tz_name: str | None = None,
    tz_label: str | None = None,
    photo_dirs: list[str] | None = None,
    sheet_title: str | None = None,
    clip_min: float | None = None,
    force: bool = False,
) -> Path:
    """Create a new self-contained trip directory under ``trips/<slug>/`` (or an explicit path)."""
    raw_p = Path(trip_target).expanduser()
    if raw_p.is_absolute() or any(sep in trip_target for sep in ("/", "\\")):
        trip_root = raw_p
    else:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", trip_target.strip()).strip("-")
        if not slug:
            raise ValueError(f"Invalid trip slug: '{trip_target}'")
        trip_root = cfg.paths.trips_dir / slug

    if trip_root.exists() and any(trip_root.iterdir()) and not force:
        raise FileExistsError(
            f"Trip workspace already exists and is non-empty: {trip_root.resolve()}\n"
            "(Pass --force to write missing template files without deleting existing data.)"
        )

    for sub in ("gpx", "descriptions", "output"):
        (trip_root / sub).mkdir(parents=True, exist_ok=True)

    eff_tz = tz_name or cfg.trip.timezone_name
    eff_lbl = tz_label if tz_label is not None else cfg.trip.tz_label

    trip_yml = trip_root / "trip.yml"
    if not trip_yml.exists() or force:
        lines = [
            f"# Per-trip configuration overrides for {trip_root.name}",
            "# Only keys that differ from global config.yml need to appear here.",
            "trip:",
            f'  timezone: "{eff_tz}"',
            f'  timezone_label: "{eff_lbl}"' if eff_lbl else "  timezone_label: null",
            "  default_days: null    # null = process all discovered days by default",
            "",
            "story_units:",
            "  manual_splits: {}     # Updated automatically by `cairn sync-splits`",
            "",
        ]
        if clip_min is not None:
            lines.extend([
                "photo_gpx:",
                f"  timeline_clip_to_photos_min: {clip_min:g}",
                "",
            ])
        if sheet_title:
            lines.extend([
                "google_drive:",
                f'  default_sheet_title: "{sheet_title}"',
                "",
            ])
        trip_yml.write_text("\n".join(lines), encoding="utf-8")

    sources_yml = trip_root / "sources.yml"
    if not sources_yml.exists() or force:
        src_lines = [
            "# External master photo directories for this trip (read-only; originals are never modified).",
            '# Windows tip: use unquoted paths, single quotes, or forward slashes (avoid "C:\\Users\\...").',
            "recursive: false",
            "exclude_dirs: [Edited, RAW, Rejects, Trash]",
            '# date_range: ["2026-11-21", "2026-11-29"]',
            "",
            "directories:",
        ]
        if photo_dirs:
            for d in photo_dirs:
                src_lines.append(f"  - {d}")
        else:
            src_lines.append(r"  # - C:\Users\you\Pictures\2026\2026-11-21")
        src_lines.append("")
        sources_yml.write_text("\n".join(src_lines), encoding="utf-8")

    print("=" * 92)
    print(f"CAIRN-LOG :: INITIALIZED TRIP WORKSPACE -> {trip_root}")
    print("=" * 92)
    print(f"  trip.yml      : {trip_yml}")
    print(f"  sources.yml   : {sources_yml}")
    print(f"  gpx/          : {trip_root / 'gpx'}")
    print(f"  descriptions/ : {trip_root / 'descriptions'}")
    print(f"  output/       : {trip_root / 'output'}")
    print("\nNext steps:")
    if not photo_dirs:
        print(f"  1. Add your master photo folder path(s) to {sources_yml}")
    print(f"  2. Copy recorded .gpx tracks into {trip_root / 'gpx'} (or run `python cairn.py synth --all`)")
    print("  3. Run `python cairn.py check` -> `python cairn.py units --all`")
    return trip_root


def run_init(args: argparse.Namespace) -> int:
    """CLI handler for ``cairn init``."""
    base_cfg = load_config(getattr(args, "config", None), trip=None, allow_auto_trip=False)
    init_trip_workspace(
        trip_target=args.name,
        cfg=base_cfg,
        tz_name=args.tz,
        tz_label=args.tz_label,
        photo_dirs=args.photos,
        sheet_title=args.sheet_title,
        clip_min=args.clip_to_photos,
        force=args.force,
    )
    return 0


def run_status(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """CLI handler for ``cairn status`` showing per-day pipeline progress."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))

    ws_label = (
        f"{cfg.trip_root} {'(auto-selected)' if cfg.trip_auto_selected else ''}".strip()
        if cfg.trip_root is not None
        else "legacy data/ + output/ mode"
    )
    print("=" * 96)
    print(f"CAIRN-LOG :: TRIP STATUS  |  {ws_label}")
    print("=" * 96)
    print(f"  Timezone     : {cfg.trip.timezone_name} [{cfg.trip.tz_label}]")
    if cfg.trip_config_path:
        print(f"  Trip config  : {cfg.trip_config_path}")
    print(f"  Global cfg   : {cfg.source_path or '<built-in defaults>'}")

    try:
        scan = scan_media_files(cfg.paths.photos_dir, cfg)
        print(f"  Photos       : {format_source_summary(scan)}")
    except Exception as exc:
        print(f"  Photos       : [NOT READY] {exc.args[0].splitlines()[0]}")

    tl_p = cfg.paths.timeline_json
    if tl_p and tl_p.exists():
        print(f"  Timeline     : {tl_p} ({_format_bytes(tl_p.stat().st_size)})")
    else:
        print(f"  Timeline     : <none> (optional; checked {tl_p})")

    gpx_files = sorted(cfg.paths.gpx_dir.glob("*.gpx")) if cfg.paths.gpx_dir.is_dir() else []
    n_synth = sum(1 for g in gpx_files if g.name.lower().startswith("photo-"))
    n_rec = len(gpx_files) - n_synth
    print(f"  GPX tracks   : {len(gpx_files)} file(s) ({n_rec} recorded, {n_synth} synthesized) in {cfg.paths.gpx_dir}")

    desc_units_by_date: dict[str, set[str]] = {}
    if cfg.paths.descriptions_dir.is_dir():
        for md in discover_description_files(cfg.paths.descriptions_dir):
            try:
                d = parse_description_file(md)
                dk = d.date or md.parent.name
                desc_units_by_date.setdefault(dk, set()).add(d.unit.lower())
            except Exception:
                pass
    total_desc = sum(len(v) for v in desc_units_by_date.values())
    print(f"  Descriptions : {total_desc} unit file(s) in {cfg.paths.descriptions_dir}")

    xlsx_p = cfg.paths.output_xlsx
    xlsx_s = f"{xlsx_p} ({_format_bytes(xlsx_p.stat().st_size)})" if xlsx_p.is_file() else "<not generated>"
    snap_p = cfg.paths.output_dir / "_resolved_config.yml"
    snap_s = str(snap_p) if snap_p.is_file() else "<not saved yet>"
    print(f"  Excel book   : {xlsx_s}")
    print(f"  Config snap  : {snap_s}")

    out_root = cfg.paths.output_dir
    day_dirs = (
        sorted(p for p in out_root.iterdir() if p.is_dir() and ISO_DATE_DIR_RE.match(p.name))
        if out_root.is_dir()
        else []
    )

    if day_dirs:
        print("\nEXPORTED DAYS UNDER OUTPUT/")
        hdr = f"{'Date':<12} {'Units':>6} {'Items':>6} {'Descs':>7} {'Review':>8} {'Maps':>6} {'onX GPX':>8} {'ManualSplit':>12}"
        print(hdr)
        print("-" * len(hdr))
        for ddir in day_dirs:
            d_str = ddir.name
            u_dirs = sorted(c for c in ddir.iterdir() if c.is_dir() and UNIT_DIR_RE.match(c.name))
            n_items = sum(
                1
                for u in u_dirs
                for f in u.iterdir()
                if f.is_file() and f.suffix.lower() in cfg.media.all_media_exts
            )
            n_desc = len(desc_units_by_date.get(d_str, set()))
            rev_dir = ddir / cfg.paths.review_subdir if cfg.paths.review_subdir else ddir
            rev_mds = len(list(rev_dir.glob("*_descriptions.md"))) if rev_dir.is_dir() else 0
            maps_dir = ddir / cfg.maps.output_subdir if cfg.maps.output_subdir else ddir
            n_maps = len(list(maps_dir.glob("*_map.jpg"))) if maps_dir.is_dir() else 0
            n_onx = len(list(maps_dir.glob("*_annotated.gpx"))) if maps_dir.is_dir() else 0
            has_manual = "YES" if d_str in cfg.story_units.manual_splits else "-"
            print(
                f"{d_str:<12} {len(u_dirs):>6} {n_items:>6} {f'{n_desc}/{len(u_dirs)}':>7} "
                f"{rev_mds:>8} {n_maps:>6} {n_onx:>8} {has_manual:>12}"
            )
    else:
        print("\nNo exported day folders under output/ yet (run `python cairn.py units --all`).")

    return 0


def run_sync_splits(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Capture manual ``output/<date>/DayXX_YY/`` unit starts into ``trip.yml`` (``story_units.manual_splits``)."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))

    out_root = cfg.paths.output_dir
    if not out_root.is_dir():
        raise FileNotFoundError(
            f"Output directory not found: {out_root.resolve()}. Run `python cairn.py units` first."
        )

    all_day_dirs = sorted(
        p for p in out_root.iterdir() if p.is_dir() and ISO_DATE_DIR_RE.match(p.name)
    )
    if not all_day_dirs:
        print(f"No exported YYYY-MM-DD folders found under {out_root}.")
        return 1

    want_dates = set(args.day or [])
    if want_dates and not args.all:
        by_num = {str(i): d.name for i, d in enumerate(all_day_dirs, start=1)}
        resolved_want = {by_num.get(s.lstrip("0") or "0", s) for s in want_dates}
        target_dirs = [d for d in all_day_dirs if d.name in resolved_want]
    else:
        target_dirs = all_day_dirs

    captured: dict[str, list[str]] = {}
    for ddir in target_dirs:
        u_dirs = []
        for child in ddir.iterdir():
            if child.is_dir():
                m = UNIT_DIR_RE.match(child.name)
                if m:
                    u_dirs.append((int(m.group(1)), int(m.group(2)), child))
        u_dirs.sort(key=lambda t: (t[0], t[1]))
        if len(u_dirs) < 2:
            captured[ddir.name] = []
            continue

        starts: list[str] = []
        for _, _, udir in u_dirs[1:]:
            media_files = sorted(
                p.name
                for p in udir.iterdir()
                if p.is_file() and (not p.name.endswith("_original")) and p.suffix.lower() in cfg.media.all_media_exts
            )
            if media_files:
                starts.append(media_files[0])
        captured[ddir.name] = starts

    print("=" * 92)
    print(f"CAIRN-LOG :: SYNC MANUAL SPLITS FROM OUTPUT  (dry_run={args.dry_run})")
    print("=" * 92)
    for d_str, starts in captured.items():
        print(f"  {d_str}: {len(starts) + 1} unit(s) -> {len(starts)} split boundary start(s)")
        for idx, fn in enumerate(starts, start=2):
            print(f"    Unit {idx:02d} starts at: {fn}")

    target_yaml: Path | None = args.target_config
    if target_yaml is None:
        if cfg.trip_root is not None:
            target_yaml = cfg.trip_config_path or (cfg.trip_root / "trip.yml")
        else:
            target_yaml = cfg.source_path or Path("config.yml")

    if args.dry_run:
        print(f"\n[DRY-RUN] Would update story_units.manual_splits in: {target_yaml}")
        print("\nYAML preview:")
        print(dump_yaml_text({"story_units": {"manual_splits": captured}}))
        return 0

    existing: dict[str, Any] = {}
    if target_yaml.is_file():
        loaded = load_yaml_file(target_yaml)
        if isinstance(loaded, dict):
            existing = loaded

    su_sec = existing.get("story_units")
    if not isinstance(su_sec, dict):
        su_sec = {}
        existing["story_units"] = su_sec
    ms_sec = su_sec.get("manual_splits")
    if not isinstance(ms_sec, dict):
        ms_sec = {}
    ms_sec.update(captured)
    su_sec["manual_splits"] = ms_sec

    target_yaml.parent.mkdir(parents=True, exist_ok=True)
    target_yaml.write_text(dump_yaml_text(existing), encoding="utf-8")
    print(f"\n[OK] Updated story_units.manual_splits in -> {target_yaml}")
    return 0


def run_clean_cache(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Inspect or remove disposable cached map tiles and/or OpenRouteService routes."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=None, allow_auto_trip=False)

    targets: list[tuple[str, Path]] = []
    if args.what in ("all", "tiles"):
        targets.append(("map_tiles", cfg.maps.tile_cache_dir))
    if args.what in ("all", "routes"):
        targets.append(("ors_routes", cfg.photo_gpx.cache_dir))

    print("=" * 84)
    print(f"CAIRN-LOG :: CACHE MAINTENANCE  (target={args.what}, dry_run={args.dry_run})")
    print("=" * 84)

    grand_bytes = 0
    grand_files = 0
    for label, path in targets:
        sz, cnt = _dir_size_and_count(path)
        grand_bytes += sz
        grand_files += cnt
        status = "exists" if path.exists() else "empty"
        print(f"  {label:<12} : {path}  [{cnt:,} file(s), {_format_bytes(sz)}] ({status})")
        if (not args.dry_run) and args.yes and path.exists():
            shutil.rmtree(path)
            print(f"    [CLEANED] Removed {path}")

    if args.dry_run or not args.yes:
        print(f"\nTotal cached : {grand_files:,} file(s), {_format_bytes(grand_bytes)}")
        if grand_files > 0 and not args.yes:
            print("Pass --yes to delete these disposable caches (safe to regenerate anytime).")
    return 0
