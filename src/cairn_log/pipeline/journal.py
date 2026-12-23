"""
cairn-log :: Interactive Static HTML Trip Journal Exporter (`cairn journal`)
===========================================================================

Compiles a trip's resolved GPX tracks, ``trip_summary.md`` and
``DayXX_summary.md`` chapters, ``DayXX_YY_descriptions.md`` stories and photo
captions, optional topo map cards, and opt-in telemetry into a self-contained,
zero-CDN Leaflet 2D single-page application under
``trips/<slug>/output/_journal/``.

Supports two asset strategies:
  - ``--media-mode web`` (default): encodes metadata-stripped WebP thumbnails
    (``480 px``) and lightbox images (``1920 px``) so the folder can be hosted
    directly on Cloudflare Pages, GitHub Pages, or opened offline via ``file://``.
  - ``--media-mode link-local``: generates fast WebP thumbnails for grid
    scrolling while pointing full-resolution lightbox media via relative paths
    to ``../<YYYY-MM-DD>/DayXX_YY/`` inside the trip workspace.

Runnable via ``cairn journal`` or ``python -m cairn_log.pipeline.journal``.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import html
from pathlib import Path
import shutil
import subprocess
import sys
import webbrowser

from PIL import Image, ImageDraw, ImageOps

from cairn_log.config import CairnConfig, DEFAULT_CONFIG_PATH, load_config, save_resolved_config
from cairn_log.core.journal import (
    JournalBuildOptions,
    JournalMediaTask,
    build_journal_site_model,
    serialize_trip_data_js,
)

ASSETS_ROOT = Path(__file__).resolve().parents[1] / "assets" / "journal"
STATIC_ASSET_REL_PATHS: tuple[tuple[str, str], ...] = (
    ("styles.css", "assets/styles.css"),
    ("app.js", "assets/app.js"),
    ("vendor/leaflet.css", "assets/vendor/leaflet.css"),
    ("vendor/leaflet.js", "assets/vendor/leaflet.js"),
)


def _is_up_to_date(src: Path, dst: Path, force: bool) -> bool:
    """Return ``True`` when ``dst`` already exists and is at least as new as ``src``."""
    if force or not dst.is_file():
        return False
    try:
        return dst.stat().st_mtime >= src.stat().st_mtime
    except OSError:
        return False


def encode_clean_webp(
    src_path: Path,
    dst_path: Path,
    max_long_edge_px: int | None,
    quality: int,
) -> None:
    """Auto-orient, resize, strip raw EXIF/GPS metadata, and encode ``src_path`` as WebP."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as raw_im:
        oriented = ImageOps.exif_transpose(raw_im)
        im = oriented if oriented is not None else raw_im
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        if max_long_edge_px is not None and max(im.size) > max_long_edge_px:
            resampling = getattr(Image, "Resampling", Image).LANCZOS
            im.thumbnail((max_long_edge_px, max_long_edge_px), resampling)

        # Copy pixel buffer into a fresh Image so raw camera EXIF/GPS IFDs are never leaked
        clean = Image.new(im.mode, im.size)
        clean.paste(im)
        clean.save(dst_path, format="WEBP", quality=quality, method=4)


