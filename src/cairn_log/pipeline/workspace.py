"""
cairn-log :: Trip Workspace Lifecycle & Maintenance Commands
============================================================

Implements the four workspace-management subcommands wired into ``cairn``:
  - ``init``: scaffold a self-contained trip workspace under ``trips/<slug>/``
  - ``status``: print per-trip inventory, telemetry coverage, and day progress
  - ``sync-splits``: capture manual ``output/`` splits and culled exclusions
    into ``trip.yml``
  - ``clean-cache``: inspect or remove disposable ``.cache/`` tiles and routes
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig, load_config
from cairn_log.core.descriptions import discover_description_files, parse_description_file
from cairn_log.core.field_notes import FIELD_NOTES_TEMPLATE, load_field_notes
from cairn_log.core.gpx_io import format_gpx_provenance, load_gpx_dir_resolved
from cairn_log.core.telemetry_db import read_telemetry_db_stats
from cairn_log.core.biometrics import analyze_trip_biometrics, resolve_biometrics_store
from cairn_log.core.energy import FUEL_LOG_TEMPLATE, RESOLVED_ENERGY_SNAPSHOT_FILENAME, analyze_trip_energy
from cairn_log.core.weather import analyze_trip_weather, resolve_sensor_files
from cairn_log.core.summaries import (
    discover_day_summary_files,
    find_trip_summary_file,
    parse_day_summary_file,
    parse_trip_summary_file,
)
from cairn_log.core.media_io import extract_media_item
from cairn_log.core.photo_sources import format_source_summary, in_date_range, match_exclude_pattern, scan_media_files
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
    with_notes: bool = False,
    with_fuel_log: bool = False,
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
            "media:",
            "  exclude_files: []     # Filenames or globs to skip (or capture via `cairn sync-splits --with-excludes`)",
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

    field_notes_path = trip_root / "field_notes.md"
    if with_notes and (not field_notes_path.exists() or force):
        field_notes_path.write_text(FIELD_NOTES_TEMPLATE, encoding="utf-8")

    fuel_log_path = trip_root / "fuel_log.yml"
    if with_fuel_log and (not fuel_log_path.exists() or force):
        fuel_log_path.write_text(FUEL_LOG_TEMPLATE, encoding="utf-8")

    print("=" * 92)
    print(f"CAIRN-LOG :: INITIALIZED TRIP WORKSPACE -> {trip_root}")
    print("=" * 92)
    print(f"  trip.yml      : {trip_yml}")
    print(f"  sources.yml   : {sources_yml}")
    if with_notes:
        print(f"  field_notes   : {field_notes_path}")
    if with_fuel_log:
        print(f"  fuel_log      : {fuel_log_path}")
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
        with_notes=bool(getattr(args, "with_notes", False)),
        with_fuel_log=bool(getattr(args, "with_fuel_log", False)),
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
        if cfg.media.exclude_files:
            unm = f" ({len(scan.unmatched_exclude_patterns)} unmatched)" if scan.unmatched_exclude_patterns else ""
            print(
                f"  Exclusions   : {len(cfg.media.exclude_files)} pattern(s) in media.exclude_files "
                f"-> {len(scan.excluded_files)} file(s) skipped{unm}"
            )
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
    resolved_gpx_days = load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg, tolerate_errors=True) if gpx_files else []
    spliced_notes = [
        f"{g['date_local']}: {format_gpx_provenance(g)}"
        for g in resolved_gpx_days
        if g.get("spliced_sources")
    ]
    splice_s = f" | spliced: {'; '.join(spliced_notes)}" if spliced_notes else ""
    print(
        f"  GPX tracks   : {len(gpx_files)} file(s) -> {len(resolved_gpx_days)} resolved day(s) "
        f"({n_rec} recorded, {n_synth} synthesized) in {cfg.paths.gpx_dir}{splice_s}"
    )

    desc_units_by_date: dict[str, set[str]] = {}
    if cfg.paths.descriptions_dir.is_dir():
        for md in discover_description_files(cfg.paths.descriptions_dir):
            try:
                d = parse_description_file(md)
                dk = d.date or md.parent.name
                desc_units_by_date.setdefault(dk, set()).add(d.unit.lower())
            except (OSError, ValueError):
                pass
    total_desc = sum(len(v) for v in desc_units_by_date.values())
    print(f"  Descriptions : {total_desc} unit file(s) in {cfg.paths.descriptions_dir}")

    day_summary_dates: set[str] = set()
    day_summary_count = 0
    for sm in discover_day_summary_files(cfg.paths.descriptions_dir):
        day_summary_count += 1
        try:
            ds = parse_day_summary_file(sm)
            dk = ds.date or sm.parent.name
            if dk:
                day_summary_dates.add(dk)
        except (OSError, ValueError):
            pass
    trip_sum_path = find_trip_summary_file(cfg.paths.descriptions_dir)
    sum_parts: list[str] = []
    if trip_sum_path is not None:
        try:
            ts = parse_trip_summary_file(trip_sum_path)
            sec_bits = [lbl for lbl, val in (("Intro", ts.intro), ("Outro", ts.outro)) if val]
            sec_s = f" ({' + '.join(sec_bits)})" if sec_bits else " (empty)"
        except (OSError, ValueError):
            sec_s = " (parse error)"
        sum_parts.append(f"{trip_sum_path.name}{sec_s}")
    if day_summary_count:
        sum_parts.append(f"{day_summary_count} day summary file(s)")
    print(f"  Summaries    : {', '.join(sum_parts) if sum_parts else '<none> (optional)'}")

    fn_doc = load_field_notes(cfg.paths.field_notes, cfg.trip.tz)
    if fn_doc is not None:
        priv_s = f", {fn_doc.private_count} private" if fn_doc.private_count else ""
        print(
            f"  Field notes  : {fn_doc.source_path} "
            f"({fn_doc.total_count} note(s) across {len(fn_doc.dates)} day(s){priv_s})"
        )
    else:
        print("  Field notes  : <none> (optional)")

    tdb_stats = read_telemetry_db_stats(cfg.paths.telemetry_db)
    if tdb_stats.exists:
        tdb_parts: list[str] = []
        if tdb_stats.weather_row_count:
            tdb_parts.append(f"weather: {tdb_stats.weather_device_count} dev, {tdb_stats.weather_row_count:,} rows")
        bio_total = (
            tdb_stats.bio_step_rows
            + tdb_stats.bio_sample_rows
            + tdb_stats.bio_sleep_rows
            + tdb_stats.bio_activity_rows
            + tdb_stats.bio_daily_rows
        )
        if bio_total:
            b_bits = [f"{tdb_stats.bio_source_count} src"]
            if tdb_stats.bio_step_rows:
                b_bits.append(f"{tdb_stats.bio_step_rows:,} step intervals")
            if tdb_stats.bio_sample_rows:
                b_bits.append(f"{tdb_stats.bio_sample_rows:,} samples")
            tdb_parts.append(f"biometrics: {', '.join(b_bits)}")
        detail_s = " | ".join(tdb_parts) if tdb_parts else "empty"
        print(
            f"  Telemetry DB : {tdb_stats.path} ({_format_bytes(tdb_stats.size_bytes)}, "
            f"v{tdb_stats.schema_version} {tdb_stats.journal_mode} | {detail_s})"
        )
    else:
        print(f"  Telemetry DB : <none> (optional; checked {cfg.paths.telemetry_db})")

    w_sources = resolve_sensor_files(cfg)
    if w_sources:
        w_bits = [
            f"{s.config.id.upper()} ({s.scope})"
            if s.scope == "sqlite"
            else f"{s.config.id.upper()}={s.path.name} ({s.scope})"
            for s in w_sources
        ]
        w_log_p = cfg.paths.output_dir / "weather_log.md"
        w_chart_p = cfg.paths.output_dir / "weather_chart.png"
        art_bits = []
        if w_log_p.is_file():
            art_bits.append("weather_log.md")
        if w_chart_p.is_file():
            art_bits.append("weather_chart.png")
        w_rep = analyze_trip_weather(cfg, gpx_tracks=resolved_gpx_days) if resolved_gpx_days else None
        cov_s = ""
        if w_rep is not None:
            mins = min(st.sample_count for st in w_rep.trip_extremes.values())
            cal_s = (
                f", cal {w_rep.calibration.median_dt_f:+.2f}°F/{w_rep.calibration.median_drh_pct:+.2f}%"
                if w_rep.calibration is not None
                else ""
            )
            cov_s = f" | {mins:,} trip min{cal_s}"
        art_s = f" | outputs: {', '.join(art_bits)}" if art_bits else ""
        print(f"  Weather      : {', '.join(w_bits)}{cov_s}{art_s}")
    else:
        print("  Weather      : <none> (optional)")

    b_store = resolve_biometrics_store(cfg)
    b_rep = None
    if b_store is not None:
        b_rep = analyze_trip_biometrics(cfg, gpx_tracks=resolved_gpx_days) if resolved_gpx_days else None
        b_log_p = cfg.paths.output_dir / "biometrics_log.md"
        b_chart_p = cfg.paths.output_dir / "biometrics_chart.png"
        b_arts = [n for n, p in (("biometrics_log.md", b_log_p), ("biometrics_chart.png", b_chart_p)) if p.is_file()]
        b_art_s = f" | outputs: {', '.join(b_arts)}" if b_arts else ""
        if b_rep is not None:
            days_cov = sum(
                1
                for d in b_rep.days
                if d.day_total_steps > 0 or d.hr_sample_count > 0 or d.glucose_sample_count > 0
            )
            cgm_s = f", {len(b_rep.resolved_glucose):,} CGM" if b_rep.resolved_glucose else ""
            print(
                f"  Biometrics   : {days_cov}/{len(b_rep.days)} day(s) ({b_store.scope} | "
                f"{', '.join(b_rep.sources_used)}; {b_rep.total_trip_steps:,} steps, "
                f"{len(b_rep.resolved_hr):,} HR{cgm_s}, {len(b_rep.resolved_sleep):,} sleep){b_art_s}"
            )
        else:
            print(f"  Biometrics   : store ready ({b_store.scope}, 0 trip-window rows){b_art_s}")
    else:
        print("  Biometrics   : <none> (optional)")

    if cfg.paths.fuel_log.is_file():
        e_rep = (
            analyze_trip_energy(cfg, gpx_tracks=resolved_gpx_days, bio_report=b_rep)
            if resolved_gpx_days
            else None
        )
        e_log_p = cfg.paths.output_dir / "energy_log.md"
        e_chart_p = cfg.paths.output_dir / "energy_chart.png"
        e_snap_p = cfg.paths.output_dir / RESOLVED_ENERGY_SNAPSHOT_FILENAME
        e_arts = [
            n
            for n, p in (
                ("energy_log.md", e_log_p),
                ("energy_chart.png", e_chart_p),
                (RESOLVED_ENERGY_SNAPSHOT_FILENAME, e_snap_p),
            )
            if p.is_file()
        ]
        e_art_s = f" | outputs: {', '.join(e_arts)}" if e_arts else ""
        if e_rep is not None:
            print(
                f"  Energy       : {cfg.paths.fuel_log.name} ({len(e_rep.days)} day(s) | "
                f"pack {e_rep.pack_start_lb:.1f}->{e_rep.pack_end_lb:.1f} lb | "
                f"TDEE {e_rep.total_tdee_kcal:,.0f} vs intake {e_rep.total_intake_kcal:,.0f} kcal){e_art_s}"
            )
        else:
            print(f"  Energy       : {cfg.paths.fuel_log} (waiting for GPX tracks){e_art_s}")
    else:
        print("  Energy       : <none> (optional)")

    xlsx_p = cfg.paths.output_xlsx
    xlsx_s = f"{xlsx_p} ({_format_bytes(xlsx_p.stat().st_size)})" if xlsx_p.is_file() else "<not generated>"
    snap_p = cfg.paths.output_dir / "_resolved_config.yml"
    snap_s = str(snap_p) if snap_p.is_file() else "<not saved yet>"
    j_dir = cfg.paths.output_dir / cfg.paths.journal_subdir
    j_idx = j_dir / "index.html"
    if j_idx.is_file():
        j_bytes, j_cnt = _dir_size_and_count(j_dir)
        journal_s = f"{j_idx} ({j_cnt} files, {_format_bytes(j_bytes)})"
    else:
        journal_s = "<not generated> (run `python cairn.py journal --all`)"
    print(f"  Excel book   : {xlsx_s}")
    print(f"  Journal site : {journal_s}")
    print(f"  Config snap  : {snap_s}")

    out_root = cfg.paths.output_dir
    day_dirs = (
        sorted(p for p in out_root.iterdir() if p.is_dir() and ISO_DATE_DIR_RE.match(p.name))
        if out_root.is_dir()
        else []
    )

    if day_dirs:
        print("\nEXPORTED DAYS UNDER OUTPUT/")
        hdr = f"{'Date':<12} {'Units':>6} {'Items':>6} {'Descs':>7} {'DaySum':>6} {'Manifest':>8} {'Maps':>6} {'onX GPX':>8} {'ManualSplit':>12}"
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
            has_manifest = "YES" if (rev_dir / "manifest.md").is_file() else "-"
            maps_dir = ddir / cfg.maps.output_subdir if cfg.maps.output_subdir else ddir
            n_maps = len(list(maps_dir.glob("*_map.jpg"))) if maps_dir.is_dir() else 0
            n_onx = len(list(maps_dir.glob("*_annotated.gpx"))) if maps_dir.is_dir() else 0
            has_daysum = "YES" if d_str in day_summary_dates else "-"
            has_manual = "YES" if d_str in cfg.story_units.manual_splits else "-"
            print(
                f"{d_str:<12} {len(u_dirs):>6} {n_items:>6} {f'{n_desc}/{len(u_dirs)}':>7} "
                f"{has_daysum:>6} {has_manifest:>8} {n_maps:>6} {n_onx:>8} {has_manual:>12}"
            )
    else:
        print("\nNo exported day folders under output/ yet (run `python cairn.py units --all`).")

    return 0


def _detect_culled_files_by_date(
    target_dirs: list[Path],
    kept_by_date: dict[str, set[str]],
    cfg: CairnConfig,
) -> dict[str, list[str]]:
    """Compare raw media sources against kept files in ``output/<date>/DayXX_YY/`` to find culled shots."""
    target_dates = {d.name for d in target_dirs}
    scan = scan_media_files(cfg.paths.photos_dir, cfg, apply_excludes=False)
    date_range = scan.plan.date_range
    local_tz = cfg.trip.tz

    culled: dict[str, list[str]] = {d.name: [] for d in target_dirs}
    for df in scan.media_files:
        item = extract_media_item(df.path, df.parent_folder_name, cfg)
        if item is None or item["time_utc"] is None:
            continue
        local_date = item["time_utc"].astimezone(local_tz).strftime("%Y-%m-%d")
        if local_date not in target_dates or not in_date_range(local_date, date_range):
            continue
        if item["filename"].lower() not in kept_by_date.get(local_date, set()):
            culled[local_date].append(item["filename"])

    for d_str in culled:
        culled[d_str] = sorted(set(culled[d_str]))
    return culled


def run_sync_splits(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Capture manual ``output/<date>/DayXX_YY/`` splits and/or culled exclusions into ``trip.yml``."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
    do_excludes = bool(getattr(args, "with_excludes", False) or getattr(args, "excludes_only", False))
    do_splits = not bool(getattr(args, "excludes_only", False))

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

    captured_splits: dict[str, list[str]] = {}
    kept_by_date: dict[str, set[str]] = {}
    for ddir in target_dirs:
        u_dirs = []
        for child in ddir.iterdir():
            if child.is_dir():
                m = UNIT_DIR_RE.match(child.name)
                if m:
                    u_dirs.append((int(m.group(1)), int(m.group(2)), child))
        u_dirs.sort(key=lambda t: (t[0], t[1]))

        day_kept: set[str] = set()
        starts: list[str] = []
        for idx_u, (_, _, udir) in enumerate(u_dirs):
            media_files = sorted(
                p.name
                for p in udir.iterdir()
                if p.is_file() and (not p.name.endswith("_original")) and p.suffix.lower() in cfg.media.all_media_exts
            )
            day_kept.update(fn.lower() for fn in media_files)
            if idx_u > 0 and media_files:
                starts.append(media_files[0])
        kept_by_date[ddir.name] = day_kept
        captured_splits[ddir.name] = starts if len(u_dirs) >= 2 else []

    captured_culled: dict[str, list[str]] = (
        _detect_culled_files_by_date(target_dirs, kept_by_date, cfg) if do_excludes else {}
    )
    nonempty_culled = {d: fns for d, fns in captured_culled.items() if fns}

    mode_title = (
        "SYNC CULLED EXCLUSIONS FROM OUTPUT"
        if not do_splits
        else ("SYNC MANUAL SPLITS & EXCLUSIONS FROM OUTPUT" if do_excludes else "SYNC MANUAL SPLITS FROM OUTPUT")
    )
    print("=" * 92)
    print(f"CAIRN-LOG :: {mode_title}  (dry_run={args.dry_run})")
    print("=" * 92)
    if do_splits:
        for d_str, starts in captured_splits.items():
            print(f"  {d_str}: {len(starts) + 1} unit(s) -> {len(starts)} split boundary start(s)")
            for idx, fn in enumerate(starts, start=2):
                print(f"    Unit {idx:02d} starts at: {fn}")
    if do_excludes:
        total_c = sum(len(v) for v in nonempty_culled.values())
        print(f"  Culled files detected across {len(target_dirs)} day(s): {total_c}")
        for d_str, fns in nonempty_culled.items():
            print(f"    {d_str}: {', '.join(fns)}")

    target_yaml: Path | None = args.target_config
    if target_yaml is None:
        if cfg.trip_root is not None:
            target_yaml = cfg.trip_config_path or (cfg.trip_root / "trip.yml")
        else:
            target_yaml = cfg.source_path or Path("config.yml")

    preview_payload: dict[str, Any] = {}
    if do_splits:
        preview_payload["story_units"] = {"manual_splits": captured_splits}
    if do_excludes:
        preview_payload["media"] = {"exclude_files": nonempty_culled}

    if args.dry_run:
        print(f"\n[DRY-RUN] Would update {target_yaml}")
        print("\nYAML preview:")
        print(dump_yaml_text(preview_payload))
        return 0

    existing: dict[str, Any] = {}
    if target_yaml.is_file():
        loaded = load_yaml_file(target_yaml)
        if isinstance(loaded, dict):
            existing = loaded

    updated_keys: list[str] = []
    if do_splits:
        su_sec = existing.get("story_units")
        if not isinstance(su_sec, dict):
            su_sec = {}
            existing["story_units"] = su_sec
        ms_sec = su_sec.get("manual_splits")
        if not isinstance(ms_sec, dict):
            ms_sec = {}
        ms_sec.update(captured_splits)
        su_sec["manual_splits"] = ms_sec
        updated_keys.append("story_units.manual_splits")

    if do_excludes:
        m_sec = existing.get("media")
        if not isinstance(m_sec, dict):
            m_sec = {}
            existing["media"] = m_sec
        cur_ex = m_sec.get("exclude_files")
        if isinstance(cur_ex, dict):
            all_existing_pats = [
                str(x).strip()
                for v in cur_ex.values()
                for x in (v if isinstance(v, list) else ([v] if v else []))
                if x is not None and str(x).strip()
            ]
            for d_str, fns in nonempty_culled.items():
                day_list = list(cur_ex.get(d_str) or [])
                for fn in fns:
                    if match_exclude_pattern(fn, d_str, all_existing_pats) is None:
                        day_list.append(fn)
                        all_existing_pats.append(fn)
                if day_list:
                    cur_ex[d_str] = sorted(dict.fromkeys(day_list))
            m_sec["exclude_files"] = cur_ex
        elif isinstance(cur_ex, list) and cur_ex:
            flat = [str(x).strip() for x in cur_ex if x is not None and str(x).strip()]
            for d_str, fns in nonempty_culled.items():
                for fn in fns:
                    if match_exclude_pattern(fn, d_str, flat) is None:
                        flat.append(fn)
            m_sec["exclude_files"] = flat
        else:
            m_sec["exclude_files"] = nonempty_culled if nonempty_culled else []
        updated_keys.append("media.exclude_files")

    target_yaml.parent.mkdir(parents=True, exist_ok=True)
    target_yaml.write_text(dump_yaml_text(existing), encoding="utf-8")
    print(f"\n[OK] Updated {', '.join(updated_keys)} in -> {target_yaml}")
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
