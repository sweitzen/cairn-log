"""
cairn-log :: Photo & Video Metadata Extraction (`media_io.py`)
==============================================================

Extracts capture timestamps (with EXIF ``OffsetTimeOriginal`` or trip-timezone
localization), WGS84 GPS coordinates, EXIF altitude, QuickTime ``mvhd`` creation
times, filename fallback timestamps, and ``GPS Status`` telemetry flags without
modifying source media files.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
import io
import math
from pathlib import Path
import re
import struct
from typing import Any

from PIL import ExifTags, Image

from cairn_log.config import CairnConfig
from cairn_log.domain.geo import m_to_ft
from cairn_log.domain.time_windows import localize_monotonic

_HEIF_REGISTERED = False


def ensure_heif_registered() -> bool:
    """Idempotently register the optional ``pillow_heif`` opener with Pillow on demand."""
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return True
    try:
        import pillow_heif  # type: ignore[import-not-found]
    except ImportError:
        return False
    pillow_heif.register_heif_opener()
    _HEIF_REGISTERED = True
    return True

OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")
FILENAME_DT_RE = re.compile(
    r"(?<!\d)(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)[-_T ]?([0-2]\d)([0-5]\d)([0-5]\d)(?!\d)"
)
QT_EPOCH_OFFSET_SEC = 2_082_844_800  # Seconds between 1904-01-01 and 1970-01-01


def _rational_to_float(val: Any) -> float | None:
    """Convert a Pillow EXIF IFDRational, ``(num, den)`` tuple, or number to a finite ``float``."""
    if val is None or isinstance(val, bool):
        return None
    try:
        if isinstance(val, tuple) and len(val) == 2:
            den = float(val[1])
            if den == 0.0 or not math.isfinite(den):
                return None
            res = float(val[0]) / den
        else:
            res = float(val)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    return res if math.isfinite(res) else None


def _dms_to_deg(dms: Any, ref: str | None, *, max_abs: float = 180.0) -> float | None:
    """Convert an EXIF ``(deg, min, sec)`` tuple and hemisphere reference to bounded decimal degrees."""
    if not isinstance(dms, (tuple, list)) or len(dms) < 3:
        return None
    deg = _rational_to_float(dms[0])
    mins = _rational_to_float(dms[1])
    secs = _rational_to_float(dms[2])
    if deg is None or mins is None or secs is None:
        return None
    if deg < 0.0 or mins < 0.0 or secs < 0.0 or mins >= 60.0 or secs >= 60.0001:
        return None
    decimal = deg + mins / 60.0 + secs / 3600.0
    if (ref or "").strip().upper() in ("S", "W"):
        decimal = -decimal
    return decimal if (math.isfinite(decimal) and -max_abs <= decimal <= max_abs) else None


def _parse_offset_tz(raw_offset: Any) -> tzinfo | None:
    """Parse an EXIF ``OffsetTimeOriginal`` string like ``'-07:00'`` into a bounded fixed ``tzinfo``."""
    if not raw_offset:
        return None
    match = OFFSET_RE.match(str(raw_offset).strip())
    if not match:
        return None
    sign = 1 if match.group(1) == "+" else -1
    hrs, mins = int(match.group(2)), int(match.group(3))
    if not (0 <= hrs <= 23 and 0 <= mins <= 59):
        return None
    total_min = sign * (hrs * 60 + mins)
    if not (-1440 < total_min < 1440):
        return None
    return timezone(timedelta(minutes=total_min))


def _parse_exif_datetime(raw_dt: Any, offset_tz: tzinfo | None, fallback_tz: tzinfo) -> datetime | None:
    """Parse ``YYYY:MM:DD HH:MM:SS`` EXIF datetime string into a monotonic UTC ``datetime``."""
    if not raw_dt:
        return None
    text = str(raw_dt).strip().rstrip("\x00")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            naive = datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
        if offset_tz is not None:
            return naive.replace(tzinfo=offset_tz).astimezone(timezone.utc)
        return localize_monotonic(naive, fallback_tz).astimezone(timezone.utc)
    return None


def _parse_filename_datetime(filename: str, local_tz: tzinfo) -> datetime | None:
    """Extract a monotonic local capture timestamp from ``YYYYMMDD_HHMMSS`` camera filenames."""
    match = FILENAME_DT_RE.search(filename)
    if not match:
        return None
    yr, mo, dy, hh, mm, ss = (int(g) for g in match.groups())
    try:
        naive = datetime(yr, mo, dy, hh, mm, ss)
    except ValueError:
        return None
    return localize_monotonic(naive, local_tz).astimezone(timezone.utc)


def _read_isobmff_box_header(handle: io.BufferedReader, offset: int, limit: int) -> tuple[bytes, int, int] | None:
    """Read an ISO-BMFF / QuickTime box header at ``offset``, returning ``(fourcc, header_len, box_end)``."""
    if offset + 8 > limit:
        return None
    handle.seek(offset)
    head = handle.read(8)
    if len(head) < 8:
        return None
    size32, box_type = struct.unpack(">I4s", head)
    if size32 == 1:
        if offset + 16 > limit:
            return None
        ext = handle.read(8)
        if len(ext) < 8:
            return None
        (size64,) = struct.unpack(">Q", ext)
        if size64 < 16 or offset + size64 > limit:
            return None
        return box_type, 16, offset + int(size64)
    if size32 == 0:
        return box_type, 8, limit
    if size32 < 8 or offset + size32 > limit:
        return None
    return box_type, 8, offset + int(size32)


def _decode_mvhd_payload(payload: bytes) -> datetime | None:
    """Decode a QuickTime ``mvhd`` payload (version 0 or 1) into a UTC ``datetime``."""
    if len(payload) < 8:
        return None
    version = payload[0]
    if version == 0 and len(payload) >= 8:
        (ctime,) = struct.unpack(">I", payload[4:8])
    elif version == 1 and len(payload) >= 12:
        (ctime,) = struct.unpack(">Q", payload[4:12])
    else:
        return None
    unix_sec = int(ctime) - QT_EPOCH_OFFSET_SEC
    if not (946_684_800 <= unix_sec <= 4_102_444_800):
        return None
    return datetime.fromtimestamp(unix_sec, tz=timezone.utc)


def _extract_quicktime_creation_utc(video_path: Path) -> datetime | None:
    """Stream ISO-BMFF / QuickTime atom headers via file seeks to locate ``moov -> mvhd`` creation time."""
    try:
        file_size = video_path.stat().st_size
        if file_size < 16:
            return None
        with video_path.open("rb") as handle:
            pos = 0
            guard = 0
            while pos + 8 <= file_size and guard < 4096:
                guard += 1
                hdr = _read_isobmff_box_header(handle, pos, file_size)
                if hdr is None:
                    break
                box_type, header_len, box_end = hdr
                if box_type == b"moov":
                    c_pos = pos + header_len
                    c_guard = 0
                    while c_pos + 8 <= box_end and c_guard < 1024:
                        c_guard += 1
                        c_hdr = _read_isobmff_box_header(handle, c_pos, box_end)
                        if c_hdr is None:
                            break
                        c_type, c_hlen, c_end = c_hdr
                        if c_type == b"mvhd":
                            handle.seek(c_pos + c_hlen)
                            payload = handle.read(min(32, c_end - (c_pos + c_hlen)))
                            return _decode_mvhd_payload(payload)
                        c_pos = c_end
                    return None
                if box_type == b"mvhd":
                    handle.seek(pos + header_len)
                    payload = handle.read(min(32, box_end - (pos + header_len)))
                    return _decode_mvhd_payload(payload)
                pos = box_end
    except OSError:
        return None
    return None


def extract_media_item(
    path: Path,
    parent_folder_name: str,
    cfg: CairnConfig,
) -> dict[str, Any] | None:
    """Extract timestamp, GPS coordinates, elevation, and media kind from ``path``."""
    ext = path.suffix.lower()
    is_photo = ext in cfg.media.image_exts
    is_video = ext in cfg.media.video_exts
    if not (is_photo or is_video):
        return None

    local_tz = cfg.trip.tz
    is_gps_status = cfg.media.gps_status_token in path.stem.lower()

    time_utc: datetime | None = None
    time_source = "none"
    exif_lat: float | None = None
    exif_lon: float | None = None
    exif_ele_ft: float | None = None
    exif_bearing_deg: float | None = None

    if is_photo:
        ensure_heif_registered()
        try:
            with Image.open(path) as img:
                exif = img.getexif()
                if exif:
                    sub_ifd = exif.get_ifd(ExifTags.IFD.Exif)
                    off_tz = _parse_offset_tz(sub_ifd.get(36881) or sub_ifd.get(36880))
                    raw_dt = sub_ifd.get(36867) or sub_ifd.get(36868) or exif.get(306)
                    time_utc = _parse_exif_datetime(raw_dt, off_tz, local_tz)
                    if time_utc is not None:
                        time_source = "EXIF"

                    gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
                    if gps_ifd:
                        lat_v = _dms_to_deg(gps_ifd.get(2), gps_ifd.get(1), max_abs=90.0)
                        lon_v = _dms_to_deg(gps_ifd.get(4), gps_ifd.get(3), max_abs=180.0)
                        if (
                            lat_v is not None
                            and lon_v is not None
                            and not (abs(lat_v) < 1e-6 and abs(lon_v) < 1e-6)
                        ):
                            exif_lat, exif_lon = lat_v, lon_v
                        alt_m = _rational_to_float(gps_ifd.get(6))
                        if alt_m is not None:
                            if gps_ifd.get(5) in (1, b"\x01"):
                                alt_m = -abs(alt_m)
                            exif_ele_ft = m_to_ft(alt_m)
                        dir_deg = _rational_to_float(gps_ifd.get(17))
                        if dir_deg is not None:
                            exif_bearing_deg = dir_deg % 360.0
        except (OSError, ValueError, TypeError, ZeroDivisionError, OverflowError, AttributeError, struct.error, Image.DecompressionBombError):
            pass
    else:
        qt_dt = _extract_quicktime_creation_utc(path)
        if qt_dt is not None:
            time_utc = qt_dt
            time_source = "QuickTime"

    if time_utc is None:
        fn_dt = _parse_filename_datetime(path.name, local_tz)
        if fn_dt is not None:
            time_utc = fn_dt
            time_source = "filename"

    return {
        "path": path,
        "filename": path.name,
        "parent_folder": parent_folder_name,
        "kind": "photo" if is_photo else "video",
        "is_gps_status": is_gps_status,
        "time_utc": time_utc,
        "time_source": time_source,
        "exif_lat": exif_lat,
        "exif_lon": exif_lon,
        "exif_ele_ft": exif_ele_ft,
        "exif_bearing_deg": exif_bearing_deg,
    }
