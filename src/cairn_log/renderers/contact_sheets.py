"""
cairn-log :: Pillow Story-Unit Thumbnail Contact-Sheet Renderer
===============================================================

Renders high-contrast dark-slate JPEG contact sheets (``output/<date>/_review/DayXX_YY_sheet.jpg``)
for visual story-unit curation and photo captioning without requiring FFmpeg or
external system binaries.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps

from cairn_log.config import CairnConfig
from cairn_log.core.media_io import ensure_heif_registered


def render_unit_contact_sheet(
    unit_id: str,
    date_str: str,
    items: list[dict[str, Any]],
    out_path: Path,
    cfg: CairnConfig,
) -> Path:
    """Render a labeled thumbnail grid JPEG for ``items`` in ``unit_id``."""
    ensure_heif_registered()
    cs = cfg.contact_sheets
    cols = max(1, min(cs.columns, len(items)))
    rows = max(1, int(math.ceil(len(items) / float(cols))))

    cell_w = cs.thumb_width
    cell_h = cs.thumb_height + cs.label_height
    pad = cs.padding
    canvas_w = pad + cols * (cell_w + pad)
    canvas_h = cs.header_height + pad + rows * (cell_h + pad)

    sheet = Image.new("RGB", (canvas_w, canvas_h), (17, 21, 28))
    draw = ImageDraw.Draw(sheet)

    draw.rectangle([(0, 0), (canvas_w, cs.header_height)], fill=(26, 34, 46))
    t0 = items[0]["time_local"].strftime("%H:%M") if items else ""
    t1 = items[-1]["time_local"].strftime("%H:%M") if items else ""
    header_txt = (
        f"{unit_id}  |  {date_str}  |  {len(items)} items  |  "
        f"{t0}–{t1} {cfg.trip.tz_label_for(date_str)}"
    )
    draw.text((pad + 4, (cs.header_height - 14) // 2), header_txt, fill=(241, 245, 249))

    for idx, it in enumerate(items):
        r_i, c_i = divmod(idx, cols)
        x0 = pad + c_i * (cell_w + pad)
        y0 = cs.header_height + pad + r_i * (cell_h + pad)

        draw.rectangle([(x0, y0), (x0 + cell_w, y0 + cell_h)], fill=(28, 36, 48), outline=(51, 65, 85))

        if it["kind"] == "photo":
            try:
                with Image.open(it["path"]) as raw_im:
                    oriented = ImageOps.exif_transpose(raw_im)
                    rgb = oriented.convert("RGB")
                    rgb.thumbnail((cell_w - 4, cs.thumb_height - 4), Image.Resampling.LANCZOS)
                    ox = x0 + (cell_w - rgb.width) // 2
                    oy = y0 + (cs.thumb_height - rgb.height) // 2
                    sheet.paste(rgb, (ox, oy))
            except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError):
                draw.text((x0 + 14, y0 + cs.thumb_height // 2), "[Unreadable Image]", fill=(248, 113, 113))
        else:
            draw.rectangle([(x0 + 4, y0 + 4), (x0 + cell_w - 4, y0 + cs.thumb_height - 4)], fill=(38, 26, 62))
            draw.text((x0 + 18, y0 + cs.thumb_height // 2 - 8), f"VIDEO CLIP  ({it['filename']})", fill=(216, 180, 254))

        badge = f"#{idx + 1:02d}"
        if it.get("is_gps_status"):
            badge += " [GPS]"
        elif it["kind"] == "video":
            badge += " [VID]"
        draw.rectangle([(x0 + 6, y0 + 6), (x0 + 6 + len(badge) * 7 + 8, y0 + 24)], fill=(15, 23, 36))
        draw.text((x0 + 10, y0 + 9), badge, fill=(255, 107, 43))

        fn_short = it["filename"] if len(it["filename"]) <= 34 else (it["filename"][:31] + "...")
        t_lbl = it["time_local"].strftime("%H:%M:%S")
        mi_lbl = f"mi {it.get('cum_mi', 0.0):.2f}"
        draw.text((x0 + 8, y0 + cs.thumb_height + 6), fn_short, fill=(226, 232, 240))
        draw.text((x0 + 8, y0 + cs.thumb_height + 24), f"{t_lbl}  |  {mi_lbl}", fill=(148, 163, 184))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=cs.jpeg_quality, optimize=True)
    return out_path
