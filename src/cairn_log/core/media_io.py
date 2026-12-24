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
from pathlib import Path
import re
import struct
from typing import Any

from PIL import ExifTags, Image

from cairn_log.config import CairnConfig
from cairn_log.domain.geo import m_to_ft

try:
    import pillow_heif  # type: ignore[import-not-found]

    pillow_heif.register_heif_opener()
except ImportError:
    pass

OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")
FILENAME_DT_RE = re.compile(
    r"(?<!\d)(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)[-_T ]?([0-2]\d)([0-5]\d)([0-5]\d)(?!\d)"
)
QT_EPOCH_OFFSET_SEC = 2_082_844_800  # Seconds between 1904-01-01 and 1970-01-01


def _rational_to_float(val: Any) -> float | None:
    """Convert a Pillow EXIF IFDRational, ``(num, den)`` tuple, or number to ``float``."""
    if val is None:
        return None
    if isinstance(val, tuple) and len(val) == 2:
        den = float(val[1])
        return (float(val[0]) / den) if den != 0.0 else None
    try:
        return float(val)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _dms_to_deg(dms: Any, ref: str | None) -> float | None:
    """Convert an EXIF ``(deg, min, sec)`` tuple and hemisphere reference to signed decimal degrees."""
    if not isinstance(dms, (tuple, list)) or len(dms) < 3:
        return None
    deg = _rational_to_float(dms[0])
    mins = _rational_to_float(dms[1])
    secs = _rational_to_float(dms[2])
    if deg is None or mins is None or secs is None:
        return None
    decimal = deg + mins / 60.0 + secs / 3600.0
    if (ref or "").strip().upper() in ("S", "W"):
        decimal = -decimal
    return decimal


def _parse_offset_tz(raw_offset: Any) -> tzinfo | None:
    """Parse an EXIF ``OffsetTimeOriginal`` string like ``'-07:00'`` into a fixed ``tzinfo``."""
    if not raw_offset:
        return None
    match = OFFSET_RE.match(str(raw_offset).strip())
    if not match:
        return None
    sign = 1 if match.group(1) == "+" else -1
    hrs, mins = int(match.group(2)), int(match.group(3))
    return timezone(timedelta(minutes=sign * (hrs * 60 + mins)))


def _parse_exif_datetime(raw_dt: Any, offset_tz: tzinfo | None, fallback_tz: tzinfo) -> datetime | None:
    """Parse ``YYYY:MM:DD HH:MM:SS`` EXIF datetime string into a UTC ``datetime``."""
    if not raw_dt:
        return None
    text = str(raw_dt).strip().rstrip("\x00")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            naive = datetime.strptime(text[:19], fmt)
            tz_use = offset_tz if offset_tz is not None else fallback_tz
            return naive.replace(tzinfo=tz_use).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def _parse_filename_datetime(filename: str, local_tz: tzinfo) -> datetime | None:
    """Extract a local capture timestamp from ``YYYYMMDD_HHMMSS`` camera filenames."""
    match = FILENAME_DT_RE.search(filename)
    if not match:
        return None
    yr, mo, dy, hh, mm, ss = (int(g) for g in match.groups())
    try:
        return datetime(yr, mo, dy, hh, mm, ss, tzinfo=local_tz).astimezone(timezone.utc)
    except ValueError:
        return None


def _extract_quicktime_creation_utc(video_path: Path) -> datetime | None:
    """Scan ISO-BMFF / QuickTime ``moov -> mvhd`` box headers for creation timestamp."""
    try:
        raw = video_path.read_bytes()[: 2 * 1024 * 1024]
    except OSError:
        return None
    idx = raw.find(b"mvhd")
    if idx < 4 or idx + 20 > len(raw):
        return None
    version = raw[idx + 4]
    if version == 0 and idx + 16 <= len(raw):
        (ctime,) = struct.unpack(">I", raw[idx + 8 : idx + 12])
    elif version == 1 and idx + 24 <= len(raw):
        (ctime,) = struct.unpack(">Q", raw[idx + 8 : idx + 16])
    else:
        return None
    unix_sec = ctime - QT_EPOCH_OFFSET_SEC
    if not (946_684_800 <= unix_sec <= 4_102_444_800):
        return None
    return datetime.fromtimestamp(unix_sec, tz=timezone.utc)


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

    if is_photo:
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
                        lat_v = _dms_to_deg(gps_ifd.get(2), gps_ifd.get(1))
                        lon_v = _dms_to_deg(gps_ifd.get(4), gps_ifd.get(3))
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
        except OSError:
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
    }