def render_video_poster_webp(
    video_path: Path,
    dst_path: Path,
    max_px: int,
    quality: int,
    ffmpeg_bin: str | None = None,
) -> None:
    """Extract a ``0.5 s`` video poster frame via ``ffmpeg`` or synthesize a crisp play-card WebP."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if ffmpeg_bin is not None:
        cmd = [
            ffmpeg_bin,
            "-y",
            "-ss",
            "0.5",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            f"scale='min({max_px},iw)':-2",
            str(dst_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0 and dst_path.is_file() and dst_path.stat().st_size > 0:
            return

    w = max(320, int(max_px))
    h = int(round(w * 0.75))
    card = Image.new("RGB", (w, h), (24, 34, 48))
    draw = ImageDraw.Draw(card)
    cx, cy = w // 2, h // 2 - 10
    r = max(28, w // 11)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 107, 43), outline=(248, 250, 252), width=3)
    tri = [(cx - r // 3, cy - r // 2), (cx - r // 3, cy + r // 2), (cx + r // 2, cy)]
    draw.polygon(tri, fill=(255, 255, 255))
    draw.text((cx, cy + r + 18), video_path.name, fill=(226, 232, 240), anchor="mt")
    card.save(dst_path, format="WEBP", quality=quality, method=4)


def transcode_or_copy_video(
    src_path: Path,
    dst_path: Path,
    transcode: bool,
    ffmpeg_bin: str | None,
) -> bool:
    """Transcode a clip to 720p H.264 ``+faststart`` MP4 when requested & available, else copy."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if transcode and ffmpeg_bin is not None:
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(src_path),
            "-vf",
            "scale=-2:'min(720,ih)'",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "24",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(dst_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0 and dst_path.is_file():
            return True
    shutil.copy2(src_path, dst_path)
    return False


def write_static_bundle(
    out_dir: Path,
    trip_title: str,
    meta_desc: str,
    trip_data_js: str,
) -> Path:
    """Write ``index.html``, static CSS/JS assets, ``data/trip_data.js``, and ``.nojekyll``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for src_rel, dst_rel in STATIC_ASSET_REL_PATHS:
        src_file = ASSETS_ROOT / src_rel
        dst_file = out_dir / dst_rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        dst_file.write_bytes(src_file.read_bytes())

    html_template = (ASSETS_ROOT / "index.html").read_text(encoding="utf-8")
    rendered_html = (
        html_template
        .replace("__CAIRN_PAGE_TITLE__", html.escape(f"{trip_title} — Cairn Trip Journal"))
        .replace("__CAIRN_META_DESC__", html.escape(meta_desc))
    )
    index_path = out_dir / "index.html"
    index_path.write_text(rendered_html, encoding="utf-8")

    data_dir = out_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "trip_data.js").write_text(trip_data_js, encoding="utf-8")

    # Prevent GitHub Pages Jekyll from ignoring underscore-prefixed assets or folders
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    return index_path


def process_media_tasks(
    tasks: list[JournalMediaTask],
    out_dir: Path,
    cfg: CairnConfig,
    media_mode: str,
    transcode_video: bool,
    force: bool,
) -> tuple[int, int, list[str]]:
    """Execute WebP thumbnail/full encoding and video handling, returning ``(written, cached, warnings)``."""
    j_cfg = cfg.journal
    ffmpeg_bin = shutil.which("ffmpeg")
    written = 0
    cached = 0
    warnings: list[str] = []

    if transcode_video and ffmpeg_bin is None:
        warnings.append("ffmpeg not found on PATH; copying video clips as-is without transcoding.")

    for task in tasks:
        if not task.source_path.is_file():
            warnings.append(f"Missing media source skipped: {task.source_path}")
            continue

        if task.kind == "map":
            if media_mode == "web":
                dst_map = out_dir / task.full_rel
                if _is_up_to_date(task.source_path, dst_map, force):
                    cached += 1
                else:
                    encode_clean_webp(task.source_path, dst_map, None, j_cfg.map_webp_quality)
                    written += 1
            continue

        if task.kind == "photo":
            if task.thumb_rel:
                dst_thumb = out_dir / task.thumb_rel
                if _is_up_to_date(task.source_path, dst_thumb, force):
                    cached += 1
                else:
                    encode_clean_webp(task.source_path, dst_thumb, j_cfg.thumb_max_px, j_cfg.thumb_webp_quality)
                    written += 1
            if media_mode == "web":
                dst_full = out_dir / task.full_rel
                if _is_up_to_date(task.source_path, dst_full, force):
                    cached += 1
                else:
                    encode_clean_webp(task.source_path, dst_full, j_cfg.full_max_px, j_cfg.full_webp_quality)
                    written += 1
            continue

        if task.kind == "video":
            if task.thumb_rel:
                dst_poster = out_dir / task.thumb_rel
                if _is_up_to_date(task.source_path, dst_poster, force):
                    cached += 1
                else:
                    render_video_poster_webp(
                        task.source_path,
                        dst_poster,
                        j_cfg.thumb_max_px,
                        j_cfg.thumb_webp_quality,
                        ffmpeg_bin=ffmpeg_bin,
                    )
                    written += 1
            if media_mode == "web":
                dst_vid = out_dir / task.full_rel
                if _is_up_to_date(task.source_path, dst_vid, force):
                    cached += 1
                else:
                    transcode_or_copy_video(task.source_path, dst_vid, transcode_video, ffmpeg_bin)
                    written += 1
                if dst_vid.is_file():
                    sz_mb = dst_vid.stat().st_size / (1024.0 * 1024.0)
                    if sz_mb > j_cfg.video_hard_warn_mb:
                        warnings.append(
                            f"{dst_vid.name} is {sz_mb:.1f} MB (exceeds GitHub Pages {j_cfg.video_hard_warn_mb:g} MB limit; "
                            "consider --transcode-video or --media-mode link-local)."
                        )
                    elif sz_mb > j_cfg.video_warn_mb:
                        warnings.append(
                            f"{dst_vid.name} is {sz_mb:.1f} MB (exceeds Cloudflare Pages {j_cfg.video_warn_mb:g} MB static file limit)."
                        )

    return written, cached, warnings


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``journal`` subcommand CLI flags onto ``parser``."""
    parser.add_argument("--day", nargs="+", default=None, help="Day number(s) (e.g. 1 2) or ISO date(s) to include.")
    parser.add_argument("--all", action="store_true", help="Include all discovered trip days.")
    parser.add_argument("--out", type=Path, default=None, help="Override output folder (default: output/_journal).")
    parser.add_argument("--title", type=str, default=None, help="Override journal title.")
    parser.add_argument(
        "--media-mode",
        choices=("web", "link-local"),
        default=None,
        help="Asset packaging mode: 'web' (self-contained WebP) or 'link-local' (relative links to output/<date>/).",
    )
    parser.add_argument(
        "--transcode-video",
        action="store_true",
        default=None,
        help="Transcode video clips via ffmpeg (720p H.264 +faststart) when available.",
    )
    parser.add_argument(
        "--include-notes",
        action="store_true",
        default=None,
        help="Include non-private field_notes.md entries in the journal (off by default for privacy).",
    )
    parser.add_argument(
        "--include-private-notes",
        action="store_true",
        default=None,
        help="Also include [private] field_notes.md entries (implies --include-notes).",
    )
    parser.add_argument(
        "--include-biometrics",
        action="store_true",
        default=None,
        help="Include daily steps/HR/CGM summary chips (off by default for privacy).",
    )
    parser.add_argument(
        "--include-energy",
        action="store_true",
        default=None,
        help="Include daily pack-weight & Looney LCDA kcal chips (off by default for privacy).",
    )
    parser.add_argument(
        "--no-weather",
        action="store_true",
        help="Omit daily/overnight weather summary badges.",
    )
    parser.add_argument("--force", action="store_true", help="Re-encode all WebP/video assets even if unchanged.")
    parser.add_argument("--open", action="store_true", help="Open the generated index.html in the default browser.")
    parser.add_argument("--dry-run", action="store_true", help="Preview journal chapters & asset counts without writing files.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone CLI options for ``python -m cairn_log.pipeline.journal``."""
    parser = argparse.ArgumentParser(
        description="Build a self-contained static HTML & Leaflet 2D trip journal."
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Path to YAML config (default: {DEFAULT_CONFIG_PATH}).")
    parser.add_argument("--trip", type=str, default=None, help="Trip slug inside trips/ or full/NAS path.")
    add_cli_arguments(parser)
    return parser.parse_args(argv)


def run(args: argparse.Namespace, cfg: CairnConfig | None = None) -> int:
    """Execute ``cairn journal`` static website compilation."""
    cfg = cfg or load_config(getattr(args, "config", None), trip=getattr(args, "trip", None))
    j_cfg = cfg.journal

    out_dir = getattr(args, "out", None) or (cfg.paths.output_dir / cfg.paths.journal_subdir)
    media_mode = getattr(args, "media_mode", None) or j_cfg.media_mode
    transcode_vid = bool(j_cfg.transcode_video or getattr(args, "transcode_video", False))
    inc_priv = bool(j_cfg.include_private_notes or getattr(args, "include_private_notes", False))
    inc_notes = bool(j_cfg.include_notes or getattr(args, "include_notes", False) or inc_priv)
    inc_bio = bool(j_cfg.include_biometrics or getattr(args, "include_biometrics", False))
    inc_energy = bool(j_cfg.include_energy or getattr(args, "include_energy", False))
    inc_weather = bool(j_cfg.include_weather and not getattr(args, "no_weather", False))
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))

    if getattr(args, "media_mode", None) is not None:
        cfg = replace(cfg, journal=replace(cfg.journal, media_mode=media_mode))

    options = JournalBuildOptions(
        out_dir=out_dir,
        media_mode=media_mode,
        title_override=getattr(args, "title", None),
        day_args=getattr(args, "day", None),
        run_all=bool(getattr(args, "all", False)),
        transcode_video=transcode_vid,
        include_weather=inc_weather,
        include_notes=inc_notes,
        include_private_notes=inc_priv,
        include_biometrics=inc_bio,
        include_energy=inc_energy,
    )

    print("=" * 96)
    print(
        f"CAIRN-LOG :: STATIC TRIP JOURNAL EXPORTER  "
        f"(mode={media_mode}, basemap={j_cfg.default_basemap}, dry_run={dry_run})"
    )
    print("=" * 96)

    model = build_journal_site_model(cfg, options)
    stats = model.payload["stats"]
    print(f"  Title        : {model.trip_title} ({model.payload['date_span']})")
    print(
        f"  Coverage     : {stats['days']} day(s), {stats['total_units']} story unit(s), "
        f"{stats['total_media']} media item(s), {stats['total_mi']:.2f} mi"
    )
    print(f"  Output dir   : {out_dir}")
    print(
        f"  Telemetry    : weather={'ON' if inc_weather else 'OFF'}, "
        f"notes={'PRIVATE+PUBLIC' if inc_priv else ('ON' if inc_notes else 'OFF')}, "
        f"biometrics={'ON' if inc_bio else 'OFF'}, energy={'ON' if inc_energy else 'OFF'}"
    )

    for w in model.warnings:
        print(f"  [WARN] {w}")

    if dry_run:
        n_photos = sum(1 for t in model.media_tasks if t.kind == "photo")
        n_videos = sum(1 for t in model.media_tasks if t.kind == "video")
        n_maps = sum(1 for t in model.media_tasks if t.kind == "map")
        print(
            f"\n[DRY-RUN] Would write index.html, data/trip_data.js, and process "
            f"{n_photos} photo(s), {n_videos} video(s), {n_maps} map card(s)."
        )
        return 0

    meta_desc = (
        f"{model.trip_title} ({model.payload['date_span']}) — "
        f"{stats['days']} days, {stats['total_mi']:.2f} mi, {stats['total_units']} story units."
    )
    trip_js = serialize_trip_data_js(model.payload)
    index_path = write_static_bundle(out_dir, model.trip_title, meta_desc, trip_js)

    written, cached, task_warnings = process_media_tasks(
        model.media_tasks,
        out_dir=out_dir,
        cfg=cfg,
        media_mode=media_mode,
        transcode_video=transcode_vid,
        force=force,
    )
    for w in task_warnings:
        print(f"  [WARN] {w}")

    snap = save_resolved_config(cfg, command_name="journal")
    print(f"  [OK] Static bundle -> {index_path}")
    print(f"  [OK] Media assets  -> {written} encoded/copied, {cached} up-to-date cached")
    print(f"  [OK] Config snap   -> {snap}")

    if getattr(args, "open", False):
        webbrowser.open(index_path.resolve().as_uri())

    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point for ``python -m cairn_log.pipeline.journal``."""
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
