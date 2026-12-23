"""
cairn-log :: Interactive Static HTML Trip Journal Exporter (`cairn journal`)
===========================================================================

Compiles a trip's resolved GPX tracks, ``trip_summary.md`` and
``DayXX_summary.md`` chapters, ``DayXX_YY_descriptions.md`` stories and photo
captions, optional topo map cards, OpenGraph/Twitter social preview card
(``media/og_preview.jpg``), and opt-in telemetry into a self-contained,
zero-CDN Leaflet 2D single-page application under
``trips/<slug>/output/_journal/``.

Supports two asset strategies:
  - ``--media-mode web`` (default): encodes metadata-stripped WebP thumbnails
    (``480 px``) and lightbox images (``1920 px``) so the folder can be hosted
    directly on a web server, object storage, Cloudflare Pages, GitHub Pages,
    or opened offline via ``file://``.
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
import re
import shutil
import subprocess
import sys
from typing import Any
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

OG_PREVIEW_REL_PATH = "media/og_preview.jpg"
OG_WIDTH_PX = 1200
OG_HEIGHT_PX = 630
OG_JPEG_QUALITY = 86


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


def resolve_og_image_source(
    tasks: list[JournalMediaTask],
    cfg: CairnConfig,
    og_image_spec: str | None,
) -> tuple[Path | None, list[str]]:
    """Select the hero image source path for ``media/og_preview.jpg``."""
    warnings: list[str] = []
    if og_image_spec:
        spec_clean = og_image_spec.strip()
        direct = Path(spec_clean).expanduser()
        if direct.is_file():
            return direct, warnings
        if cfg.trip_root is not None:
            in_trip = cfg.trip_root / spec_clean
            if in_trip.is_file():
                return in_trip, warnings
        want_name = Path(spec_clean).name.lower()
        for task in tasks:
            if task.kind in ("photo", "map") and task.filename.lower() == want_name and task.source_path.is_file():
                return task.source_path, warnings
        warnings.append(
            f"Configured og_image '{spec_clean}' was not found; falling back to automatic hero image."
        )

    for task in tasks:
        if task.kind == "photo" and (not task.is_gps_status) and task.source_path.is_file():
            return task.source_path, warnings
    for task in tasks:
        if task.kind == "map" and task.source_path.is_file():
            return task.source_path, warnings
    for task in tasks:
        if task.kind == "photo" and task.source_path.is_file():
            return task.source_path, warnings
    return None, warnings


def render_og_preview_jpeg(
    src_path: Path | None,
    dst_path: Path,
    trip_title: str,
    subtitle: str,
    force: bool,
) -> bool:
    """Render a 1200x630 EXIF-stripped JPEG OpenGraph social preview card."""
    if src_path is not None and _is_up_to_date(src_path, dst_path, force):
        return False
    if src_path is None and (not force) and dst_path.is_file():
        return False

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if src_path is not None:
        with Image.open(src_path) as raw_im:
            oriented = ImageOps.exif_transpose(raw_im)
            im = oriented if oriented is not None else raw_im
            rgb = im.convert("RGB") if im.mode != "RGB" else im
            resampling = getattr(Image, "Resampling", Image).LANCZOS
            fitted = ImageOps.fit(rgb, (OG_WIDTH_PX, OG_HEIGHT_PX), method=resampling, centering=(0.5, 0.5))
            clean = Image.new("RGB", (OG_WIDTH_PX, OG_HEIGHT_PX))
            clean.paste(fitted)
            clean.save(dst_path, format="JPEG", quality=OG_JPEG_QUALITY, optimize=True, progressive=True)
        return True

    card = Image.new("RGB", (OG_WIDTH_PX, OG_HEIGHT_PX), (19, 26, 36))
    draw = ImageDraw.Draw(card)
    draw.rectangle([0, 0, OG_WIDTH_PX, 10], fill=(255, 107, 43))
    draw.text((OG_WIDTH_PX // 2, OG_HEIGHT_PX // 2 - 22), trip_title, fill=(241, 245, 249), anchor="mm")
    draw.text((OG_WIDTH_PX // 2, OG_HEIGHT_PX // 2 + 28), subtitle, fill=(148, 163, 184), anchor="mm")
    card.save(dst_path, format="JPEG", quality=OG_JPEG_QUALITY, optimize=True, progressive=True)
    return True


def build_social_meta_description(payload: dict[str, Any]) -> str:
    """Build a concise social-preview summary combining trail telemetry and intro prose."""
    stats = payload.get("stats") or {}
    days_n = int(stats.get("days") or 0)
    day_lbl = "1 day" if days_n == 1 else f"{days_n} days"
    total_mi = float(stats.get("total_mi") or 0.0)
    gain_ft = float(stats.get("total_gain_ft") or 0.0)
    loss_ft = float(stats.get("total_loss_ft") or 0.0)
    units_n = int(stats.get("total_units") or 0)

    bits = [str(payload.get("date_span") or "").strip(), day_lbl, f"{total_mi:.2f} mi"]
    if gain_ft > 0 or loss_ft > 0:
        bits.append(f"+{gain_ft:,.0f} / -{loss_ft:,.0f} ft")
    bits.append(f"{units_n} story units")
    lead = " · ".join(b for b in bits if b)

    raw_intro = str(payload.get("intro") or "").strip()
    if not raw_intro:
        return f"{lead}."

    plain = re.sub(r"[`*_#>-]+", " ", raw_intro)
    plain = re.sub(r"\s+", " ", plain).strip()
    if not plain:
        return f"{lead}."

    combined = f"{lead} — {plain}"
    if len(combined) <= 210:
        return combined
    clipped = combined[:207].rsplit(" ", 1)[0].rstrip(".,;:—-")
    return f"{clipped}…"


def build_social_head_tags(
    trip_title: str,
    meta_desc: str,
    base_url: str | None,
    og_rel_path: str = OG_PREVIEW_REL_PATH,
) -> str:
    """Construct OpenGraph and Twitter Card ``<meta>`` tags for ``index.html``."""
    clean_base = base_url.strip().rstrip("/") if (base_url and base_url.strip()) else None
    page_url = f"{clean_base}/" if clean_base else None
    img_url = f"{clean_base}/{og_rel_path.lstrip('/')}" if clean_base else og_rel_path

    esc_title = html.escape(trip_title, quote=True)
    esc_desc = html.escape(meta_desc, quote=True)
    esc_img = html.escape(img_url, quote=True)
    esc_alt = html.escape(f"{trip_title} — Interactive Trail Map & Trip Journal", quote=True)

    lines: list[str] = []
    if page_url is not None:
        esc_url = html.escape(page_url, quote=True)
        lines.append(f'  <link rel="canonical" href="{esc_url}">')
        lines.append(f'  <meta property="og:url" content="{esc_url}">')
    lines.extend([
        '  <meta property="og:type" content="article">',
        '  <meta property="og:site_name" content="Cairn Trip Journal">',
        f'  <meta property="og:title" content="{esc_title}">',
        f'  <meta property="og:description" content="{esc_desc}">',
        f'  <meta property="og:image" content="{esc_img}">',
        '  <meta property="og:image:type" content="image/jpeg">',
        f'  <meta property="og:image:width" content="{OG_WIDTH_PX}">',
        f'  <meta property="og:image:height" content="{OG_HEIGHT_PX}">',
        f'  <meta property="og:image:alt" content="{esc_alt}">',
        '  <meta name="twitter:card" content="summary_large_image">',
        f'  <meta name="twitter:title" content="{esc_title}">',
        f'  <meta name="twitter:description" content="{esc_desc}">',
        f'  <meta name="twitter:image" content="{esc_img}">',
        f'  <meta name="twitter:image:alt" content="{esc_alt}">',
    ])
    return "\n".join(lines)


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
    base_url: str | None = None,
) -> Path:
    """Write ``index.html``, static CSS/JS assets, ``data/trip_data.js``, and ``.nojekyll``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for src_rel, dst_rel in STATIC_ASSET_REL_PATHS:
        src_file = ASSETS_ROOT / src_rel
        dst_file = out_dir / dst_rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        dst_file.write_bytes(src_file.read_bytes())

    social_meta = build_social_head_tags(trip_title, meta_desc, base_url=base_url)
    html_template = (ASSETS_ROOT / "index.html").read_text(encoding="utf-8")
    rendered_html = (
        html_template
        .replace("__CAIRN_PAGE_TITLE__", html.escape(f"{trip_title} — Cairn Trip Journal"))
        .replace("__CAIRN_META_DESC__", html.escape(meta_desc, quote=True))
        .replace("__CAIRN_SOCIAL_META__", social_meta)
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
        "--base-url",
        type=str,
        default=None,
        help="Optional public https:// URL where the journal will be hosted (for absolute OpenGraph og:url & og:image tags).",
    )
    parser.add_argument(
        "--og-image",
        type=str,
        default=None,
        help="Optional hero photo filename or path for the 1200x630 social link-preview card (media/og_preview.jpg).",
    )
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
    cli_base_url = getattr(args, "base_url", None)
    if cli_base_url is not None:
        clean_cli_base = cli_base_url.strip().rstrip("/")
        if clean_cli_base and not (clean_cli_base.startswith("https://") or clean_cli_base.startswith("http://")):
            raise ValueError("--base-url must start with 'https://' or 'http://'.")
        base_url: str | None = clean_cli_base or None
    else:
        base_url = j_cfg.base_url

    cli_og_image = getattr(args, "og_image", None)
    og_image_spec = cli_og_image.strip() if (cli_og_image and cli_og_image.strip()) else j_cfg.og_image

    transcode_vid = bool(j_cfg.transcode_video or getattr(args, "transcode_video", False))
    inc_priv = bool(j_cfg.include_private_notes or getattr(args, "include_private_notes", False))
    inc_notes = bool(j_cfg.include_notes or getattr(args, "include_notes", False) or inc_priv)
    inc_bio = bool(j_cfg.include_biometrics or getattr(args, "include_biometrics", False))
    inc_energy = bool(j_cfg.include_energy or getattr(args, "include_energy", False))
    inc_weather = bool(j_cfg.include_weather and not getattr(args, "no_weather", False))
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))

    if (
        getattr(args, "media_mode", None) is not None
        or cli_base_url is not None
        or cli_og_image is not None
    ):
        cfg = replace(
            cfg,
            journal=replace(
                cfg.journal,
                media_mode=media_mode,
                base_url=base_url,
                og_image=og_image_spec,
            ),
        )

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
    og_src, og_warnings = resolve_og_image_source(model.media_tasks, cfg, og_image_spec)

    print(f"  Title        : {model.trip_title} ({model.payload['date_span']})")
    print(
        f"  Coverage     : {stats['days']} day(s), {stats['total_units']} story unit(s), "
        f"{stats['total_media']} media item(s), {stats['total_mi']:.2f} mi"
    )
    print(f"  Output dir   : {out_dir}")
    og_src_lbl = og_src.name if og_src is not None else "synthesized title card"
    og_url_lbl = f"{base_url}/{OG_PREVIEW_REL_PATH}" if base_url else f"{OG_PREVIEW_REL_PATH} (relative; pass --base-url when hosted)"
    print(f"  Social card  : {og_url_lbl} [source: {og_src_lbl}]")
    print(
        f"  Telemetry    : weather={'ON' if inc_weather else 'OFF'}, "
        f"notes={'PRIVATE+PUBLIC' if inc_priv else ('ON' if inc_notes else 'OFF')}, "
        f"biometrics={'ON' if inc_bio else 'OFF'}, energy={'ON' if inc_energy else 'OFF'}"
    )

    for w in [*model.warnings, *og_warnings]:
        print(f"  [WARN] {w}")

    if dry_run:
        n_photos = sum(1 for t in model.media_tasks if t.kind == "photo")
        n_videos = sum(1 for t in model.media_tasks if t.kind == "video")
        n_maps = sum(1 for t in model.media_tasks if t.kind == "map")
        print(
            f"\n[DRY-RUN] Would write index.html, data/trip_data.js, {OG_PREVIEW_REL_PATH}, and process "
            f"{n_photos} photo(s), {n_videos} video(s), {n_maps} map card(s)."
        )
        return 0

    meta_desc = build_social_meta_description(model.payload)
    trip_js = serialize_trip_data_js(model.payload)
    index_path = write_static_bundle(out_dir, model.trip_title, meta_desc, trip_js, base_url=base_url)

    og_written = render_og_preview_jpeg(
        src_path=og_src,
        dst_path=out_dir / OG_PREVIEW_REL_PATH,
        trip_title=model.trip_title,
        subtitle=str(model.payload["date_span"]),
        force=force or (cli_og_image is not None),
    )

    written, cached, task_warnings = process_media_tasks(
        model.media_tasks,
        out_dir=out_dir,
        cfg=cfg,
        media_mode=media_mode,
        transcode_video=transcode_vid,
        force=force,
    )
    if og_written:
        written += 1
    else:
        cached += 1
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
