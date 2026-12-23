"""
cairn-log :: Shared Photo EXIF & Video Metadata Extractor
=========================================================

Single source of truth for reading camera make/model, capture timestamps,
EXIF timezone offsets, GPS coordinates/elevation, and MP4 ``mvhd`` creation
times across ``check``, ``units``, ``synth``, and ``maps``.
"""

from __future__ import annotations

import re
import struct
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import ExifTags, Image

from cairn_log.core.geo import m_to_ft

if TYPE_CHECKING:
    from cairn_log.config import CairnConfig

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_ENABLED = True
except ImportError:
    HEIF_ENABLED = False


def safe_float(val: object) -> float | None:
    """Safely coerce an EXIF IFDRational or numeric value to ``float``."""
    try:
        return float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def dms_to_decimal(dms: object, ref: str | None) -> float | None:
    """Convert EXIF degrees/minutes/seconds tuple + hemisphere ref to decimal degrees."""
    if not dms or not isinstance(dms, (tuple, list)) or len(dms) != 3:
        return None
    d, m, s = (safe_float(x) for x in dms)
    if None in (d, m, s):
        return None
    dec = d + m / 60.0 + s / 3600.0  # type: ignore[operator]
    return -dec if ref in ("S", "W") else dec


def parse_tz_offset(offset_str: str | None) -> timezone | None:
    """Parse EXIF timezone offset strings such as ``'-07:00'`` into a ``timezone``."""
    if not offset_str or not isinstance(offset_str, str):
        return None
    s = offset_str.strip()
    if len(s) >= 6 and s[0] in ("+", "-") and s[3] == ":":
        try:
            sign = 1 if s[0] == "+" else -1
            return timezone(timedelta(minutes=sign * (int(s[1:3]) * 60 + int(s[4:6]))))
        except ValueError:
            return None
    return None


def parse_filename_time_utc(filename: str, local_tz: tzinfo) -> datetime | None:
    """Parse Samsung-style local timestamps (``YYYYMMDD_HHMMSS``) using ``local_tz``."""
    m = re.search(r"(20\d{2})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})", filename)
    if not m:
        return None
    y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
    try:
        return datetime(y, mo, d, hh, mm, ss, tzinfo=local_tz).astimezone(timezone.utc)
    except ValueError:
        return None


def parse_mp4_mvhd_utc(path: Path) -> datetime | None:
    """Pure-Python fallback that reads MP4/MOV creation time from the ``moov/mvhd`` atom."""
    mp4_epoch = datetime(1904, 1, 1, tzinfo=timezone.utc)
    try:
        with path.open("rb") as f:
            file_size = path.stat().st_size

            def read_boxes(start: int, end: int) -> datetime | None:
                """Walk MP4/MOV container boxes recursively to extract ``mvhd`` creation time."""
                pos = start
                while pos + 8 <= end:
                    f.seek(pos)
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        break
                    size, box_type = struct.unpack(">I4s", hdr)
                    hdr_len = 8
                    if size == 1:
                        ext = f.read(8)
                        if len(ext) < 8:
                            break
                        size = struct.unpack(">Q", ext)[0]
                        hdr_len = 16
                    elif size == 0:
                        size = end - pos
                    if size < hdr_len or pos + size > end:
                        break

                    body_start = pos + hdr_len
                    body_end = pos + size
                    if box_type == b"moov":
                        found = read_boxes(body_start, body_end)
                        if found:
                            return found
                    elif box_type == b"mvhd":
                        f.seek(body_start)
                        ver_bytes = f.read(4)
                        if len(ver_bytes) == 4:
                            ver = ver_bytes[0]
                            if ver == 0:
                                raw = f.read(4)
                                secs = struct.unpack(">I", raw)[0] if len(raw) == 4 else 0
                            else:
                                raw = f.read(8)
                                secs = struct.unpack(">Q", raw)[0] if len(raw) == 8 else 0
                            if secs > 0:
                                return mp4_epoch + timedelta(seconds=secs)
                    pos = body_end
                return None

            return read_boxes(0, file_size)
    except (OSError, struct.error, OverflowError, ValueError):
        return None


def extract_media_item(
    path: Path,
    source_folder: str,
    cfg: CairnConfig,
    fallback_filename_time: bool = True,
) -> dict | None:
    """Extract capture timestamp, camera model, TZ offset, and EXIF GPS from a photo or video."""
    from cairn_log.config import format_utc_offset

    ext = path.suffix.lower()
    if ext in cfg.media.image_exts:
        kind = "photo"
    elif ext in cfg.media.video_exts:
        kind = "video"
    else:
        return None

    local_tz = cfg.trip.tz
    item: dict = {
        "path": path,
        "filename": path.name,
        "source_folder": source_folder,
        "kind": kind,
        "is_gps_status": "gps status" in path.name.lower(),
        "camera": "Unknown",
        "tz_offset_str": None,
        "time_utc": None,
        "time_source": None,
        "exif_lat": None,
        "exif_lon": None,
        "exif_ele_ft": None,
        "error": None,
    }

    if kind == "photo":
        try:
            with Image.open(path) as img:
                exif = img.getexif()
                if not exif:
                    item["error"] = "No EXIF data"
                else:
                    make = str(exif.get(271, "")).strip()
                    model = str(exif.get(272, "")).strip()
                    camera = f"{make} {model}".strip()
                    if camera:
                        item["camera"] = camera

                    exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
                    dt_str = (
                        exif_ifd.get(36867)
                        or exif_ifd.get(36868)
                        or exif.get(306)
                    )
                    offset_str = (
                        exif_ifd.get(36881)
                        or exif_ifd.get(36882)
                        or exif_ifd.get(36880)
                    )
                    if dt_str:
                        naive = datetime.strptime(str(dt_str).strip(), "%Y:%m:%d %H:%M:%S")
                        tz = parse_tz_offset(offset_str)
                        if tz is not None:
                            local_dt = naive.replace(tzinfo=tz)
                            item["tz_offset_str"] = str(offset_str).strip()
                        else:
                            local_dt = naive.replace(tzinfo=local_tz)
                            item["tz_offset_str"] = f"{format_utc_offset(local_dt)}*"
                        item["time_utc"] = local_dt.astimezone(timezone.utc)
                        item["time_source"] = "EXIF"

                    gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
                    if gps_ifd:
                        lat = dms_to_decimal(gps_ifd.get(2), gps_ifd.get(1))
                        lon = dms_to_decimal(gps_ifd.get(4), gps_ifd.get(3))
                        if lat is not None and lon is not None and (lat != 0.0 or lon != 0.0):
                            item["exif_lat"] = lat
                            item["exif_lon"] = lon
                        alt = safe_float(gps_ifd.get(6))
                        if alt is not None:
                            if gps_ifd.get(5, 0) in (1, b"\x01"):
                                alt = -alt
                            item["exif_ele_ft"] = m_to_ft(alt)
        except Exception as exc:
            item["error"] = str(exc)

        if item["time_utc"] is None and fallback_filename_time:
            fn_t = parse_filename_time_utc(path.name, local_tz)
            if fn_t:
                item["time_utc"] = fn_t
                item["time_source"] = "filename"
                item["error"] = None
    else:
        fn_t = parse_filename_time_utc(path.name, local_tz)
        if fn_t:
            item["time_utc"] = fn_t
            item["time_source"] = "filename"
        else:
            mvhd_t = parse_mp4_mvhd_utc(path)
            if mvhd_t:
                item["time_utc"] = mvhd_t
                item["time_source"] = "mp4_mvhd"
            else:
                item["time_utc"] = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                item["time_source"] = "mtime"

    return item
