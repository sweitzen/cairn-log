"""
cairn-log :: Trip Workspace Lifecycle, Status & Cache Hygiene (`workspace.py`)
==============================================================================

Implements ``cairn init``, ``cairn status``, and ``cairn clean-cache``.
Bootstraps portable 3-tier ``shared/`` and ``trips/<slug>/`` workspaces using
strictly generic placeholder values, inspects global SQLite and trip build
readiness, and purges tile/DEM/GNIS/ORS caches safely.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import shutil

from cairn_log.config import (
    CairnConfig,
    discover_trips_in_dir,
    load_config,
)
from cairn_log.core.descriptions import discover_description_files
from cairn_log.core.gpx_io import format_gpx_provenance, load_gpx_dir_resolved
from cairn_log.core.pack_state import resolve_energy_snapshot_path
from cairn_log.core.photo_sources import resolve_photo_sources
from cairn_log.core.summaries import discover_day_summary_files, find_trip_summary_file
from cairn_log.core.telemetry_db import read_telemetry_db_stats, utc_ms_to_iso
from cairn_log.core.telemetry_slices import WEATHER_SLICE_FILENAME
from cairn_log.domain.constants import ISO_DATE_RE
from cairn_log.domain.geo import extract_date_str

SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _yaml_quote(text: str) -> str:
    """Return a YAML-1.2-safe double-quoted string scalar escaping quotes, backslashes, and newlines."""
    return json.dumps(str(text), ensure_ascii=False)


def _validate_iso_date_arg(raw_date: str | None, flag_name: str) -> str | None:
    """Validate an optional ``YYYY-MM-DD`` CLI date flag as a real Gregorian date."""
    if raw_date is None:
        return None
    cleaned = str(raw_date).strip()
    if not cleaned:
        return None
    if not ISO_DATE_RE.match(cleaned) or extract_date_str(cleaned) != cleaned:
        raise ValueError(f"Invalid {flag_name} {raw_date!r}: expected a valid YYYY-MM-DD calendar date.")
    return cleaned


def _write_if_allowed(path: Path, content: str, *, overwrite: bool) -> str:
    """Write ``content`` to ``path`` when missing or ``overwrite=True``, returning status label."""
    existed = path.exists()
    if existed and not overwrite:
        return "kept"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return "overwritten" if existed else "created"


def _bootstrap_shared_templates(shared_dir: Path) -> list[Path]:
    """Create starter gitignored ``shared/*.yml`` configuration files when absent."""
    shared_dir.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []

    templates: dict[str, str] = {
        "user.yml": (
            "# Workstation & personal overrides (gitignored; sits between config.yml and trip.yml)\n"
            "trip:\n"
            "  timezone: \"UTC\"\n"
            "  fallback_utc_offset_hours: 0.0\n"
            "paths:\n"
            "  exiftool_path: null\n"
            "weather:\n"
            "  export_timezone: \"UTC\"\n"
            "  fallback_utc_offset_hours: 0.0\n"
            "biometrics:\n"
            "  libreview:\n"
            "    home_timezone: \"UTC\"\n"
            "    fallback_utc_offset_hours: 0.0\n"
        ),
        "athlete_profile.yml": (
            "# Personal athlete baseline for metabolic modeling (gitignored)\n"
            "body_weight_lb: 170.0\n"
            "height_in: 70.0\n"
            "age: 35\n"
            "sex: \"male\"\n"
            "rmr_kcal_day: null\n"
            "vo2_max: null\n"
        ),
        "food_catalog.yml": (
            "# Reusable backcountry ration catalog (gitignored)\n"
            "items:\n"
            "  trail_meal_pouch:\n"
            "    label: \"Freeze-Dried Trail Meal Pouch\"\n"
            "    gross_g: 163.0\n"
            "    net_g: 145.0\n"
            "    kcal: 650\n"
            "    carbs_g: 82.0\n"
            "    fat_g: 22.0\n"
            "    protein_g: 28.0\n"
            "    sodium_mg: 580.0\n"
            "    caffeine_mg: 0.0\n"
            "    water_mix_ml: 350.0\n"
            "  energy_bar:\n"
            "    label: \"Oat & Nut Energy Bar\"\n"
            "    gross_g: 71.0\n"
            "    net_g: 68.0\n"
            "    kcal: 260\n"
            "    carbs_g: 42.0\n"
            "    fat_g: 8.0\n"
            "    protein_g: 10.0\n"
            "    sodium_mg: 190.0\n"
            "    caffeine_mg: 0.0\n"
            "    water_mix_ml: 0.0\n"
        ),
        "timezone_windows.yml": (
            "# Travel timezone windows for naive-local sensor exports such as LibreView CGM (gitignored)\n"
            "timezone_windows: []\n"
        ),
    }

    for filename, body in templates.items():
        dest = shared_dir / filename
        if not dest.exists():
            dest.write_text(body, encoding="utf-8")
            created.append(dest)
    return created


def add_init_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI arguments for ``cairn init``."""
    parser.add_argument("slug", help="Trip workspace slug under trips/<slug>/ (e.g. 2026-10_canyon-loop).")
    parser.add_argument("--title", default=None, help="Human-readable trip title comment/sheet title for trip.yml.")
    parser.add_argument("--timezone", default="UTC", help="IANA timezone for local day slicing (default: UTC).")
    parser.add_argument("--timezone-label", default=None, help="Optional fixed timezone abbreviation for trip.yml (e.g. MDT or MST).")
    parser.add_argument("--fallback-utc-offset", type=float, default=None, help="Fixed UTC offset in hours when host tzdata is unavailable.")
    parser.add_argument("--start-date", default=None, help="Optional inclusive start date (YYYY-MM-DD) for sources.yml.")
    parser.add_argument("--end-date", default=None, help="Optional inclusive end date (YYYY-MM-DD) for sources.yml.")
    parser.add_argument("--source-folder", action="append", default=None, help="External photo source directory for sources.yml.")
    parser.add_argument("--trips-dir", type=Path, default=None, help="Override parent directory for trip workspaces.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Initialize missing template files inside an existing non-empty trip directory without overwriting existing YAML.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing trip.yml, sources.yml, fuel_log.yml, and field_notes.md templates.",
    )


def run_init(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Bootstrap ``trips/<slug>/`` and missing ``shared/*.yml`` starter templates."""
    slug = str(args.slug).strip()
    if not SLUG_RE.match(slug):
        raise ValueError(f"Invalid trip slug {slug!r}: use letters, digits, '.', '_', or '-'.")

    trips_dir = Path(args.trips_dir).resolve() if args.trips_dir else cfg.paths.trips_dir
    trip_dir = trips_dir / slug
    if trip_dir.exists() and any(trip_dir.iterdir()) and not (args.force or args.overwrite):
        raise FileExistsError(
            f"Trip directory already exists and is non-empty: {trip_dir} "
            "(pass --force to populate missing templates or --overwrite to replace existing templates)."
        )

    raw_title = args.title if args.title is not None else slug.replace("_", " ").replace("-", " ").title()
    title = " ".join(str(raw_title).splitlines()).strip() or slug
    tz_name = " ".join(str(args.timezone or "UTC").splitlines()).strip() or "UTC"
    start_d = _validate_iso_date_arg(args.start_date, "--start-date")
    end_d = _validate_iso_date_arg(args.end_date, "--end-date")
    if start_d and end_d and start_d > end_d:
        raise ValueError(f"--start-date ({start_d}) cannot be after --end-date ({end_d}).")

    tz_extra_lines = ""
    if args.fallback_utc_offset is not None:
        fb_val = float(args.fallback_utc_offset)
        if not math.isfinite(fb_val) or not (-24.0 < fb_val < 24.0):
            raise ValueError(f"--fallback-utc-offset must be strictly between -24 and +24 hours, got {fb_val!r}.")
        tz_extra_lines += f"  fallback_utc_offset_hours: {fb_val}\n"

    for sub in ("gpx", "weather", "biometrics", "energy", "descriptions", "output"):
        (trip_dir / sub).mkdir(parents=True, exist_ok=True)
    if args.timezone_label:
        tz_lbl_clean = " ".join(str(args.timezone_label).splitlines()).strip()
        if tz_lbl_clean:
            tz_extra_lines += f"  timezone_label: {_yaml_quote(tz_lbl_clean)}\n"
    trip_yml = (
        f"# Trip-specific overrides for {slug} ({title})\n"
        "trip:\n"
        f"  timezone: {_yaml_quote(tz_name)}\n"
        f"{tz_extra_lines}"
        "excel_upload:\n"
        f"  drive_sheet_title: {_yaml_quote(f'{title} GPX Tracks')}\n"
    )

    folders = args.source_folder or []
    dr_block = ""
    if start_d or end_d:
        s_val = _yaml_quote(start_d) if start_d else "null"
        e_val = _yaml_quote(end_d) if end_d else "null"
        dr_block = f"date_range: [{s_val}, {e_val}]\n"

    if folders:
        src_lines = ["directories:"]
        for folder in folders:
            src_lines.append(f"  - {_yaml_quote(Path(folder).as_posix())}")
        sources_yml = f"# External master photo & video sources for {slug}\n{dr_block}" + "\n".join(src_lines) + "\n"
    else:
        sources_yml = (
            f"# External master photo & video sources for {slug}\n"
            f"{dr_block}"
            "directories: []\n"
            "# Example:\n"
            "#   - \"/mnt/nas/photos/2026/trip-camera\"\n"
        )

    fuel_yml = (
        f"# Pack mass & ration ledger for {slug}\n"
        "pack:\n"
        "  base_weight_lb: 18.0\n"
        "  food_container_lb: 0.5\n"
        "  initial_water_l: 2.0\n"
        "days: {}\n"
        "scenarios: {}\n"
    )
    notes_md = (
        f"# Field Notes — {title}\n\n"
        "## Trip Notes\n\n"
        "<!-- Add trip-wide gear, permit, or route notes here. -->\n"
    )

    overwrite = bool(args.overwrite)
    statuses = {
        "trip.yml": _write_if_allowed(trip_dir / "trip.yml", trip_yml, overwrite=overwrite),
        "sources.yml": _write_if_allowed(trip_dir / "sources.yml", sources_yml, overwrite=overwrite),
        "fuel_log.yml": _write_if_allowed(trip_dir / "fuel_log.yml", fuel_yml, overwrite=overwrite),
        "field_notes.md": _write_if_allowed(trip_dir / "field_notes.md", notes_md, overwrite=overwrite),
    }
    shared_created = _bootstrap_shared_templates(cfg.paths.shared_dir)

    print(f"Initialized trip workspace: {trip_dir}")
    for fname, st in statuses.items():
        print(f"  {fname:<18s} : {st}")
    if shared_created:
        print(f"  shared templates   : {', '.join(p.name for p in shared_created)}")
    return 0


def add_status_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI arguments for ``cairn status``."""
    parser.add_argument("--trips-dir", type=Path, default=None, help="Override parent directory scanned for trips.")


def _describe_photo_sources(t_cfg: CairnConfig) -> str:
    """Summarize configured ``sources.yml`` directories without failing when unconfigured or offline."""
    try:
        plan = resolve_photo_sources(t_cfg.paths.photos_dir)
        rec_note = " (recursive)" if plan.recursive else ""
        return f"{len(plan.directories)} directory(ies) configured{rec_note}"
    except (FileNotFoundError, ValueError) as exc:
        first_line = (str(exc).splitlines() or [type(exc).__name__])[0]
        if "no 'directories:' entries" in first_line:
            return "0 directories configured (edit sources.yml)"
        return f"unavailable ({first_line})"


def _print_trip_status(t_cfg: CairnConfig) -> None:
    """Print build & archival readiness summary for a single resolved ``CairnConfig``."""
    slug = t_cfg.trip_slug or (t_cfg.trip_root.name if t_cfg.trip_root else "workspace")
    tracks = load_gpx_dir_resolved(t_cfg.paths.gpx_dir, t_cfg)
    prov = ", ".join(sorted({format_gpx_provenance(t) for t in tracks})) if tracks else "none"
    photo_status = _describe_photo_sources(t_cfg)

    wx_slice = t_cfg.paths.weather_dir / WEATHER_SLICE_FILENAME
    if not t_cfg.weather.enabled:
        wx_tier = "disabled"
    elif wx_slice.is_file():
        wx_tier = "trip-slice"
    elif t_cfg.paths.shared_telemetry_db.is_file():
        wx_tier = "sqlite"
    else:
        wx_tier = "none"

    bio_has_slice = any(t_cfg.paths.biometrics_dir.glob("biometrics_*.csv"))
    if not t_cfg.biometrics.enabled:
        bio_tier = "disabled"
    elif bio_has_slice:
        bio_tier = "trip-slice"
    elif t_cfg.paths.shared_telemetry_db.is_file():
        bio_tier = "sqlite"
    else:
        bio_tier = "none"

    en_snap = resolve_energy_snapshot_path(t_cfg)
    if not t_cfg.energy.enabled:
        en_status = "disabled"
    elif en_snap and t_cfg.trip_root and en_snap.is_relative_to(t_cfg.trip_root):
        en_status = en_snap.relative_to(t_cfg.trip_root).as_posix()
    else:
        en_status = "present" if en_snap else "none"

    lock_file = (t_cfg.trip_root / "trip.lock.yml") if t_cfg.trip_root else None
    lock_status = "present" if (lock_file and lock_file.is_file()) else "none"

    desc_files = discover_description_files(t_cfg.paths.descriptions_dir)
    day_sums = discover_day_summary_files(t_cfg.paths.descriptions_dir)
    has_trip_sum = find_trip_summary_file(t_cfg.paths.descriptions_dir) is not None

    unit_dirs = sorted(t_cfg.paths.output_dir.glob("20??-??-??/Day??_??")) if t_cfg.paths.output_dir.is_dir() else []
    map_files = sorted(t_cfg.paths.output_dir.glob(f"20??-??-??/{t_cfg.maps.output_subdir}/*.jpg")) if t_cfg.paths.output_dir.is_dir() else []
    journal_idx = t_cfg.paths.output_dir / t_cfg.journal.output_subdir / "index.html"

    print(f"\nTrip: {slug} (tz={t_cfg.trip.timezone})")
    print(f"  root          : {t_cfg.trip_root}")
    print(f"  gpx           : {len(tracks)} day(s) ({prov})")
    print(f"  photo sources : {photo_status}")
    print(f"  telemetry     : weather={wx_tier}, biometrics={bio_tier}, energy_snapshot={en_status}, trip.lock={lock_status}")
    print(f"  narratives    : {len(desc_files)} unit description(s), {len(day_sums)} day summary(ies), trip_summary={'yes' if has_trip_sum else 'no'}")
    print(f"  output        : {len(unit_dirs)} story unit folder(s), {len(map_files)} map card(s), journal={'ready' if journal_idx.is_file() else 'not built'}")


def run_status(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Inspect ``shared/telemetry.sqlite`` and all discovered (or selected) trip workspaces."""
    db_stats = read_telemetry_db_stats(cfg.paths.shared_telemetry_db)
    print("=== cairn-log Workspace Status ===")
    if db_stats.exists:
        wx_span = (
            f"{utc_ms_to_iso(db_stats.weather_min_ms)} .. {utc_ms_to_iso(db_stats.weather_max_ms)}"
            if db_stats.weather_min_ms is not None and db_stats.weather_max_ms is not None
            else "empty"
        )
        print(
            f"SQLite Store    : {db_stats.db_path} (v{db_stats.schema_version}, "
            f"{db_stats.ingest_count} ingested file(s))"
        )
        print(f"  weather       : {db_stats.weather_row_count:,} row(s) across {list(db_stats.weather_devices)} ({wx_span})")
        print(
            f"  biometrics    : {db_stats.bio_step_rows:,} step row(s), {db_stats.bio_sample_rows:,} sample(s), "
            f"{db_stats.bio_sleep_rows:,} sleep row(s), {db_stats.bio_activity_rows:,} activity(ies) "
            f"sources={list(db_stats.bio_sources)}"
        )
    else:
        print(f"SQLite Store    : {db_stats.db_path} (not initialized — run 'cairn ingest' to import telemetry)")

    if cfg.trip_root is not None and not args.trips_dir:
        _print_trip_status(cfg)
        return 0

    trips_dir = Path(args.trips_dir).resolve() if args.trips_dir else cfg.paths.trips_dir
    discovered = discover_trips_in_dir(trips_dir)
    if not discovered:
        print(f"\nNo trip workspaces found under {trips_dir} (run 'cairn init <slug>' to create one).")
        return 0

    for t_dir in discovered:
        try:
            t_cfg = load_config(cfg.source_path, trip=str(t_dir), allow_auto_trip=False, require_trip=True)
            _print_trip_status(t_cfg)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            first_line = (str(exc).splitlines() or [type(exc).__name__])[0]
            print(f"\nTrip: {t_dir.name} [CONFIG ERROR: {first_line}]")
    return 0


def add_clean_cache_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI arguments for ``cairn clean-cache``."""
    parser.add_argument("--tiles", action="store_true", help="Purge cached slippy-map basemap PNG tiles.")
    parser.add_argument("--dem", action="store_true", help="Purge cached USGS 3DEP 10 m DEM GeoTIFF grids.")
    parser.add_argument("--gnis", action="store_true", help="Purge cached USGS GNIS geographic feature JSON files.")
    parser.add_argument("--ors", action="store_true", help="Purge cached OpenRouteService routed leg JSON files.")
    parser.add_argument("--all", action="store_true", help="Purge all cache subdirectories.")
    parser.add_argument("--dry-run", action="store_true", help="Report cached files and byte totals without deleting.")


def _assert_safe_cache_dir(target: Path, cfg: CairnConfig) -> Path:
    """Verify ``target`` is a dedicated cache subdirectory and not a workspace, home, or root directory."""
    resolved = target.resolve()
    if resolved.parent == resolved:
        raise ValueError(f"Refusing to purge filesystem root directory: {resolved}")
    protected: set[Path] = {
        cfg.repo_root.resolve(),
        cfg.paths.trips_dir.resolve(),
        cfg.paths.shared_dir.resolve(),
        Path.home().resolve(),
    }
    if cfg.trip_root is not None:
        protected.update({
            cfg.trip_root.resolve(),
            cfg.paths.gpx_dir.resolve(),
            cfg.paths.descriptions_dir.resolve(),
            cfg.paths.weather_dir.resolve(),
            cfg.paths.biometrics_dir.resolve(),
            cfg.paths.energy_dir.resolve(),
        })
    for prot in protected:
        if resolved == prot or resolved in prot.parents:
            raise ValueError(f"Refusing to purge unsafe non-cache directory: {resolved}")
    return resolved


def run_clean_cache(args: argparse.Namespace, cfg: CairnConfig) -> int:
    """Delete selected shared/local tile, DEM, GNIS, and ORS caches."""
    select_all = bool(args.all or not (args.tiles or args.dem or args.gnis or args.ors))
    tile_root = cfg.maps.tile_cache_dir
    dem_dir = tile_root / "3dep_dem"
    gnis_dir = tile_root / "gnis"
    ors_dir = cfg.photo_gpx.cache_dir

    if args.tiles or select_all:
        _assert_safe_cache_dir(tile_root, cfg)
    if args.dem:
        _assert_safe_cache_dir(dem_dir, cfg)
    if args.gnis:
        _assert_safe_cache_dir(gnis_dir, cfg)
    if args.ors or select_all:
        _assert_safe_cache_dir(ors_dir, cfg)

    total_files = 0
    if args.tiles and not select_all and tile_root.is_dir():
        tile_pngs = [
            p for p in tile_root.rglob("*")
            if p.is_file() and dem_dir not in p.parents and gnis_dir not in p.parents
        ]
        n_bytes = sum(p.stat().st_size for p in tile_pngs)
        total_files += len(tile_pngs)
        if tile_pngs:
            if not args.dry_run:
                for p in tile_pngs:
                    p.unlink()
            verb = "Would remove" if args.dry_run else "Removed"
            print(f"{verb} tiles : {len(tile_pngs):,} file(s) ({n_bytes / (1024 * 1024):.2f} MB) at {tile_root}")

    targets: list[tuple[str, Path]] = []
    if select_all:
        targets.extend([("tiles+dem+gnis", tile_root), ("ors", ors_dir)])
    else:
        if args.dem:
            targets.append(("dem", dem_dir))
        if args.gnis:
            targets.append(("gnis", gnis_dir))
        if args.ors:
            targets.append(("ors", ors_dir))

    seen: set[Path] = set()
    for label, folder in targets:
        resolved = _assert_safe_cache_dir(folder, cfg)
        if resolved in seen or not resolved.exists():
            continue
        seen.add(resolved)
        files = [p for p in resolved.rglob("*") if p.is_file()]
        n_bytes = sum(p.stat().st_size for p in files)
        total_files += len(files)
        verb = "Would remove" if args.dry_run else "Removed"
        if not args.dry_run:
            shutil.rmtree(resolved)
        print(f"{verb} {label:<14s}: {len(files):,} file(s) ({n_bytes / (1024 * 1024):.2f} MB) at {resolved}")

    if total_files == 0:
        print("Cache directories are already clean.")
    return 0
