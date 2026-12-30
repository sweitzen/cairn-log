"""
cairn-log :: Interactive Static HTML & WebP Trip Journal Bundler
================================================================

Materializes a self-contained static web journal inside ``output/_journal/``:
  - Copies ``index.html``, ``styles.css``, ``cairn_map.css``, ``cairn_map.js``,
    and ``app.js`` from ``cairn_log/assets/journal/`` (no ``vendor/`` path).
  - Transcodes photos and static map cards to EXIF-stripped WebP (with mtime
    incremental caching) or links local relative files in ``link-local`` mode.
  - Generates a 1200x630 EXIF-stripped ``media/og_preview.jpg`` social preview
    card and injects OpenGraph, Twitter Card, and canonical ``<meta>`` tags.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import html
import json
import os
from pathlib import Path
import re
from typing import Any

from PIL import Image, ImageDraw, ImageOps

from cairn_log.config import CairnConfig
from cairn_log.domain.fs_io import copy_writable, unlink_force
from cairn_log.core.media_io import ensure_heif_registered

ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets" / "journal"


@dataclass
class JournalBundleResult:
    """Summary metrics from a static journal bundle build."""

    out_dir: Path
    encoded_count: int
    cached_count: int
    days_count: int
    units_count: int
    media_count: int


def _resolve_link_local_relpath(job: dict[str, Any], out_dir: Path, cfg: CairnConfig) -> str:
    """Compute a POSIX relative path from ``out_dir`` to the unit copy or master media source."""
    unit_copy = cfg.paths.output_dir / job["date_str"] / job["unit_id"] / job["filename"]
    target_local = unit_copy if unit_copy.is_file() else Path(job["src"])
    return Path(os.path.relpath(target_local.resolve(), out_dir.resolve())).as_posix()


def _strip_markdown_plain(md: str) -> str:
    """Strip inline Markdown emphasis and code ticks for ``<meta name="description">``."""
    cleaned = re.sub(r"[*_`#]+", "", md or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _encode_exif_stripped_webp(
    src_path: Path,
    dest_path: Path,
    *,
    max_px: int,
    quality: int,
    force: bool,
) -> bool:
    """Transcode ``src_path`` to an EXIF-free WebP bounded by ``max_px``; returns ``True`` if written."""
    if not force and dest_path.is_file():
        try:
            if dest_path.stat().st_mtime >= src_path.stat().st_mtime:
                return False
        except OSError:
            pass

    ensure_heif_registered()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as raw_im:
        oriented = ImageOps.exif_transpose(raw_im)
        rgb = oriented.convert("RGB")
        rgb.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        clean = Image.new("RGB", rgb.size)
        clean.paste(rgb)
        clean.save(dest_path, format="WEBP", quality=quality, method=4)
    return True


def _render_video_poster_webp(dest_path: Path, title: str, force: bool) -> bool:
    """Generate a clean dark-slate WebP poster thumbnail for an MP4/MOV clip."""
    if not force and dest_path.is_file():
        return False
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (480, 360), (24, 32, 46))
    draw = ImageDraw.Draw(im)
    draw.rectangle([(18, 18), (462, 342)], outline=(148, 163, 184), width=2)
    draw.polygon([(210, 145), (210, 215), (275, 180)], fill=(255, 107, 43))
    draw.text((28, 308), title[:46], fill=(226, 232, 240))
    im.save(dest_path, format="WEBP", quality=84)
    return True


def _render_og_preview_jpeg(
    out_jpg: Path,
    hero_src: Path | None,
    title: str,
    subtitle: str,
) -> Path:
    """Render an EXIF-stripped 1200x630 OpenGraph preview card JPEG."""
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    target_w, target_h = 1200, 630

    if hero_src is not None and hero_src.is_file():
        ensure_heif_registered()
        try:
            with Image.open(hero_src) as raw_im:
                oriented = ImageOps.exif_transpose(raw_im).convert("RGB")
                fitted = ImageOps.fit(oriented, (target_w, target_h), method=Image.Resampling.LANCZOS)
                clean = Image.new("RGB", (target_w, target_h))
                clean.paste(fitted)
                clean.save(out_jpg, format="JPEG", quality=86, optimize=True)
                return out_jpg
        except OSError:
            pass

    card = Image.new("RGB", (target_w, target_h), (19, 26, 36))
    draw = ImageDraw.Draw(card)
    draw.rectangle([(48, 48), (target_w - 48, target_h - 48)], outline=(255, 107, 43), width=3)
    draw.text((90, 250), title[:64], fill=(241, 245, 249))
    draw.text((90, 310), subtitle[:80], fill=(148, 163, 184))
    card.save(out_jpg, format="JPEG", quality=86, optimize=True)
    return out_jpg


def _serialize_trip_data_js(payload: dict[str, Any]) -> str:
    """Serialize ``payload`` into XSS- and ``</script>``-safe ``window.CAIRN_TRIP = ...;`` JS."""
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    safe_json = (
        raw_json.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return f"window.CAIRN_TRIP = {safe_json};\n"


def _build_social_meta_html(
    title: str,
    desc: str,
    base_url: str | None,
    og_rel: str,
) -> str:
    """Build OpenGraph, Twitter Card, and optional canonical ``<meta>`` HTML tags."""
    esc_t = html.escape(title, quote=True)
    esc_d = html.escape(desc, quote=True)
    if base_url:
        norm_base = base_url.rstrip("/") + "/"
        esc_base = html.escape(norm_base, quote=True)
        esc_img = html.escape(norm_base + og_rel.lstrip("/"), quote=True)
        lines = [
            f'  <link rel="canonical" href="{esc_base}">',
            '  <meta property="og:type" content="website">',
            f'  <meta property="og:title" content="{esc_t}">',
            f'  <meta property="og:description" content="{esc_d}">',
            f'  <meta property="og:url" content="{esc_base}">',
            f'  <meta property="og:image" content="{esc_img}">',
            '  <meta name="twitter:card" content="summary_large_image">',
            f'  <meta name="twitter:title" content="{esc_t}">',
            f'  <meta name="twitter:description" content="{esc_d}">',
            f'  <meta name="twitter:image" content="{esc_img}">',
        ]
    else:
        esc_img = html.escape(og_rel, quote=True)
        lines = [
            '  <meta property="og:type" content="website">',
            f'  <meta property="og:title" content="{esc_t}">',
            f'  <meta property="og:description" content="{esc_d}">',
            f'  <meta property="og:image" content="{esc_img}">',
            '  <meta name="twitter:card" content="summary_large_image">',
            f'  <meta name="twitter:title" content="{esc_t}">',
            f'  <meta name="twitter:description" content="{esc_d}">',
            f'  <meta name="twitter:image" content="{esc_img}">',
        ]
    return "\n".join(lines)


def write_journal_bundle(
    payload: dict[str, Any],
    media_jobs: list[dict[str, Any]],
    out_dir: Path,
    cfg: CairnConfig,
    *,
    force: bool = False,
) -> JournalBundleResult:
    """Write static HTML/CSS/JS assets, WebP media, OpenGraph JPEG, and ``trip_data.js``."""
    jr = cfg.journal
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "assets").mkdir(parents=True, exist_ok=True)
    (out_dir / "data").mkdir(parents=True, exist_ok=True)

    for asset_name in ("styles.css", "cairn_map.css", "cairn_map.js", "app.js"):
        copy_writable(ASSETS_DIR / asset_name, out_dir / "assets" / asset_name)

    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    media_root = out_dir / "media"
    had_existing_media = media_root.is_dir() and any(p.is_file() for p in media_root.rglob("*"))
    stamp_path = out_dir / "data" / "media_cache.json"
    cur_stamp = {
        "thumb_max_px": int(jr.thumb_max_px),
        "full_max_px": int(jr.full_max_px),
        "webp_quality": int(jr.webp_quality),
    }
    prev_stamp: dict[str, Any] | None = None
    if stamp_path.is_file():
        try:
            loaded_st = json.loads(stamp_path.read_text(encoding="utf-8"))
            if isinstance(loaded_st, dict):
                prev_stamp = loaded_st
        except (OSError, ValueError):
            prev_stamp = None

    force_thumb = force or (
        had_existing_media
        and (
            prev_stamp is None
            or prev_stamp.get("thumb_max_px") != cur_stamp["thumb_max_px"]
            or prev_stamp.get("webp_quality") != cur_stamp["webp_quality"]
        )
    )
    force_full = force or (
        had_existing_media
        and (
            prev_stamp is None
            or prev_stamp.get("full_max_px") != cur_stamp["full_max_px"]
            or prev_stamp.get("webp_quality") != cur_stamp["webp_quality"]
        )
    )

    encoded = 0
    cached = 0
    hero_candidate: Path | None = None
    want_og_name = (jr.og_image or "").strip().lower()
    active_media_paths: set[Path] = set()

    # Operate on an isolated payload copy so link-local path rewriting never mutates caller state
    payload_out = copy.deepcopy(payload)
    media_ref_by_slot: dict[tuple[str, int], dict[str, Any]] = {}
    media_ref_by_name: dict[tuple[str, str], dict[str, Any]] = {}
    for d in payload_out["days"]:
        for u in d["units"]:
            for pos_idx, m in enumerate(u["media"], start=1):
                slot_num = int(m.get("slot") or pos_idx)
                media_ref_by_slot[(u["unit_id"], slot_num)] = m
                media_ref_by_name.setdefault((u["unit_id"], str(m["filename"]).lower()), m)

    for job in media_jobs:
        j_kind = job["kind"]
        src_p: Path = job["src"]

        if j_kind == "map":
            dest_p = out_dir / job["dest_rel"]
            active_media_paths.add(dest_p.resolve())
            if _encode_exif_stripped_webp(src_p, dest_p, max_px=jr.full_max_px, quality=jr.webp_quality, force=force_full):
                encoded += 1
            else:
                cached += 1
            continue

        uid = job["unit_id"]
        fn = job["filename"]
        job_slot = job.get("slot")
        m_dict = (
            media_ref_by_slot.get((uid, int(job_slot)))
            if job_slot is not None
            else media_ref_by_name.get((uid, fn.lower()))
        )

        if j_kind == "photo":
            if want_og_name and fn.lower() == want_og_name:
                hero_candidate = src_p
            elif hero_candidate is None and not (m_dict and m_dict.get("is_gps_status")):
                hero_candidate = src_p

            thumb_dest = out_dir / job["thumb_rel"]
            active_media_paths.add(thumb_dest.resolve())
            if _encode_exif_stripped_webp(src_p, thumb_dest, max_px=jr.thumb_max_px, quality=jr.webp_quality, force=force_thumb):
                encoded += 1
            else:
                cached += 1

            if jr.media_mode == "link-local":
                if m_dict is not None:
                    m_dict["full"] = _resolve_link_local_relpath(job, out_dir, cfg)
            else:
                full_dest = out_dir / job["full_rel"]
                active_media_paths.add(full_dest.resolve())
                if _encode_exif_stripped_webp(src_p, full_dest, max_px=jr.full_max_px, quality=jr.webp_quality, force=force_full):
                    encoded += 1
                else:
                    cached += 1

        elif j_kind == "video":
            thumb_dest = out_dir / job["thumb_rel"]
            active_media_paths.add(thumb_dest.resolve())
            if _render_video_poster_webp(thumb_dest, f"{uid} — {fn}", force=force_thumb):
                encoded += 1
            else:
                cached += 1

            if jr.media_mode == "link-local":
                if m_dict is not None:
                    m_dict["full"] = _resolve_link_local_relpath(job, out_dir, cfg)
            else:
                full_dest = out_dir / job["full_rel"]
                active_media_paths.add(full_dest.resolve())
                full_dest.parent.mkdir(parents=True, exist_ok=True)
                if force or not full_dest.is_file() or full_dest.stat().st_mtime < src_p.stat().st_mtime:
                    copy_writable(src_p, full_dest)
                    encoded += 1
                else:
                    cached += 1

    og_rel = "media/og_preview.jpg"
    og_dest = out_dir / og_rel
    _render_og_preview_jpeg(
        og_dest,
        hero_candidate,
        str(payload.get("title") or "Trip Journal"),
        str(payload.get("date_span") or ""),
    )
    active_media_paths.add(og_dest.resolve())

    if media_root.is_dir():
        for existing_file in sorted(media_root.rglob("*")):
            if existing_file.is_file() and existing_file.resolve() not in active_media_paths:
                unlink_force(existing_file)

    stamp_path.write_text(json.dumps(cur_stamp, sort_keys=True) + "\n", encoding="utf-8")

    (out_dir / "data" / "trip_data.js").write_text(_serialize_trip_data_js(payload_out), encoding="utf-8")

    raw_intro = _strip_markdown_plain(str(payload.get("intro") or ""))
    stats = payload.get("stats") or {}
    fallback_desc = (
        f"{payload.get('date_span', '')} · {stats.get('days', 0)} days · "
        f"{stats.get('total_mi', 0):.2f} mi · {stats.get('total_media', 0)} photos & clips"
    )
    meta_desc = (raw_intro[:195] + "...") if len(raw_intro) > 198 else (raw_intro or fallback_desc)
    page_title = f"{payload.get('title', 'Trip Journal')} — Interactive Trail Journal"
    social_meta = _build_social_meta_html(str(payload.get("title", "Trip Journal")), meta_desc, jr.base_url, og_rel)

    tpl = (ASSETS_DIR / "index.html").read_text(encoding="utf-8")
    rendered_html = (
        tpl.replace("__CAIRN_PAGE_TITLE__", html.escape(page_title))
        .replace("__CAIRN_META_DESC__", html.escape(meta_desc, quote=True))
        .replace("__CAIRN_SOCIAL_META__", social_meta)
    )
    (out_dir / "index.html").write_text(rendered_html, encoding="utf-8")

    return JournalBundleResult(
        out_dir=out_dir,
        encoded_count=encoded,
        cached_count=cached,
        days_count=int(stats.get("days", 0)),
        units_count=int(stats.get("total_units", 0)),
        media_count=int(stats.get("total_media", 0)),
    )
